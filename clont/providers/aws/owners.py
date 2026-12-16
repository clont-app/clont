"""Owner tags for alert routing, read once per account instead of in every collector.

One Resource Groups Tagging API pass per region (`tag:GetResources`, free, read-only)
gives every resource that carries an owner tag. The index maps the id a collector puts
in `CloudResource.resource_id` to those tags, so the router can send an idle instance
to the team that owns it.

Tag filters with more than one entry are and-ed, so each owner key is its own query.
Keys are case-sensitive on aws and `Team` is as common as `team`, so the usual spellings
of each key are asked too. A resource with no owner tag never comes back, which keeps
the pass small on an account with thousands of resources.

A denied or failed call costs routing only: the event goes out untagged and reaches
the shared channels, the cycle carries on.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace

from clont.core.logging import get_logger
from clont.core.models import Cloud, CloudResource
from clont.events.models import Event
from clont.providers.base import Provider

log = get_logger("clont.providers.aws.owners")

Tags = tuple[tuple[str, str], ...]

# tags change rarely, the index is rebuilt at most this often
DEFAULT_TTL_SECONDS = 3600
_PAGE = 100

# resource service -> the arn service it lives under
_ARN_SERVICES: dict[str, tuple[str, ...]] = {
    "ec2": ("ec2",),
    "ebs": ("ec2",),
    "vpc": ("ec2",),
    "rds": ("rds",),
    "elb": ("elasticloadbalancing",),
    "elbv2": ("elasticloadbalancing",),
    "lambda": ("lambda",),
    "s3": ("s3",),
    "dynamodb": ("dynamodb",),
    "elasticache": ("elasticache",),
    "eks": ("eks",),
    "ecs": ("ecs",),
    "redshift": ("redshift",),
    "autoscaling": ("autoscaling",),
}


def arn_id(arn: str) -> tuple[str, str, str] | None:
    """(arn service, region, the id collectors use) out of an arn, None if it isn't one"""
    parts = arn.split(":", 5)
    if len(parts) < 6 or parts[0] != "arn":
        return None
    service, region, resource = parts[2], parts[3], parts[5]
    if not resource:
        return None
    if service == "elasticloadbalancing" and "/" in resource:
        bits = resource.split("/")
        # loadbalancer/app/<name>/<id>, loadbalancer/net/<name>/<id>, classic loadbalancer/<name>
        if bits[0] == "loadbalancer":
            return service, region, bits[2] if len(bits) >= 4 else bits[-1]
        # targetgroup/<name>/<id>
        if bits[0] == "targetgroup" and len(bits) >= 2:
            return service, region, bits[1]
    if "/" in resource:
        # instance/i-1, volume/vol-1, table/<name>, cluster/<name>: the last segment
        return service, region, resource.rsplit("/", 1)[-1]
    if ":" in resource:
        # db:<id>, cluster:<id>, replicationgroup:<id>, function:<name>[:qualifier]
        return service, region, resource.split(":")[1]
    # s3 buckets: arn:aws:s3:::<bucket>
    return service, region, resource


class OwnerIndex:
    """resource id -> owner tags, for one account"""

    def __init__(self) -> None:
        self._arns: dict[str, Tags] = {}
        self._scoped: dict[tuple[str, str, str], Tags] = {}
        self._bare: dict[str, Tags | None] = {}

    def __len__(self) -> int:
        return len(self._arns)

    def add(self, arn: str, tags: Tags) -> None:
        if not tags:
            return
        self._arns[arn] = tags
        parsed = arn_id(arn)
        if parsed is None:
            return
        service, region, rid = parsed
        # s3 arns carry no region, they land under "" here
        self._scoped[(service, region, rid)] = tags
        # a name two resources share with different owners is nobody's
        prev = self._bare.get(rid, tags)
        self._bare[rid] = tags if prev == tags else None

    def tags_for(self, resource: CloudResource) -> Tags:
        rid = resource.resource_id
        hit = self._arns.get(rid)
        if hit:
            return hit
        for service in _ARN_SERVICES.get(resource.service, ()):
            hit = self._scoped.get((service, resource.region or "", rid)) or self._scoped.get(
                (service, "", rid)
            )
            if hit:
                return hit
        # a known service never borrows a same-named resource from another region
        if resource.service in _ARN_SERVICES:
            return ()
        return self._bare.get(rid) or ()


