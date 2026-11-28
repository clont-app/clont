"""FinOps recommendations from AWS Compute Optimizer (rightsizing, idle, graviton).

Compute Optimizer does the analysis; we just read its recommendations per region
for EC2 instances, EBS volumes, Auto Scaling groups, Lambda functions, ECS
services and RDS databases, surfacing the ones that save money (monthly savings
> 0) as `Recommendation`s. The account must be opted into Compute Optimizer; if
it isn't, the calls are denied and we log that once per cycle rather than warning
per region.

`GetIdleRecommendations` covers the same ground as the CloudWatch idle detectors
(`idle.py`, `idle_rds.py`, `idle_nat.py`) and is free, where GetMetricData bills
per metric requested. It also carries a real dollar figure, which the metric
detectors never had. So this is the default idle source and those three are an
opt-in fallback — see `FinOpsTuning.allow_cloudwatch_metrics`.

Graviton candidates come from the *same* EC2 call with an arm64 preference on it —
20-40% off for a rebuild, and the recs are invisible without that preference
rather than absent. It is a separate pass because the preference replaces the
same-architecture options, see `_collect_graviton`.

Regional service, so it iterates the provider's regions like the monitoring
collectors. `collect()` is a no-op — this collector only produces
recommendations, not cost records.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator

from botocore.exceptions import ClientError

from clont.core.logging import get_logger
from clont.core.models import Cloud, CloudResource, Money, Period
from clont.core.registry import register
from clont.finops.models import CostRecord, Recommendation
from clont.providers.aws.parsing import (
    _COASGRec,
    _COECSRec,
    _COIdleRec,
    _COInstanceRec,
    _COLambdaRec,
    _CORDSRec,
    _COOption,
    _COVolumeRec,
)
from clont.providers.aws.regions import for_each_region
from clont.providers.base import Provider

log = get_logger("clont.finops.aws.compute_optimizer")

_KIND = "rightsize"
_IDLE_KIND = "idle"
_GRAVITON_KIND = "graviton"
# ask for arm64 targets explicitly — without this preference CO only ever offers
# options on the instance's current architecture, which is why these recs were
# invisible rather than absent
_ARM64_PREFERENCE = {"cpuVendorArchitectures": ["AWS_ARM64"]}
# graviton families spell the g after the generation digit: m7g, c7gn, x2gd,
# im4gn. `g5`/`g4dn` (nvidia) put it first and must not match.
_GRAVITON_FAMILY = re.compile(r"^[a-z]+\d+[a-z]*g[a-z]*$")
# "Compute Optimizer isn't enabled for this account" — expected, not a failure,
# so logged once per cycle at info (the collector is rebuilt each cycle,
# resetting the flag) instead of a per-region warning.
_NOT_ENROLLED = {"OptInRequiredException"}
# a denial is not the same thing, and lumping the two together is how a missing
# grant stayed invisible forever: enrolling the account never fixes it
_DENIED = {"AccessDeniedException", "AccessDenied"}
# grants CO needs on *your* side to answer, beyond the compute-optimizer action
# itself — undocumented in the console and the usual cause of a denial here
_EXTRA_GRANTS = {
    "lambda": "lambda:ListProvisionedConcurrencyConfigs",
    "rds": "rds:DescribeDBClusters",
}
# our short service name -> the co action, so a denial can name what to grant
_ACTIONS = {
    "ec2": "GetEC2InstanceRecommendations",
    "ebs": "GetEBSVolumeRecommendations",
    "asg": "GetAutoScalingGroupRecommendations",
    "lambda": "GetLambdaFunctionRecommendations",
    "ecs": "GetECSServiceRecommendations",
    "rds": "GetRDSDatabaseRecommendations",
    "idle": "GetIdleRecommendations",
}

# CO resourceType -> (our service name, rec kind). The pairs match what the
# CloudWatch fallbacks emit so a batch carrying both sources dedupes cleanly —
# hence NAT keeping service "ec2" and its own kind, as in `idle_nat.py`.
_IDLE_TYPES = {
    "EC2Instance": ("ec2", _IDLE_KIND),
    "AutoScalingGroup": ("asg", _IDLE_KIND),
    "EBSVolume": ("ebs", _IDLE_KIND),
    "ECSService": ("ecs", _IDLE_KIND),
    "RDSDBInstance": ("rds", _IDLE_KIND),
    "NatGateway": ("ec2", "idle-nat"),
}


def _best_savings_option(options: list[_COOption]) -> _COOption | None:
    """The recommended option that actually saves money (lowest rank wins)."""
    saving = [o for o in options if o.savings > 0]
    if not saving:
        return None
    return min(saving, key=lambda o: o.rank)  # unranked defaults to 999 (sorts last)


def _resource_id(arn: str) -> str:
    """The resource's own id from its ARN.

    Most ARNs put the name after the last ``/`` (EC2, EBS, ASG, ECS); Lambda and
    RDS use ``:`` instead. Fall back to the whole ARN if neither is present.
    """
    if not arn:
        return arn
    if "/" in arn:
        return arn.rsplit("/", 1)[-1]
    return arn.rsplit(":", 1)[-1]


def _rightsize_summary(rec, best: _COOption) -> str:
    """Generic summary for resources whose target is just a % saving."""
    return f"{rec.finding or 'Rightsizable'}: rightsize (~{best.pct:.0f}% saving)"


def _is_graviton(instance_type: str) -> bool:
    family = instance_type.partition(".")[0]
    return bool(_GRAVITON_FAMILY.match(family))


def _graviton_summary(rec: _COInstanceRec, best: _COOption) -> str:
    effort = f", {best.migration_effort.lower()} migration effort" if best.migration_effort else ""
    return (
        f"Graviton candidate: {rec.current_type or '?'} -> {best.instance_type} "
        f"(~{best.pct:.0f}% saving{effort}) — arm64 build required"
    )


def _idle_summary(rec: _COIdleRec) -> str:
    """Lead with the finding, then the evidence CO used to reach it."""
    window = f" {rec.lookback_days:.0f}d" if rec.lookback_days else ""
    # a handful is enough; the full set is noise in a notification
    evidence = ", ".join(f"{m.name} {m.value:g}" for m in rec.metrics[:3])
    detail = f" ({evidence})" if evidence else ""
    return f"{rec.finding or 'Idle'}{window}{detail} — consider stopping or removing"


_WARNED: dict[str, set[str]] = {}  # alias -> services already logged as off


@register("finops", Cloud.AWS, "compute_optimizer")
class ComputeOptimizerCollector:
    cloud = Cloud.AWS
    service = "compute_optimizer"

    # (service, method, list_key, parse model, summary fn) per resource type.
    # Each type is opted into independently in Compute Optimizer, so each is
    # collected (and degrades) on its own — see `_collect_recs`.
    _SOURCES = (
        ("ec2", "get_ec2_instance_recommendations", "instanceRecommendations",
         _COInstanceRec,
         lambda r, b: f"{r.finding}: {r.current_type or '?'} -> "
                      f"{b.instance_type or '?'} (~{b.pct:.0f}% saving)"),
        ("ebs", "get_ebs_volume_recommendations", "volumeRecommendations",
         _COVolumeRec,
         lambda r, b: f"{r.finding}: resize volume (~{b.pct:.0f}% saving)"),
        ("asg", "get_auto_scaling_group_recommendations",
         "autoScalingGroupRecommendations", _COASGRec, _rightsize_summary),
        ("lambda", "get_lambda_function_recommendations",
         "lambdaFunctionRecommendations", _COLambdaRec, _rightsize_summary),
        ("ecs", "get_ecs_service_recommendations",
         "ecsServiceRecommendations", _COECSRec, _rightsize_summary),
        ("rds", "get_rds_database_recommendations",
         "rdsDBRecommendations", _CORDSRec, _rightsize_summary),
    )

    def __init__(self, provider: Provider, tuning=None) -> None:
        self._provider = provider
        # the daemon rebuilds collectors each cycle, so remember per alias, not per instance
        self._warned_unavailable: set[str] = _WARNED.setdefault(provider.alias, set())

    def collect(self, period: Period) -> list[CostRecord]:
        return []  # rightsizing advice only, no spend records

    def recommendations(self, period: Period) -> list[Recommendation]:
        return for_each_region(
            self._provider, self._region_recommendations, what="compute optimizer"
        )

    def _region_recommendations(self, region: str) -> list[Recommendation]:
        co = self._provider.client("compute-optimizer", region)
        out: list[Recommendation] = []
        try:
            out.extend(self._collect_idle(co, region))
        except Exception as exc:  # noqa: BLE001 - idle must not drop the rightsizing recs
            log.warning(
                "compute optimizer idle failed in %s for %s: %s", region, self._provider.alias, exc
            )
        try:
            out.extend(self._collect_graviton(co, region))
        except Exception as exc:  # noqa: BLE001 - same, graviton is a bonus pass
            log.warning(
                "compute optimizer graviton failed in %s for %s: %s",
                region, self._provider.alias, exc,
            )
        for service, method, list_key, model, summarize in self._SOURCES:
            # Isolate each resource type: a transient error on one (e.g. a
            # throttle on Lambda) must not discard the recs already gathered for
            # the others in this region. Expected "not enabled" errors are
            # already handled inside `_collect_recs`.
            try:
                out.extend(
                    self._collect_recs(co, service, method, list_key, model, region, summarize)
                )
            except Exception as exc:  # noqa: BLE001 - one source must not drop the rest
                log.warning(
                    "compute optimizer %s failed in %s for %s: %s",
                    service, region, self._provider.alias, exc,
                )
        return out

    def _collect_recs(
        self,
        co,
        service: str,
        method: str,
        list_key: str,
        model,
        region: str,
        summarize: Callable,
    ) -> list[Recommendation]:
        """Read one resource type's recommendations.

        A type the account hasn't opted into (or lacks permission for) is logged
        once and skipped without affecting the others; any other error propagates
        to `for_each_region`, which isolates the region.
        """
        out: list[Recommendation] = []
        for resp in self._pages(getattr(co, method), service):
            for raw in resp.get(list_key, []):
                rec = model.model_validate(raw)
                best = _best_savings_option(rec.options)
                if best is None:
                    continue
                out.append(self._rec(service, rec.arn, region, summarize(rec, best), best))
        return out

    def _collect_idle(self, co, region: str) -> list[Recommendation]:
        """Idle/unattached/unused resources across every type CO reports on.

        Free, and unlike the CloudWatch detectors it comes with a savings figure.
        Types we have no mapping for are skipped rather than guessed at.
        """
        out: list[Recommendation] = []
        for resp in self._pages(co.get_idle_recommendations, "idle"):
            for raw in resp.get("idleRecommendations", []):
                rec = _COIdleRec.model_validate(raw)
                mapped = _IDLE_TYPES.get(rec.resource_type)
                if mapped is None:
                    continue
                service, kind = mapped
                out.append(
                    Recommendation(
                        cloud=str(Cloud.AWS),
                        service=service,
                        kind=kind,
                        resource=CloudResource(
                            cloud=Cloud.AWS,
                            service=service,
                            resource_id=rec.resource_id or _resource_id(rec.arn),
                            region=region,
                            alias=self._provider.alias,
                        ),
                        summary=_idle_summary(rec),
                        estimated_savings=Money(amount=rec.savings, currency=rec.currency),
                    )
                )
        return out

    def _collect_graviton(self, co, region: str) -> list[Recommendation]:
        """arm64 targets for x86 instances — a second pass, on purpose.

        CO only offers options on the instance's current architecture unless the
        arm64 preference is set, so this cannot be folded into the rightsizing
        call: with the preference on, that call returns arm64 targets *instead of*
        the same-arch ones and the plain rightsizing advice disappears. Different
        kind, so the two recs on one instance don't collide on the event key.
        """
        out: list[Recommendation] = []
        pages = self._pages(
            co.get_ec2_instance_recommendations,
            "ec2",  # same opt-in as the rightsizing pass, so share the "not enabled" note
            {"recommendationPreferences": _ARM64_PREFERENCE},
        )
        for resp in pages:
            for raw in resp.get("instanceRecommendations", []):
                rec = _COInstanceRec.model_validate(raw)
                if _is_graviton(rec.current_type):
                    continue  # already on arm64
                # CO answers with x86 options too when no arm64 one is cheaper
                arm = [o for o in rec.options if _is_graviton(o.instance_type)]
                best = _best_savings_option(arm)
                if best is None:
                    continue
                out.append(
                    self._rec(
                        "ec2", rec.arn, region, _graviton_summary(rec, best), best,
                        kind=_GRAVITON_KIND,
                    )
                )
        return out

    def _pages(self, fn: Callable, service: str, params: dict | None = None) -> Iterator[dict]:
        """Yield every page of a CO call, absorbing "not enabled" once.

        A type the account hasn't opted into is logged once at info and yields
        nothing. A *denial* is logged at warning and names the grant to add —
        it looks the same from here but no amount of enrolling will fix it; any
        other error propagates to `for_each_region` (or the per-source guard),
        which isolates it.
        """
        token: str | None = None
        while True:
            try:
                resp = fn(**(params or {}), **({"nextToken": token} if token else {}))
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code in _NOT_ENROLLED:
                    if service not in self._warned_unavailable:
                        log.info(
                            "compute optimizer (%s) not enabled for %s: %s",
                            service, self._provider.alias, exc,
                        )
                        self._warned_unavailable.add(service)
                    return
                if code in _DENIED:
                    if service not in self._warned_unavailable:
                        extra = _EXTRA_GRANTS.get(service)
                        log.warning(
                            "compute optimizer (%s) denied for %s — add %s to the role%s: %s",
                            service,
                            self._provider.alias,
                            f"compute-optimizer:{_ACTIONS.get(service, '?')}",
                            f" and {extra}" if extra else "",
                            exc,
                        )
                        self._warned_unavailable.add(service)
                    return
                raise  # real error -> let for_each_region log + skip this region
            yield resp
            token = resp.get("nextToken")
            if not token:
                return

    def _rec(
        self,
        service: str,
        arn: str,
        region: str,
        summary: str,
        option: _COOption,
        kind: str = _KIND,
    ) -> Recommendation:
        return Recommendation(
            cloud=str(Cloud.AWS),
            service=service,
            kind=kind,
            resource=CloudResource(
                cloud=Cloud.AWS,
                service=service,
                resource_id=_resource_id(arn),
                region=region,
                alias=self._provider.alias,
            ),
            summary=summary,
            # Gross (on-demand-equivalent) saving; savingsOpportunityAfterDiscounts
            # would net out existing RIs/SPs but we report the headline figure.
            estimated_savings=Money(amount=option.savings, currency=option.currency),
        )
