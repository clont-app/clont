"""the proxmox ve wire: rest gets over stdlib urllib, read-only, no sdk

one cluster (or one standalone node) is one pool, its nodes are the hosts, every storage
that can hold guest disks is a datastore, qemu vms and lxc containers are the vms. the
shapes are the same `inventory.py` dataclasses the vsphere pass builds, so pricing and
waste run on them unchanged.

the whole pass is gets, plus one post to `/access/ticket` when the login is a user and
not an api token. that is what lets it run under the built-in `PVEAuditor` role on `/`.
`calls` records every request, so a test can hold it to that.

not read here: datastore files (gc needs vmdk-shaped layouts), clone events, cns.
snapshots come back with no size, proxmox does not say what a snapshot holds.
"""

from __future__ import annotations

import json
import math
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from clont.core.errors import ConfigError
from clont.core.logging import get_logger
from clont.providers.onprem.inventory import (
    BYTES_PER_GIB,
    DEFAULT_TAG_KEYS,
    Datastore,
    Host,
    Pool,
    SiteInventory,
    Snapshot,
    Vm,
    owner_tags,
)
from clont.providers.onprem.metrics import CPU_PCT, RAM_PCT, Samples, usage_rows

log = get_logger("clont.providers.onprem.proxmox")

DEFAULT_PORT = 8006
TIMEOUT_SECONDS = 30
# the built-in read-only role, what preflight asks for
ROLE = "PVEAuditor"
# a storage that can't hold a guest disk (iso, backup only) is not vm capacity
GUEST_CONTENT = frozenset({"images", "rootdir"})
QEMU_DISK = re.compile(r"^(ide|sata|scsi|virtio|efidisk|tpmstate|unused)\d+$")
LXC_DISK = re.compile(r"^(rootfs|mp\d+|unused\d+)$")
_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)\s*$", re.IGNORECASE)
_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
# same as metrics.MIN_SAMPLES, two days of history, in seconds so any rrd step works
MIN_HISTORY_SECONDS = 2 * 86400
# rrd fractions -> metrics' hundredths of a percent
HUNDREDTHS = 10000
RUNNING = "running"


class NoPermission(Exception):  # noqa: N818 - preflight matches vsphere's fault name
    """a 403, the login lacks a privilege"""


class ProxmoxError(Exception):
    """any other api failure"""