def _spellings(keys: Iterable[str]) -> list[str]:
    out: dict[str, None] = {}
    for key in keys:
        for k in (key, key.lower(), key.capitalize(), key.upper()):
            out.setdefault(k, None)
    return list(out)


def build_index(
    provider: Provider, owner_tags: Sequence[str], warn: Callable[[str], None]
) -> OwnerIndex:
    """one paginated get_resources per owner key spelling per region"""
    wanted = {k.lower() for k in owner_tags}
    index = OwnerIndex()
    for region in provider.regions():
        client = provider.client("resourcegroupstaggingapi", region)
        for key in _spellings(owner_tags):
            try:
                _read(client, key, wanted, index)
            except Exception as exc:  # noqa: BLE001 - routing only, never the cycle
                warn(f"{region}: {exc}")
                break
    return index


def _read(client, key: str, wanted: set[str], index: OwnerIndex) -> None:
    token = ""
    while True:
        args = {"TagFilters": [{"Key": key}], "ResourcesPerPage": _PAGE}
        if token:
            args["PaginationToken"] = token
        page = client.get_resources(**args)
        for item in page.get("ResourceTagMappingList", []):
            tags = tuple(
                sorted(
                    (t["Key"], t["Value"])
                    for t in item.get("Tags", [])
                    if t.get("Key", "").lower() in wanted and t.get("Value")
                )
            )
            arn = item.get("ResourceARN", "")
            if arn:
                index.add(arn, tags)
        token = page.get("PaginationToken") or ""
        if not token:
            return


class OwnerLookup:
    """per-account owner indexes, rebuilt at most once per ttl, built only when asked"""

    def __init__(
        self,
        providers: Iterable[Provider],
        owner_tags: Sequence[str],
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._providers = {p.alias: p for p in providers if p.cloud == Cloud.AWS}
        self._keys = tuple(owner_tags)
        self._ttl = ttl_seconds
        self._clock = clock
        self._indexes: dict[str, tuple[float, OwnerIndex]] = {}
        self._warned: set[str] = set()

    def enrich(self, events: Iterable[Event]) -> list[Event]:
        """events whose aws resource has no tags yet get its owner tags"""
        out: list[Event] = []
        for event in events:
            res = event.resource
            if (
                res is None
                or res.tags
                or res.cloud != Cloud.AWS
                or res.alias not in self._providers
                or not self._keys
            ):
                out.append(event)
                continue
            tags = self._index(res.alias).tags_for(res)
            out.append(replace(event, resource=replace(res, tags=tags)) if tags else event)
        return out

    def _index(self, alias: str) -> OwnerIndex:
        now = self._clock()
        entry = self._indexes.get(alias)
        if entry is not None and now - entry[0] < self._ttl:
            return entry[1]
        provider = self._providers[alias]
        try:
            index = build_index(provider, self._keys, lambda msg: self._warn(alias, msg))
        except Exception as exc:  # noqa: BLE001 - e.g. the region list itself was denied
            self._warn(alias, str(exc))
            # keep what we had, and don't ask again before the ttl is up
            index = entry[1] if entry is not None else OwnerIndex()
        else:
            log.info("%s: owner tags on %d resource(s)", alias, len(index))
        self._indexes[alias] = (now, index)
        return index

    def _warn(self, alias: str, msg: str) -> None:
        if alias in self._warned:
            log.debug("%s: owner tag lookup: %s", alias, msg)
            return
        self._warned.add(alias)
        log.warning(
            "%s: owner tag lookup failed, alerts route without aws tags "
            "(the role needs tag:GetResources): %s",
            alias,
            msg,
        )
