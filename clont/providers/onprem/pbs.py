"""proxmox backup server, read with its own read-only token: each datastore's size and
every backup group in it, with what each group keeps.

a pbs snapshot is a full image of the guest as it was, its chunks shared with every
other snapshot that holds the same bytes. so a group's logical size (every snapshot's
size, summed) is what it would take without dedup, and the store's used space is far
less. which chunk is whose has no answer, so a store's cost is split over its groups by
logical size, the one split a dedup store has. what removing a group gives back is
somewhere between the chunks only it holds and its logical size, never more.

all gets, plus one post to `/access/ticket` for a user login. `DatastoreAudit` on
`/datastore` is enough: a token with it lists snapshots and sizes, it can't read a
backup's contents or remove one.
"""

from __future__ import annotations

import http.client
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Self

from clont.core.errors import ConfigError
from clont.core.logging import get_logger
from clont.providers.onprem.inventory import BYTES_PER_GIB
from clont.providers.onprem.wire import beyond_reading, fetch_json, tls_context, untrusted

log = get_logger("clont.providers.onprem.pbs")

DEFAULT_PORT = 8007
TIMEOUT_SECONDS = 30
ROLE = "DatastoreAudit"
# the one request that isn't a read: a password login's ticket
LOGIN = ("POST", "/access/ticket")
OWN_CA = (
    "pbs signs its own: copy /etc/proxmox-backup/proxy.pem off it and name the copy in ca_bundle"
)
# what a group's backup type is in the guest's own uid
GUEST_KINDS = {"vm": "qemu", "ct": "lxc"}


class PbsError(Exception):
    pass


class PbsSilent(PbsError):
    """no answer, or a broken one. not one that says no"""


@dataclass(frozen=True, slots=True)
class BackupSnapshot:
    time: datetime
    size_bytes: int
    protected: bool = False
    # vzdump writes the guest's name here by default (`{{guestname}}`)
    comment: str = ""


@dataclass(frozen=True, slots=True)
class BackupGroup:
    store: str
    ns: str
    kind: str  # vm, ct, host
    id: str
    snapshots: tuple[BackupSnapshot, ...]

    @property
    def key(self) -> str:
        return "/".join(p for p in (self.store, self.ns, self.kind, self.id) if p)

    @property
    def guest_uid(self) -> str | None:
        """the pve guest it is of, `qemu/100`. none for a host backup"""
        kind = GUEST_KINDS.get(self.kind)
        return f"{kind}/{self.id}" if kind else None

    def kept(self, until: datetime | None = None) -> tuple[BackupSnapshot, ...]:
        """its snapshots, those taken by `until` when given"""
        if until is None:
            return self.snapshots
        return tuple(s for s in self.snapshots if s.time <= until)

    def logical_gib(self, until: datetime | None = None) -> Decimal:
        return Decimal(sum(s.size_bytes for s in self.kept(until))) / BYTES_PER_GIB

    @property
    def newest(self) -> BackupSnapshot | None:
        return max(self.snapshots, key=lambda s: s.time, default=None)

    @property
    def protected(self) -> int:
        return sum(1 for s in self.snapshots if s.protected)


@dataclass(frozen=True, slots=True)
class BackupStore:
    name: str
    total_gib: Decimal
    used_gib: Decimal
    avail_gib: Decimal
    groups: tuple[BackupGroup, ...] = ()
    # pbs's own guess off the usage history, none until it has one
    full_on: date | None = None

    def logical_gib(self, until: datetime | None = None) -> Decimal:
        return sum((g.logical_gib(until) for g in self.groups), Decimal(0))


@dataclass(frozen=True, slots=True)
class BackupSite:
    endpoint: str
    stores: tuple[BackupStore, ...] = ()
    # stores that couldn't be listed, so nothing in them is judged
    blind: tuple[str, ...] = ()
    # (store, namespace, has a card) another site clont reads says is its own,
    # store "" is every one
    elsewhere: tuple[tuple[str, str, bool], ...] = ()

    def groups(self) -> list[BackupGroup]:
        return [g for s in self.stores for g in s.groups]