class ProxmoxInventory:
    """a read-only inventory session against one proxmox ve cluster or node"""

    def __init__(
        self,
        endpoint: str,
        user: str,
        password: str,
        *,
        port: int = DEFAULT_PORT,
        verify_ssl: bool = True,
        ca_bundle: str | None = None,
        tag_keys: tuple[str, ...] | list[str] = DEFAULT_TAG_KEYS,
    ) -> None:
        if not endpoint:
            raise ConfigError("proxmox endpoint is empty")
        self._tag_keys = tuple(tag_keys)
        self.endpoint = endpoint
        self.port = port
        self._user = user
        self._password = password
        self._verify_ssl = verify_ssl
        self._ca_bundle = ca_bundle
        self._ssl: ssl.SSLContext | None = None
        self._headers: dict[str, str] = {}
        self._status: list[dict] = []
        self._connected = False
        self.instance_uuid: str | None = None
        # the provider reads these off every session, none of them happens here
        self.browse_denied: list[str] = []
        self.clones_failed = False
        self.cns_failed = False
        # (method, path) of every request, in order
        self.calls: list[tuple[str, str]] = []

    def __enter__(self) -> ProxmoxInventory:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def token(self) -> bool:
        # `user@realm!tokenid` is an api token, anything else logs in for a ticket
        return "!" in self._user

    def connect(self) -> None:
        self._ssl = self._ssl_context()
        if self.token:
            self._headers = {"Authorization": f"PVEAPIToken={self._user}={self._password}"}
        else:
            found = self._call(
                "POST", "/access/ticket", form={"username": self._user, "password": self._password}
            )
            ticket = _text(found.get("ticket")) if isinstance(found, dict) else ""
            if not ticket:
                raise ConfigError(f"{self.endpoint}: login as {self._user} returned no ticket")
            self._headers = {
                "Cookie": f"PVEAuthCookie={ticket}",
                "CSRFPreventionToken": _text(found.get("CSRFPreventionToken")),
            }
        self._connected = True
        self._status = _rows(self.get("/cluster/status"))
        self.instance_uuid = _cluster_id(self._status)
        log.debug("connected to %s (%s)", self.endpoint, self.instance_uuid)

    def close(self) -> None:
        # a ticket is not a server session, nothing to log out of
        self._headers = {}
        self._connected = False

    def browse_grants(self) -> dict[str, bool] | None:
        return None

    def site(self, *, usage_window_days: int = 0, **_vsphere_only: object) -> SiteInventory:
        """one pass: nodes, guest storages, vms and cts, measured usage if asked"""
        self._require()
        cluster = next((r for r in self._status if r.get("type") == "cluster"), None)
        nodes = sorted(_rows(self.get("/nodes")), key=lambda r: _text(r.get("node")))
        online = {
            _text(r.get("node")) for r in nodes if _text(r.get("status")) == "online"
        }
        hosts = [h for h in (self._host(r, online) for r in nodes) if h is not None]
        datastores, volumes = self._storages(sorted(online))
        guests = _rows(self.get("/cluster/resources", type="vm"))
        vms = [
            self._vm(r, online, datastores, volumes) for r in guests if r.get("vmid") is not None
        ]
        vms.sort(key=lambda vm: vm.uid)

        on_ds: dict[str, list[str]] = {}
        for vm in vms:
            for uid in vm.datastores:
                on_ds.setdefault(uid, []).append(vm.uid)
        stores = tuple(
            replace(ds, vms=tuple(on_ds.get(ds.uid, ())))
            for ds in sorted(datastores.values(), key=lambda ds: ds.uid)
        )
        names = {h.name for h in hosts}
        placed = tuple(vm for vm in vms if vm.host in names)
        pools: tuple[Pool, ...] = ()
        if hosts:
            if cluster is not None:
                name, kind = _text(cluster.get("name")) or self.endpoint, "cluster"
            else:
                name, kind = hosts[0].name, "host"
            pools = (Pool(name, kind, None, tuple(hosts), stores, placed),)
        site = SiteInventory(
            pools=pools,
            orphan_vms=tuple(vm for vm in vms if vm.host not in names),
            datastores=stores,
        )
        if usage_window_days > 0:
            samples, min_samples = self.samples(site.vms(), usage_window_days, online)
            if samples:
                site.usage.update(usage_rows(site.vms(), samples, min_samples=min_samples))
        log.info(
            "%s: %d pools, %d hosts, %d vms, %d datastores, %d measured",
            self.endpoint,
            len(pools),
            len(hosts),
            len(vms),
            len(stores),
            len(site.usage),
        )
        return site

    def samples(
        self, vms: tuple[Vm, ...], window_days: int, online: set[str], *, now: float | None = None
    ) -> tuple[Samples, int]:
        """cpu and ram per running guest off its rrd, and the sample count two days makes"""
        timeframe = "week" if window_days <= 7 else "month"
        cutoff = (time.time() if now is None else now) - window_days * 86400
        out: Samples = {}
        steps: list[float] = []
        for vm in vms:
            if not vm.running or vm.host not in online:
                continue
            kind, vmid = vm.uid.split("/", 1)
            found = self._try(
                f"/nodes/{vm.host}/{kind}/{vmid}/rrddata", timeframe=timeframe, cf="AVERAGE"
            )
            rows = sorted(
                (r for r in _rows(found) if _num(r.get("time")) >= cutoff),
                key=lambda r: _num(r.get("time")),
            )
            cpu: list[float] = []
            ram: list[float] = []
            ram_bytes = float(vm.ram_gib * BYTES_PER_GIB)
            for row in rows:
                # a slot with no data (guest was off, node rebooting) has no cpu key
                if row.get("cpu") is None or row.get("mem") is None:
                    continue
                total = _num(row.get("maxmem")) or ram_bytes
                if total <= 0:
                    continue
                cpu.append(_num(row.get("cpu")) * HUNDREDTHS)
                ram.append(_num(row.get("mem")) / total * HUNDREDTHS)
            times = [_num(r.get("time")) for r in rows]
            steps.extend(b - a for a, b in zip(times, times[1:], strict=False) if b > a)
            out[vm.uid] = {CPU_PCT: cpu, RAM_PCT: ram}
        if not steps:
            return out, 1
        steps.sort()
        step = steps[len(steps) // 2]
        return out, max(1, math.ceil(MIN_HISTORY_SECONDS / step))

    def get(self, path: str, **params: object) -> Any:
        return self._call("GET", path, params=params)

    def _try(self, path: str, **params: object) -> Any:
        # one node or guest failing is not the pass, a missing privilege still is
        try:
            return self.get(path, **params)
        except (ProxmoxError, urllib.error.URLError, TimeoutError, OSError) as exc:
            log.warning("%s: %s unreadable: %s", self.endpoint, path, exc)
            return None

    def _host(self, row: dict, online: set[str]) -> Host | None:
        name = _text(row.get("node"))
        if name in online:
            status = self._try(f"/nodes/{name}/status")
            if isinstance(status, dict):
                cpu = status.get("cpuinfo") if isinstance(status.get("cpuinfo"), dict) else {}
                mem = status.get("memory") if isinstance(status.get("memory"), dict) else {}
                cores = _int(cpu.get("cores"))  # pve sums cores over all sockets already
                ram = _int(mem.get("total"))
                if cores > 0 and ram > 0:
                    return Host(
                        name=name,
                        cores=cores,
                        threads=_int(cpu.get("cpus")) or cores,
                        ram_gib=Decimal(ram) / BYTES_PER_GIB,
                        powered_on=True,
                        version=_version(status.get("pveversion")),
                    )
        # offline, or status unreadable: /nodes only knows logical cpus, an upper bound
        cpus, ram = _int(row.get("maxcpu")), _int(row.get("maxmem"))
        if cpus <= 0 or ram <= 0:
            log.warning("%s: node %s reports no cpu or memory, left out", self.endpoint, name)
            return None
        log.warning(
            "%s: node %s is %s, sized off its last known %d cpus (threads, not cores)",
            self.endpoint,
            name,
            _text(row.get("status")) or "unknown",
            cpus,
        )
        return Host(
            name=name,
            cores=cpus,
            threads=cpus,
            ram_gib=Decimal(ram) / BYTES_PER_GIB,
            powered_on=name in online,
        )

    def _storages(
        self, nodes: list[str]
    ) -> tuple[dict[str, Datastore], dict[str, tuple[int, int | None]]]:
        """datastore uid -> datastore, and volid -> (size, used) off the content lists"""
        out: dict[str, Datastore] = {}
        mounts: dict[str, list[str]] = {}
        volumes: dict[str, tuple[int, int | None]] = {}
        held: dict[str, int] = {}
        for node in nodes:
            for row in _rows(self._try(f"/nodes/{node}/storage")):
                sid = _text(row.get("storage"))
                content = set(_text(row.get("content")).split(","))
                total = _int(row.get("total"))
                if not sid or not content & GUEST_CONTENT or total <= 0:
                    continue
                if row.get("active") is not None and not _int(row.get("active")):
                    continue
                shared = bool(_int(row.get("shared")))
                uid = _ds_uid(sid, node, shared)
                mounts.setdefault(uid, []).append(node)
                if uid in out:
                    continue
                used = _int(row.get("used"))
                free = _int(row.get("avail")) or max(total - used, 0)
                held[uid] = 0
                for item in _rows(self._try(f"/nodes/{node}/storage/{sid}/content")):
                    volid = _text(item.get("volid"))
                    if not volid or _text(item.get("content")) not in GUEST_CONTENT:
                        continue
                    size = _int(item.get("size"))
                    raw = item.get("used")
                    used_bytes = _int(raw) if raw is not None else None
                    volumes[_vol_key(volid, node, shared)] = (size, used_bytes)
                    held[uid] += size
                out[uid] = Datastore(
                    uid=uid,
                    name=sid if shared else f"{node}/{sid}",
                    capacity_gib=Decimal(total) / BYTES_PER_GIB,
                    free_gib=Decimal(free) / BYTES_PER_GIB,
                    provisioned_gib=Decimal(max(total - free, held[uid])) / BYTES_PER_GIB,
                    kind=_text(row.get("type")) or None,
                )
        for uid, ds in out.items():
            out[uid] = replace(ds, mount_hosts=tuple(sorted(set(mounts.get(uid, ())))))
        return out, volumes

    def _vm(
        self,
        row: dict,
        online: set[str],
        datastores: dict[str, Datastore],
        volumes: dict[str, tuple[int, int | None]],
    ) -> Vm:
        kind = _text(row.get("type")) or "qemu"
        vmid = _text(row.get("vmid"))
        node = _text(row.get("node"))
        uid = f"{kind}/{vmid}"
        config: dict = {}
        if node in online:
            found = self._try(f"/nodes/{node}/{kind}/{vmid}/config")
            config = found if isinstance(found, dict) else {}
        snapshots: tuple[Snapshot, ...] = ()
        if config.get("parent"):
            # `parent` in the config is the newest snapshot, none means there are none
            snapshots = _snapshots(uid, self._try(f"/nodes/{node}/{kind}/{vmid}/snapshot"))

        disk = committed = 0
        stores: set[str] = set()
        disks = _disks(kind, config)
        for storage, volid, size in disks:
            shared_uid, local_uid = _ds_uid(storage, node, True), _ds_uid(storage, node, False)
            ds_uid = shared_uid if shared_uid in datastores else local_uid
            listed = volumes.get(_vol_key(volid, node, ds_uid == shared_uid))
            full = size or (listed[0] if listed else 0)
            used = listed[1] if listed and listed[1] is not None else full
            disk += full
            committed += min(used, full) if full else used
            if ds_uid in datastores:
                stores.add(ds_uid)
        if not disks:
            # no config read, the cluster's own number is all there is
            disk = committed = _int(row.get("maxdisk"))

        vcpu = _int(config.get("cores")) if kind == "lxc" and config.get("cores") else 0
        vcpu = vcpu or _int(row.get("maxcpu"))
        ram = _int(row.get("maxmem"))
        # both ride on the cluster resource row, no extra call. the config carries the same
        # tags, the row is used so a guest on an offline node still has its owner
        pool = _text(row.get("pool")) or None
        return Vm(
            uid=uid,
            name=_text(row.get("name")) or uid,
            host=node or None,
            powered_on=_text(row.get("status")) == RUNNING,
            template=bool(_int(row.get("template")) or _int(config.get("template"))),
            vcpu=vcpu,
            ram_gib=Decimal(ram) / BYTES_PER_GIB,
            disk_gib=Decimal(disk) / BYTES_PER_GIB,
            committed_gib=Decimal(committed) / BYTES_PER_GIB,
            incomplete=vcpu <= 0 or ram <= 0,
            bios_uuid=_smbios_uuid(config.get("smbios1")),
            snapshots=snapshots,
            datastores=tuple(sorted(stores)),
            tags=owner_tags(row.get("tags"), self._tag_keys, pool),
            pool=pool,
        )

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, object] | None = None,
        form: dict[str, str] | None = None,
    ) -> Any:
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
                raise ConfigError(f"{self.endpoint}: login refused for {self._user}") from None
            if exc.code == 403:
                raise NoPermission(f"{method} {path}: {exc.reason}") from None
            raise ProxmoxError(f"{method} {path}: http {exc.code} {exc.reason}") from None
        return payload.get("data") if isinstance(payload, dict) else None

    def _fetch(self, request: urllib.request.Request) -> Any:
        """the one place that touches the network, tests swap it"""
        with urllib.request.urlopen(  # noqa: S310 - https to the configured host only
            request, timeout=TIMEOUT_SECONDS, context=self._ssl
        ) as resp:
            return json.loads(resp.read() or b"null")

    def _require(self) -> None:
        if not self._connected:
            raise ConfigError("proxmox session is not connected")

    def _ssl_context(self) -> ssl.SSLContext:
        if not self._verify_ssl:
            log.warning("proxmox tls verification is off for %s", self.endpoint)
            return ssl._create_unverified_context()  # noqa: S323
        return ssl.create_default_context(cafile=self._ca_bundle)


def _cluster_id(status: list[dict]) -> str | None:
    """a stable id for the cluster, or for the node when it stands alone"""
    nodes = sorted(_text(r.get("name")) for r in status if r.get("type") == "node")
    cluster = next((r for r in status if r.get("type") == "cluster"), None)
    if cluster is not None:
        seed = f"proxmox:cluster:{_text(cluster.get('name'))}:{','.join(nodes)}"
    elif nodes:
        seed = f"proxmox:node:{nodes[0]}"
    else:
        return None
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


def _disks(kind: str, config: dict) -> list[tuple[str, str, int]]:
    """(storage, volid, size bytes) for every guest disk in a config, cdroms left out"""
    pattern = QEMU_DISK if kind == "qemu" else LXC_DISK
    out = []
    for key, value in sorted(config.items()):
        if not pattern.match(key) or not isinstance(value, str):
            continue
        volume, *rest = value.split(",")
        options = dict(part.split("=", 1) for part in rest if "=" in part)
        if options.get("media") == "cdrom":
            continue
        # `none`, or a passthrough `/dev/...`, is no storage's space
        if ":" not in volume or volume.startswith("/"):
            continue
        out.append((volume.split(":", 1)[0], volume, _bytes(options.get("size"))))
    return out


def _snapshots(vm_uid: str, found: object) -> tuple[Snapshot, ...]:
    rows = {
        _text(r.get("name")): r
        for r in _rows(found)
        if _text(r.get("name")) and _text(r.get("name")) != "current"
    }

    def path(name: str) -> str:
        parts, seen = [], set()
        while name in rows and name not in seen:
            seen.add(name)
            parts.append(name)
            name = _text(rows[name].get("parent"))
        return " / ".join(reversed(parts))

    out = []
    for name, row in rows.items():
        when = _num(row.get("snaptime"))
        out.append(
            Snapshot(
                uid=f"{vm_uid}@{name}",
                name=name,
                path=path(name),
                created=datetime.fromtimestamp(when, UTC) if when > 0 else None,
            )
        )
    out.sort(key=lambda s: (s.created or datetime.min.replace(tzinfo=UTC), s.name))
    return tuple(out)


def _smbios_uuid(value: object) -> str | None:
    for part in _text(value).split(","):
        key, _, val = part.partition("=")
        if key.strip() == "uuid" and val.strip():
            return val.strip()
    return None


def _bytes(value: object) -> int:
    # `32G`, `4M`, `528K`, a bare number is bytes
    match = _SIZE.match(_text(value))
    if not match:
        return 0
    return int(Decimal(match.group(1)) * _UNITS[match.group(2).upper()])


def _ds_uid(storage: str, node: str, shared: bool) -> str:
    # a local storage is one per node, `local-lvm` on two nodes is two arrays
    return f"storage/{storage}" if shared else f"storage/{node}/{storage}"


def _vol_key(volid: str, node: str, shared: bool) -> str:
    return volid if shared else f"{node}/{volid}"


def _version(value: object) -> str | None:
    # `pve-manager/9.0.3/025864202ebb6109` -> `9.0.3`
    parts = _text(value).split("/")
    return parts[1] if len(parts) > 1 and parts[1] else (_text(value) or None)


def _rows(value: object) -> list[dict]:
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _int(value: object) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        pass
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0


def _num(value: object) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0