class PbsReader:
    """a read-only session against one proxmox backup server"""

    def __init__(
        self,
        endpoint: str,
        user: str,
        password: str,
        *,
        port: int = DEFAULT_PORT,
        verify_ssl: bool = True,
        ca_bundle: str | None = None,
        datastores: tuple[str, ...] | list[str] = (),
    ) -> None:
        if not endpoint:
            raise ConfigError("pbs endpoint is empty")
        self.endpoint = endpoint
        self.port = port
        self._user = user
        self._password = password
        self._verify_ssl = verify_ssl
        self._ca_bundle = ca_bundle
        self._only = tuple(datastores)
        self._ssl: ssl.SSLContext | None = None
        self._headers: dict[str, str] = {}
        # (method, path) of every request, in order
        self.calls: list[tuple[str, str]] = []

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._headers = {}

    @property
    def token(self) -> bool:
        return "!" in self._user

    def connect(self) -> None:
        self._ssl = self._ssl_context()
        if self.token:
            # pbs joins the token id and its secret with a colon, pve with `=`
            self._headers = {"Authorization": f"PBSAPIToken={self._user}:{self._password}"}
            return
        found = self._call(*LOGIN, form={"username": self._user, "password": self._password})
        ticket = str(found.get("ticket") or "") if isinstance(found, dict) else ""
        if not ticket:
            raise ConfigError(f"{self.endpoint}: login as {self._user} returned no ticket")
        self._headers = {
            "Cookie": f"PBSAuthCookie={urllib.parse.quote(ticket, safe='')}",
            "CSRFPreventionToken": str(found.get("CSRFPreventionToken") or ""),
        }

    def read(self) -> BackupSite:
        listed = [r for r in _rows(self._get("/admin/datastore")) if r.get("store")]
        usage = {r.get("store"): r for r in _rows(self._soft("/status/datastore-usage"))}
        stores: list[BackupStore] = []
        blind: list[str] = []
        for row in listed:
            name = str(row["store"])
            if self._only and name not in self._only:
                continue
            store, whole = self._store(name, usage.get(name) or {})
            if store.total_gib > 0:
                stores.append(store)
            if not whole:
                blind.append(name)
        missing = sorted(set(self._only) - {str(r["store"]) for r in listed})
        if missing:
            log.warning("%s: no datastore %s, or the token can't see it",
                        self.endpoint, ", ".join(missing))
            blind.extend(missing)
        return BackupSite(endpoint=self.endpoint, stores=tuple(stores), blind=tuple(blind))

    def _store(self, name: str, usage: dict) -> tuple[BackupStore, bool]:
        """a store, and whether its backups could be listed. one in maintenance keeps its
        size, so its share of the card isn't the others'"""
        base = f"/admin/datastore/{urllib.parse.quote(name, safe='')}"
        status: Any = {}
        groups: tuple[BackupGroup, ...] | None = None
        try:
            status = self._get(f"{base}/status")
            status = status if isinstance(status, dict) else {}
            groups = self._groups(name, base)
        except PbsError as exc:
            log.warning("%s: datastore %s not read: %s", self.endpoint, name, exc)
        store = BackupStore(
            name=name,
            total_gib=_gib(status.get("total", usage.get("total"))),
            used_gib=_gib(status.get("used", usage.get("used"))),
            avail_gib=_gib(status.get("avail", usage.get("avail"))),
            groups=groups or (),
            full_on=_day(usage.get("estimated-full-date")),
        )
        return store, groups is not None

    def _groups(self, name: str, base: str) -> tuple[BackupGroup, ...]:
        try:
            listed = self._get(f"{base}/namespace")
        except PbsSilent:
            raise
        except PbsError:
            listed = None
        if listed is None:
            log.warning("%s: %s: namespaces not read, only the root namespace counts",
                        self.endpoint, name)
        spaces = [str(r.get("ns") or "") for r in _rows(listed)]
        groups: dict[tuple[str, str, str], list[BackupSnapshot]] = {}
        for ns in spaces or [""]:
            found = self._get(f"{base}/snapshots", **({"ns": ns} if ns else {}))
            for row in _rows(found):
                kind, gid = str(row.get("backup-type") or ""), str(row.get("backup-id") or "")
                when = row.get("backup-time")
                if not kind or not gid or not isinstance(when, int | float):
                    continue
                groups.setdefault((ns, kind, gid), []).append(
                    BackupSnapshot(
                        time=datetime.fromtimestamp(when, UTC),
                        size_bytes=_size(row),
                        protected=bool(row.get("protected")),
                        comment=str(row.get("comment") or ""),
                    )
                )
        return tuple(
            BackupGroup(store=name, ns=ns, kind=kind, id=gid,
                        snapshots=tuple(sorted(snaps, key=lambda s: s.time)))
            for (ns, kind, gid), snaps in sorted(groups.items())
        )

    def write_grants(self) -> list[str] | None:
        """what this login may do that clont has no use for, none when pbs doesn't say"""
        return beyond_reading(self._soft("/access/permissions"))

    def _get(self, path: str, /, **params: object) -> Any:
        return self._call("GET", path, params=params)

    def _soft(self, path: str, /, **params: object) -> Any:
        # an older pbs or a narrower grant, the read goes on without it
        try:
            return self._get(path, **params)
        except PbsError as exc:
            log.debug("%s: %s not read: %s", self.endpoint, path, exc)
            return None

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, object] | None = None,
        form: dict[str, str] | None = None,
    ) -> Any:
        if method != "GET" and (method, path) != LOGIN:
            raise PbsError(f"{method} {path}: clont only reads, not sent")
        url = f"https://{self.endpoint}:{self.port}/api2/json{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = dict(self._headers)
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(  # noqa: S310
            url, data=body, headers=headers, method=method
        )
        self.calls.append((method, path))
        try:
            payload = self._fetch(request)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise ConfigError(f"{self.endpoint}: pbs login refused for {self._user}") from None
            kind = PbsSilent if exc.code >= 500 else PbsError
            raise kind(f"{method} {path}: http {exc.code} {exc.reason}") from None
        except (ValueError, http.client.HTTPException) as exc:
            # a proxy's html page, or a body cut short. its repr may quote all of it
            raise PbsSilent(f"{method} {path}: no json came back, {exc}") from None
        except OSError as exc:
            refused = untrusted(exc, self.endpoint, self._ca_bundle, OWN_CA)
            if refused is not None:
                raise refused from None
            # a timeout, a reset, no route: one store with hung disks is not the server
            raise PbsSilent(f"{method} {path}: {exc}") from None
        return payload.get("data") if isinstance(payload, dict) else None

    def _fetch(self, request: urllib.request.Request) -> Any:
        """the one place that touches the network, tests swap it"""
        return fetch_json(request, timeout=TIMEOUT_SECONDS, context=self._ssl)

    def _ssl_context(self) -> ssl.SSLContext:
        if not self._verify_ssl:
            log.warning("pbs tls verification is off for %s", self.endpoint)
        return tls_context(verify=self._verify_ssl, ca_bundle=self._ca_bundle)


def _rows(value: object) -> list[dict]:
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _size(row: dict) -> int:
    """a snapshot's logical size: pbs's own sum, else its files'"""
    size = row.get("size")
    if isinstance(size, int | float) and not isinstance(size, bool) and size >= 0:
        return int(size)
    files = row.get("files")
    return sum(
        int(f["size"]) for f in (files if isinstance(files, list) else ())
        if isinstance(f, dict) and isinstance(f.get("size"), int | float)
    )


def _gib(value: object) -> Decimal:
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        return Decimal(int(value)) / BYTES_PER_GIB
    return Decimal(0)


def _day(value: object) -> date | None:
    # an epoch, or -1 / 0 while pbs has no guess
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        return datetime.fromtimestamp(value, UTC).date()
    return None
