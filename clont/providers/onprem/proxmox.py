"""the proxmox ve wire: rest gets over stdlib urllib, read-only, no sdk

one cluster (or one standalone node) is one pool, its nodes are the hosts, every storage
that can hold guest disks is a datastore, qemu vms and lxc containers are the vms. the
shapes are the same `inventory.py` dataclasses the vsphere pass builds, so pricing and
waste run on them unchanged.

the whole pass is gets, plus one post to `/access/ticket` when the login is a user and
not an api token. that is what lets it run under the built-in `PVEAuditor` role on `/`.
`calls` records every request, so a test can hold it to that.

not read here: datastore files (gc needs vmdk-shaped layouts), clone events, cns.
a snapshot is sized only where the storage says what it holds: its ram state's volume,
and a sparse zfs zvol or subvol, whose used minus refer is its snapshots. lvm-thin, rbd
and qcow2 don't say, and the waste pass names them instead of guessing.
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
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from clont.core.errors import ConfigError
from clont.core.logging import get_logger
from clont.providers.onprem.inventory import (
    BYTES_PER_GIB,
    DEFAULT_TAG_KEYS,
    Datastore,
    GuestVolumes,
    Host,
    Pool,
    SiteInventory,
    Snapshot,
    Subscription,
    Vm,
    Volume,
    owner_tags,
)
from clont.providers.onprem.history import Rebuilt, Slots, rebuild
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
# how pve names a guest volume: `vm-101-disk-0`, `base-9000-disk-1`, `subvol-200-disk-0`
_GUEST_NAME = re.compile(r"^(vm|base|subvol|basevol)-(\d+)-\S+$")
# storages whose every guest volume the node report lists, Sys.Audit is enough
REPORT_TYPES = frozenset({"lvmthin", "lvm", "zfspool"})
REPORT_SECTIONS = ("lvs", "zfs list")
_PCT = re.compile(r"^\d+(?:\.\d+)?$")
# pve's own key pattern: pve<sockets><level>-, an arm64 key has `arm-` after it
_SUB_KEY = re.compile(r"^pve([1248])([cbsp])-")
SUB_LEVELS = {"c": "community", "b": "basic", "s": "standard", "p": "premium"}
# same as metrics.MIN_SAMPLES, two days of history, in seconds so any rrd step works
MIN_HISTORY_SECONDS = 2 * 86400
# rrd fractions -> metrics' hundredths of a percent
HUNDREDTHS = 10000
RUNNING = "running"
# the longest series with a slot a day or finer on both rrd formats
_MONTH = {"timeframe": "month", "cf": "AVERAGE"}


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
        reports: dict[str, tuple[float, str]] | None = None,
        report_max_age: float = 0.0,
    ) -> None:
        if not endpoint:
            raise ConfigError("proxmox endpoint is empty")
        # node -> (monotonic time, text) of its report, kept by the provider across passes
        self._reports = {} if reports is None else reports
        self._report_max_age = report_max_age
        self._read: dict[str, str | None] = {}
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
        self._headers = self._login()
        self._connected = True
        self._status = _rows(self.get("/cluster/status"))
        self.instance_uuid = _cluster_id(self._status)
        log.debug("connected to %s (%s)", self.endpoint, self.instance_uuid)

    def _login(self) -> dict[str, str]:
        if self.token:
            return {"Authorization": f"PVEAPIToken={self._user}={self._password}"}
        found = self._call(
            "POST", "/access/ticket", form={"username": self._user, "password": self._password}
        )
        ticket = _text(found.get("ticket")) if isinstance(found, dict) else ""
        if not ticket:
            raise ConfigError(f"{self.endpoint}: login as {self._user} returned no ticket")
        return {
            "Cookie": f"PVEAuthCookie={ticket}",
            "CSRFPreventionToken": _text(found.get("CSRFPreventionToken")),
        }

    def close(self) -> None:
        # a ticket is not a server session, nothing to log out of
        self._headers = {}
        self._connected = False

    def browse_grants(self) -> dict[str, bool] | None:
        return None

    def site(
        self, *, usage_window_days: int = 0, browse: bool = False, **_vsphere_only: object
    ) -> SiteInventory:
        """one pass: nodes, guest storages, vms and cts, measured usage if asked. `browse`
        is the waste pass: it also reads what every guest points at, for leftover volumes"""
        self._require()
        cluster = next((r for r in self._status if r.get("type") == "cluster"), None)
        nodes = sorted(_rows(self.get("/nodes")), key=lambda r: _text(r.get("node")))
        online = {
            _text(r.get("node")) for r in nodes if _text(r.get("status")) == "online"
        }
        hosts = [h for h in (self._host(r, online) for r in nodes) if h is not None]
        # what each storage is: the report's vg / pool, and where it lives for a peer
        defined = self._soft("/storage")
        config = (
            {_text(r.get("storage")): r for r in _rows(defined)}
            if isinstance(defined, list)
            else None
        )
        datastores, volumes, listing = self._storages(sorted(online), config or {})
        # what each thin or zfs volume holds, off the node report. a waste pass reads it
        # fresh, a pass that only bills takes one a few hours old
        held, snapped = self._occupancy(datastores, config, fresh=browse)
        replicas = self._replicas()
        guests = _rows(self.get("/cluster/resources", type="vm"))
        configs: dict[str, dict | None] = {}
        vms = [
            self._vm(r, online, datastores, volumes, configs, held, replicas or {})
            for r in guests
            if r.get("vmid") is not None
        ]
        vms.sort(key=lambda vm: vm.uid)
        datastores = self._promised(datastores, vms, configs, held, replicas or {})
        datastores = self._ceph(datastores, config, sorted(online))
        guest_volumes = None
        if browse:
            found, whole, why = self._listing(datastores, listing, config)
            taken: dict[str, dict[str, dict]] = {}
            guest_volumes = self._guest_volumes(
                vms, configs, datastores, (found, whole, why), online, replicas, taken
            )
            by_key = {v.key: v for v in found}
            vms = [
                self._sized(
                    vm, taken.get(vm.uid), by_key, snapped, datastores,
                    vm.uid.split("/", 1)[1] in (replicas or {}),
                )
                for vm in vms
            ]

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
            volumes=guest_volumes,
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

    def get(self, path: str, /, **params: object) -> Any:
        # positional-only: some pve calls take a `path` field of their own
        return self._call("GET", path, params=params)

    def history(self, site: SiteInventory, days: list[date]) -> Rebuilt:
        """`days` put back off each node's and guest's month rrd (30 days on pve 9, 35 on
        8). one read per node and guest, the same reads the ui's graphs make"""
        self._require()
        online = {h.name for p in site.pools for h in p.hosts if h.powered_on}
        nodes: dict[str, Slots | None] = {}
        for name in sorted({h.name for p in site.pools for h in p.hosts}):
            found = self._try(f"/nodes/{name}/rrddata", **_MONTH) if name in online else None
            nodes[name] = Slots.of(found) if isinstance(found, list) else None
        guests: dict[str, Slots | None] = {}
        for vm in site.vms():
            if vm.host not in online:
                guests[vm.uid] = None
                continue
            kind, vmid = vm.uid.split("/", 1)
            found = self._try(f"/nodes/{vm.host}/{kind}/{vmid}/rrddata", **_MONTH)
            guests[vm.uid] = Slots.of(found) if isinstance(found, list) else None
        return rebuild(site, nodes, guests, days, now=time.time())

    def _try(self, path: str, /, **params: object) -> Any:
        # one node or guest failing is not the pass, a missing privilege still is
        try:
            return self.get(path, **params)
        except (ProxmoxError, urllib.error.URLError, TimeoutError, OSError) as exc:
            log.warning("%s: %s unreadable: %s", self.endpoint, path, exc)
            return None

    def _soft(self, path: str, /, **params: object) -> Any:
        """the leftover reads: a role without one turns the verdict off, not the pass"""
        try:
            return self._try(path, **params)
        except NoPermission as exc:
            log.warning("%s: %s refused, leftover volumes not judged: %s", self.endpoint, path, exc)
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
                        sockets=_int(cpu.get("sockets")) or None,
                        subscription=_subscription(self._try(f"/nodes/{name}/subscription")),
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
        self, nodes: list[str], config: dict[str, dict]
    ) -> tuple[
        dict[str, Datastore], dict[str, tuple[int, int | None]], tuple[list[Volume], set[str]]
    ]:
        """datastore uid -> datastore, volid -> (size, used) off the content lists, and the
        guest volumes listed with the datastores whose list came back at all.

        pve lists a guest volume only to a token that may change it (`VM.Config.Disk` on
        the guest, `Datastore.Allocate` on the storage), so under PVEAuditor the list holds
        isos and templates only. `_listing` fills in what the node report shows
        """
        out: dict[str, Datastore] = {}
        mounts: dict[str, list[str]] = {}
        volumes: dict[str, tuple[int, int | None]] = {}
        held: dict[str, int] = {}
        listed: list[Volume] = []
        answered: set[str] = set()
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
                found = self._try(f"/nodes/{node}/storage/{sid}/content")
                if isinstance(found, list):
                    answered.add(uid)
                for item in _rows(found):
                    volid = _text(item.get("volid"))
                    if not volid or _text(item.get("content")) not in GUEST_CONTENT:
                        continue
                    size = _int(item.get("size"))
                    raw = item.get("used")
                    used_bytes = _int(raw) if raw is not None else None
                    volumes[_vol_key(volid, node, shared)] = (size, used_bytes)
                    held[uid] += size
                    when = _num(item.get("ctime"))
                    listed.append(
                        Volume(
                            key=_volume_key(uid, volid),
                            volid=volid,
                            datastore=uid,
                            vmid=_text(item.get("vmid")),
                            size_gib=Decimal(size) / BYTES_PER_GIB,
                            created=datetime.fromtimestamp(when, UTC) if when > 0 else None,
                        )
                    )
                out[uid] = Datastore(
                    uid=uid,
                    name=sid if shared else f"{node}/{sid}",
                    capacity_gib=Decimal(total) / BYTES_PER_GIB,
                    free_gib=Decimal(free) / BYTES_PER_GIB,
                    provisioned_gib=Decimal(max(total - free, held[uid])) / BYTES_PER_GIB,
                    kind=_text(row.get("type")) or None,
                    url=_storage_id(config.get(sid), config) if shared else None,
                )
        for uid, ds in out.items():
            out[uid] = replace(ds, mount_hosts=tuple(sorted(set(mounts.get(uid, ())))))
        return out, volumes, (listed, answered)

    def _listing(
        self,
        datastores: dict[str, Datastore],
        listing: tuple[list[Volume], set[str]],
        config: dict[str, dict] | None,
    ) -> tuple[list[Volume], set[str], dict[str, str]]:
        """every guest volume a read-only token can see, the datastores listed whole, and
        why the rest aren't.

        a thin lvm, plain lvm or zfs pool is read off the node report (`# lvs`,
        `# zfs list`), which Sys.Audit gets whole. any other storage counts only if this
        token happens to see every guest volume in its content list. clont never asks for
        the privileges that takes, they can change disks
        """
        listed, answered = listing
        by_key = {v.key: v for v in listed}
        found: dict[str, Volume] = {}
        whole: set[str] = set()
        why: dict[str, str] = {}
        everything: dict | None = None
        twins = _same_backing(datastores, config)
        for uid, ds in sorted(datastores.items()):
            sid = uid.rsplit("/", 1)[-1]
            kind = ds.kind or ""
            if uid in twins:
                # each id lists the other's disks, and a guest names only one of them
                why[uid] = (
                    f"{', '.join(twins[uid])} is on the same {_backing_name(kind)}, so a "
                    "volume of one would read as nobody's on the other"
                )
                continue
            if kind in REPORT_TYPES and config is not None and sid in config:
                node = ds.mount_hosts[0] if ds.mount_hosts else ""
                text = self._report(node, fresh=True) if node else None
                rows = _report_volumes(text or "", config[sid])
                if rows is None:
                    why[uid] = f"the node report of {node or 'its node'} didn't come back"
                    continue
                for name, size, exact in rows:
                    volid = f"{sid}:{name}"
                    key = _volume_key(uid, volid)
                    # a token that may list it knows when it was made, the report doesn't
                    known = by_key.get(key)
                    found[key] = Volume(
                        key=key,
                        volid=volid,
                        datastore=uid,
                        vmid=_name_vmid(name),
                        size_gib=Decimal(size) / BYTES_PER_GIB,
                        created=known.created if known else None,
                        exact=exact,
                    )
                whole.add(uid)
                continue
            if uid not in answered:
                why[uid] = "its volume list didn't come back"
                continue
            if everything is None:
                everything = self._soft("/access/permissions") or {}
            if not self._lists_guest_volumes(sid, everything):
                why[uid] = (
                    f"pve lists the guest volumes of {kind or 'this'} storage only to a "
                    "token that may change them, and clont reads with a read-only one"
                )
                continue
            for volume in listed:
                if volume.datastore == uid:
                    found[volume.key] = volume
            whole.add(uid)
        return sorted(found.values(), key=lambda v: v.key), whole, why

    def _report(self, node: str, *, fresh: bool) -> str | None:
        """a node's report, once a pass. it is seconds of work on the node, so a pass
        that only bills takes one up to `report_max_age` old; a stale one beats none"""
        if node in self._read:
            return self._read[node]
        kept = self._reports.get(node)
        if kept is not None and not fresh and time.monotonic() - kept[0] < self._report_max_age:
            text: str | None = kept[1]
        else:
            found = self._soft(f"/nodes/{node}/report")
            text = _report_kept(found) if isinstance(found, str) else None
            if text is not None:
                self._reports[node] = (time.monotonic(), text)
            elif kept is not None and not fresh:
                text = kept[1]
        self._read[node] = text
        return text

    def _occupancy(
        self, datastores: dict[str, Datastore], config: dict[str, dict] | None, *, fresh: bool
    ) -> tuple[dict[str, int], dict[str, int]]:
        """volume key -> what the volume itself holds, and -> what its snapshots hold, for
        every thin lvm, lvm and zfs volume the node report sizes. a read-only token sees
        no guest volume in a content list, so without this a thin disk bills its promise.
        an inactive thin volume prints no data%: not here, its disk bills its promise"""
        held: dict[str, int] = {}
        snapped: dict[str, int] = {}
        for uid, ds in sorted(datastores.items()):
            sid = uid.rsplit("/", 1)[-1]
            if (ds.kind or "") not in REPORT_TYPES or config is None or sid not in config:
                continue
            node = ds.mount_hosts[0] if ds.mount_hosts else ""
            text = self._report(node, fresh=fresh) if node else None
            if text is None:
                continue
            snaps = _report_snapshot_bytes(text, config[sid])
            for name, size, exact in _report_volumes(text, config[sid]) or []:
                key = _volume_key(uid, f"{sid}:{name}")
                if name in snaps:
                    snapped[key] = snaps[name]
                if exact:
                    # zfs used counts the snapshots, they are priced on their own
                    held[key] = max(size - snaps.get(name, 0), 0)
        return held, snapped

    def _promised(
        self,
        datastores: dict[str, Datastore],
        vms: list[Vm],
        configs: dict[str, dict | None],
        held: dict[str, int],
        replicas: dict[str, tuple[str, ...]],
    ) -> dict[str, Datastore]:
        """what every disk on a storage may grow to: its used space plus each thin disk's
        unwritten promise, at least every disk's size. a content list shows that to a
        token that may change disks only, the guest configs and the report show it to
        any. what thin-overcommit is judged on"""
        size: dict[str, dict[str, int]] = {}
        for vm in vms:
            config = configs.get(vm.uid)
            if not config:
                continue
            kind, vmid = vm.uid.split("/", 1)
            node = vm.host or ""
            for storage, volid, full in _disks(kind, config):
                key = _resolve(volid, node, datastores)
                stores = [key]
                if key.startswith(_ds_uid(storage, node, False) + ":"):
                    stores += [
                        _volume_key(_ds_uid(storage, target, False), volid)
                        for target in replicas.get(vmid, ())
                    ]
                for one in stores:
                    # a replica counts once the job has written it
                    if one == key or one in held:
                        size.setdefault(one.split(":", 1)[0], {})[one] = full
        out = {}
        for uid, ds in datastores.items():
            disks = size.get(uid, {})
            if not disks:
                out[uid] = ds
                continue
            used = ds.capacity_gib - ds.free_gib
            unwritten = sum(
                (max(full - held[key], 0) for key, full in disks.items() if key in held), 0
            )
            promised = max(
                used + Decimal(unwritten) / BYTES_PER_GIB,
                Decimal(sum(disks.values())) / BYTES_PER_GIB,
                ds.provisioned_gib,
            )
            out[uid] = replace(ds, provisioned_gib=promised)
        return out

    def _ceph(
        self, datastores: dict[str, Datastore], config: dict[str, dict] | None, nodes: list[str]
    ) -> dict[str, Datastore]:
        """a hyperconverged ceph pool's copies and raw size. pve already reports an rbd
        storage after replication (stored plus max avail), so that stays its capacity;
        two pools on one crush root share the same max avail, and the pool counts it
        once. an external ceph (`monhost`) is another cluster's, nothing to read here"""
        rbd = {
            uid: ds for uid, ds in datastores.items()
            if ds.kind == "rbd" and config is not None
            and not _text(config.get(uid.rsplit("/", 1)[-1], {}).get("monhost"))
        }
        if not rbd or not nodes:
            return datastores
        found = self._try(f"/nodes/{nodes[0]}/ceph/pool")
        if not isinstance(found, list):
            return datastores
        pools = {_text(r.get("pool_name")): r for r in _rows(found)}
        out = dict(datastores)
        for uid, ds in rbd.items():
            sid = uid.rsplit("/", 1)[-1]
            row = pools.get(_text(config[sid].get("pool")) or "rbd")
            if row is None:
                continue
            auto = row.get("autoscale_status") if isinstance(row.get("autoscale_status"), dict) else {}
            rate = _num(auto.get("raw_used_rate")) or _num(row.get("size"))
            raw = _num(auto.get("subtree_capacity"))
            root = auto.get("crush_root_id")
            out[uid] = replace(
                ds,
                copies=Decimal(str(rate)).normalize() if rate > 0 else None,
                raw_gib=Decimal(str(raw)) / BYTES_PER_GIB if raw > 0 else None,
                free_group=f"ceph-root/{root}" if root is not None else None,
            )
        return out

    def _lists_guest_volumes(self, sid: str, everything: dict) -> bool:
        """the content list holds every guest volume: Datastore.Allocate on the storage, or
        VM.Config.Disk on every guest path"""
        path = f"/storage/{sid}"
        privs = self._soft("/access/permissions", path=path)
        held = privs.get(path) if isinstance(privs, dict) else None
        if isinstance(held, dict) and held.get("Datastore.Allocate"):
            return True
        guests = {
            p: v for p, v in everything.items() if p == "/vms" or str(p).startswith("/vms/")
        }
        return "/vms" in guests and all(
            isinstance(v, dict) and v.get("VM.Config.Disk") for v in guests.values()
        )

    def _guest_volumes(
        self,
        vms: list[Vm],
        configs: dict[str, dict | None],
        datastores: dict[str, Datastore],
        listing: tuple[list[Volume], set[str], dict[str, str]],
        online: set[str],
        replicas: dict[str, tuple[str, ...]] | None,
        taken: dict[str, dict[str, dict]] | None = None,
    ) -> GuestVolumes:
        """what every guest points at, from its config, snapshots and pending changes.

        a guest whose pointers can't all be read is blind: its vmid's volumes get no
        verdict. so is one that is locked (clone, migrate, backup, rollback) or that a
        running task names, its volumes are moving. a task list or replication list that
        doesn't come back judges nothing, an unseen restore or replica reads as a leftover.
        `taken` gets each seen guest's snapshot configs, by snapshot name
        """
        found, answered, unlisted = listing
        busy = self._busy(online)
        if busy is None or replicas is None:
            log.warning(
                "%s: task or replication list unreadable, leftover volumes not judged",
                self.endpoint,
            )
            unlisted = dict.fromkeys(datastores, "the task or replication list didn't come back")
            answered = set()
        elif not self._sees_all_guests():
            # a guest hidden from the token points at volumes nobody here knows of
            log.warning(
                "%s: %s has no VM.Audit on /vms, some guests may be hidden from it, "
                "leftover volumes not judged",
                self.endpoint,
                self._user,
            )
            unlisted = dict.fromkeys(datastores, "the token may not see every guest")
            answered = set()
        replicas = replicas or {}
        refs: dict[str, frozenset[str]] = {}
        unused: dict[str, tuple[tuple[str, str, str], ...]] = {}
        expected: set[str] = set()
        held: dict[str, list[str]] = {}
        blind = set(busy or ())
        for vm in vms:
            kind, vmid = vm.uid.split("/", 1)
            config = configs.get(vm.uid)
            node = vm.host or ""
            if config is None or node not in online or config.get("lock"):
                blind.add(vmid)
                continue
            parent = _text(config.get("parent"))
            if parent and parent not in {s.name for s in vm.snapshots}:
                # the snapshot list didn't come back, its volumes are the guest's too
                blind.add(vmid)
                continue
            views: list[tuple[str, dict]] = [("", config)]
            pending = self._soft(f"/nodes/{node}/{kind}/{vmid}/pending")
            if pending is None:
                blind.add(vmid)
                continue
            # the current value and the one a reboot applies, both are the guest's
            for field_ in ("value", "pending"):
                views.append(("", {_text(r.get("key")): r.get(field_) for r in _rows(pending)}))
            for snap in vm.snapshots:
                then = self._soft(f"/nodes/{node}/{kind}/{vmid}/snapshot/{snap.name}/config")
                if not isinstance(then, dict):
                    blind.add(vmid)
                    break
                views.append((snap.name, then))
            if vmid in blind:
                continue
            if taken is not None and vm.snapshots:
                taken[vm.uid] = {name: view for name, view in views if name}
            nodes = (node, *replicas.get(vmid, ()))
            keys: set[str] = set()
            for snapshot, view in views:
                for volid in _volume_refs(kind, view):
                    found_keys = _ref_keys(volid, nodes, datastores)
                    keys |= found_keys
                    if snapshot:
                        for key in found_keys:
                            held.setdefault(key, []).append(snapshot)
            refs[vm.uid] = frozenset(keys)
            expected.update(
                _resolve(volid, node, datastores) for _, volid, _ in _disks(kind, config)
            )
            detached = []
            for key, value in sorted(config.items()):
                if key.startswith("unused") and isinstance(value, str) and ":" in value:
                    volid = value.split(",", 1)[0]
                    detached.append((key, volid, _resolve(volid, node, datastores)))
            if detached:
                unused[vm.uid] = tuple(detached)
        blind |= self._unseeable(found, {vm.uid.split("/", 1)[1] for vm in vms})
        return GuestVolumes(
            volumes=tuple(sorted(found, key=lambda v: v.key)),
            refs=refs,
            unused=unused,
            blind=frozenset(blind),
            listed=frozenset(answered),
            unlisted={uid: unlisted[uid] for uid in sorted(unlisted) if uid not in answered},
            expected=frozenset(expected),
            held={key: tuple(dict.fromkeys(names)) for key, names in held.items()},
        )

    def _sees_all_guests(self) -> bool:
        """VM.Audit on /vms: every guest is in /cluster/resources. one seen only through a
        pool leaves the rest hidden, and their disks would read as nobody's"""
        privs = self._soft("/access/permissions", path="/vms")
        held = privs.get("/vms") if isinstance(privs, dict) else None
        return isinstance(held, dict) and bool(held.get("VM.Audit"))

    def hidden_guests(self, vmids: set[str]) -> set[str]:
        """the vmids this token couldn't see a guest of, were there one. all of them
        without VM.Audit on /vms, or when that can't be read"""
        if not self._sees_all_guests():
            return set(vmids)
        return self._unseen(vmids)

    def _unseeable(self, found: list[Volume], guests: set[str]) -> set[str]:
        """vmids a volume names, with no guest in the list, that this token couldn't see if
        there were one. pve lists a volume to `VM.Config.Disk` alone, and a role on /vms
        replaces the auditor role from / rather than adding to it: that token sees every
        disk and no guest, and every disk would read as an orphan"""
        return self._unseen({v.vmid for v in found if v.vmid and v.vmid not in guests})

    def _unseen(self, vmids: set[str]) -> set[str]:
        out = set()
        for vmid in sorted(vmids):
            path = f"/vms/{vmid}"
            privs = self._soft("/access/permissions", path=path)
            held = privs.get(path) if isinstance(privs, dict) else None
            if not (isinstance(held, dict) and held.get("VM.Audit")):
                out.add(vmid)
        if out:
            log.warning(
                "%s: no VM.Audit on %s, so no guest there could be seen: nothing of theirs "
                "is called an orphan",
                self.endpoint,
                ", ".join(f"/vms/{v}" for v in sorted(out)[:5]),
            )
        return out

    def _busy(self, online: set[str]) -> set[str] | None:
        """vmids a running task names, none when a node's task list didn't come back"""
        out: set[str] = set()
        for node in sorted(online):
            found = self._soft(f"/nodes/{node}/tasks", source="active")
            if not isinstance(found, list):
                return None
            out |= {_text(r.get("id")) for r in _rows(found) if _text(r.get("id")).isdigit()}
        return out

    def _replicas(self) -> dict[str, tuple[str, ...]] | None:
        """vmid -> the nodes a storage replication job copies its local disks to"""
        found = self._soft("/cluster/replication")
        if not isinstance(found, list):
            return None
        out: dict[str, set[str]] = {}
        for row in _rows(found):
            guest, target = _text(row.get("guest")), _text(row.get("target"))
            if guest and target:
                out.setdefault(guest, set()).add(target)
        return {vmid: tuple(sorted(nodes)) for vmid, nodes in out.items()}

    def _sized(
        self,
        vm: Vm,
        taken: dict[str, dict] | None,
        found: dict[str, Volume],
        snapped: dict[str, int],
        datastores: dict[str, Datastore],
        replicated: bool,
    ) -> Vm:
        """what its snapshots hold where the storage says: each ram state's volume, and
        the zfs space its disks' snapshots keep. a guest whose snapshot configs weren't
        all read is left as it is"""
        if not vm.snapshots or taken is None or len(taken) != len(vm.snapshots):
            return vm
        kind = vm.uid.split("/", 1)[0]
        node = vm.host or ""
        snaps = []
        for snap in vm.snapshots:
            state = _text(taken[snap.name].get("vmstate")).split(",", 1)[0]
            if ":" not in state:
                snaps.append(snap)
                continue
            volume = found.get(_resolve(state, node, datastores))
            snaps.append(
                replace(
                    snap,
                    ram_state=True,
                    state_gib=volume.size_gib if volume is not None and volume.exact else None,
                    state_storage=state.partition(":")[0],
                )
            )
        # every disk a snapshot covers, once
        covered = {
            volid: storage
            for view in taken.values()
            for storage, volid, _ in _disks(kind, view)
        }
        held: int | None = None
        unsized: set[str] = set()
        for volid, storage in sorted(covered.items()):
            key = _resolve(volid, node, datastores)
            # a linked clone's refer counts its base, replication keeps zfs snapshots of
            # its own
            linked = "/" in volid.partition(":")[2]
            if key in snapped and not linked and not replicated:
                held = (held or 0) + snapped[key]
            else:
                unsized.add(storage)
        return replace(
            vm,
            snapshots=tuple(snaps),
            snapshot_disk_gib=None if held is None else Decimal(held) / BYTES_PER_GIB,
            snapshot_unsized=tuple(sorted(unsized)),
        )

    def _vm(
        self,
        row: dict,
        online: set[str],
        datastores: dict[str, Datastore],
        volumes: dict[str, tuple[int, int | None]],
        configs: dict[str, dict | None] | None = None,
        held: dict[str, int] | None = None,
        replicas: dict[str, tuple[str, ...]] | None = None,
    ) -> Vm:
        kind = _text(row.get("type")) or "qemu"
        vmid = _text(row.get("vmid"))
        node = _text(row.get("node"))
        uid = f"{kind}/{vmid}"
        config: dict = {}
        found = None
        if node in online:
            found = self._try(f"/nodes/{node}/{kind}/{vmid}/config")
            config = found if isinstance(found, dict) else {}
        if configs is not None:
            # none = not read, which is not the same as a guest with no disks
            configs[uid] = found if isinstance(found, dict) else None
        snapshots: tuple[Snapshot, ...] = ()
        if config.get("parent"):
            # `parent` in the config is the newest snapshot, none means there are none
            snapshots = _snapshots(uid, self._try(f"/nodes/{node}/{kind}/{vmid}/snapshot"))

        disk = committed = 0
        stores: set[str] = set()
        disks = _disks(kind, config)
        held = held or {}
        targets = (replicas or {}).get(vmid, ())
        copied: set[str] = set()
        for storage, volid, size in disks:
            shared_uid, local_uid = _ds_uid(storage, node, True), _ds_uid(storage, node, False)
            ds_uid = shared_uid if shared_uid in datastores else local_uid
            listed = volumes.get(_vol_key(volid, node, ds_uid == shared_uid))
            full = size or (listed[0] if listed else 0)
            used = listed[1] if listed and listed[1] is not None else full
            # the report knows what a thin or zfs disk holds, a content list doesn't say
            used = held.get(_volume_key(ds_uid, volid), used)
            disk += full
            committed += min(used, full) if full else used
            if ds_uid in datastores:
                stores.add(ds_uid)
            if ds_uid != local_uid:
                continue
            # a replication job's copy on another node is this guest's space too
            for target in targets:
                there = _ds_uid(storage, target, False)
                copy = held.get(_volume_key(there, volid))
                if copy is None:
                    continue
                disk += full
                committed += min(copy, full) if full else copy
                stores.add(there)
                copied.add(target)
        if not disks:
            # no config read, the cluster's own number is all there is
            disk = committed = _int(row.get("maxdisk"))

        vcpu, cpu_limit, unbounded = _guest_cpu(kind, config, row)
        ram = _int(row.get("maxmem"))
        # both ride on the cluster resource row, no extra call. the config carries the same
        # tags, the row is used so a guest on an offline node still has its owner. a row
        # with no tag field at all (pdm's) takes the config's
        pool = _text(row.get("pool")) or None
        tags = row.get("tags") if "tags" in row else config.get("tags")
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
            tags=owner_tags(tags, self._tag_keys, pool),
            pool=pool,
            created=_meta_ctime(config.get("meta")),
            cpu_limit=cpu_limit,
            cpu_unbounded=unbounded,
            replicas=tuple(sorted(copied)),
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
                ram_state=bool(_int(row.get("vmstate"))),
            )
        )
    out.sort(key=lambda s: (s.created or datetime.min.replace(tzinfo=UTC), s.name))
    return tuple(out)


def _storage_id(row: dict | None, config: dict[str, dict]) -> str | None:
    """where a shared storage lives, the same string from any cluster that mounts it.
    none when the config doesn't say (a shared dir, a hyperconverged ceph)"""
    if not row:
        return None
    kind = _text(row.get("type"))

    def get(key: str) -> str:
        return _text(row.get(key)).strip().lower()

    if kind in ("nfs", "cifs", "glusterfs"):
        where = get("export") or get("share") or get("volume")
        return f"{kind}://{get('server')}/{where.strip('/')}" if get("server") and where else None
    if kind in ("iscsi", "iscsidirect"):
        return f"iscsi://{get('portal')}/{get('target')}" if get("target") else None
    if kind == "zfs":  # zfs over iscsi
        return f"zfs://{get('portal')}/{get('pool')}" if get("portal") else None
    if kind in ("rbd", "cephfs"):
        # an external cluster's monitors; a hyperconverged one has none in the config
        mons = sorted(m for m in re.split(r"[\s,;]+", get("monhost")) if m)
        where = get("pool") or get("path") or get("fs-name")
        return f"{kind}://{','.join(mons)}/{where}" if mons else None
    if kind == "lvm":
        # on a lun: `san-lun:0.0.0.scsi-3600140...`, the wwid is the disk anywhere
        base = get("base")
        lun = base.split(":", 1)[-1] if base else ""
        disk = lun.rsplit("scsi-", 1)[-1] if "scsi-" in lun else ""
        if not disk and base:
            disk = _storage_id(config.get(base.split(":", 1)[0]), config) or ""
        return f"lvm://{disk}/{get('vgname')}" if get("vgname") else None
    return None


def _subscription(raw: object) -> Subscription | None:
    """what a node says of its subscription. the key is read for its socket count and
    level and dropped here: it is a credential for the enterprise repository"""
    if not isinstance(raw, dict):
        return None
    status = _text(raw.get("status")).lower() or "unknown"
    key = _SUB_KEY.match(_text(raw.get("key")))
    level = None
    if status == "active":
        # pve sets `level` only on an active key it checked
        level = SUB_LEVELS.get(_text(raw.get("level"))) or (
            SUB_LEVELS[key.group(2)] if key else None
        )
    try:
        due = date.fromisoformat(_text(raw.get("nextduedate"))[:10])
    except ValueError:
        due = None
    message = _text(raw.get("message")) or None
    return Subscription(
        status=status,
        level=level,
        sockets=int(key.group(1)) if key else None,
        next_due=due,
        message=message if status in ("invalid", "expired", "suspended") else None,
    )


def _meta_ctime(value: object) -> datetime | None:
    # qemu's `meta: creation-qemu=9.2.0,ctime=1734567890`, lxc keeps none
    for part in _text(value).split(","):
        key, _, val = part.partition("=")
        if key.strip() == "ctime" and val.strip().isdigit():
            return datetime.fromtimestamp(int(val), UTC)
    return None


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


def _backing(storage: dict) -> tuple[str, ...] | None:
    """what a report-listed storage's volumes live on, none for any other kind"""
    kind = _text(storage.get("type"))
    if kind in ("lvmthin", "lvm"):
        # thin volumes and plain ones of one vg are listed apart, so they don't clash
        return (kind, _text(storage.get("vgname")), _text(storage.get("thinpool")))
    if kind == "zfspool":
        return (kind, _text(storage.get("pool")))
    return None


def _backing_name(kind: str) -> str:
    return {"lvmthin": "thin pool", "lvm": "volume group", "zfspool": "zfs pool"}.get(
        kind, "backing"
    )


def _same_backing(
    datastores: dict[str, Datastore], config: dict[str, dict] | None
) -> dict[str, tuple[str, ...]]:
    """datastore uid -> the other storage ids on its node with the same backing"""
    by: dict[tuple, list[str]] = {}
    for uid, ds in datastores.items():
        sid = uid.rsplit("/", 1)[-1]
        found = _backing(config[sid]) if config and sid in config else None
        if found is None or not ds.mount_hosts:
            continue
        for node in ds.mount_hosts:
            by.setdefault((node, *found), []).append(uid)
    out: dict[str, set[str]] = {}
    for uids in by.values():
        if len(uids) < 2:
            continue
        for uid in uids:
            out.setdefault(uid, set()).update(
                u.rsplit("/", 1)[-1] for u in uids if u != uid
            )
    return {uid: tuple(sorted(sids)) for uid, sids in out.items()}


def _report_kept(report: str) -> str:
    """the parts of a node report clont reads, nothing else is kept: the report also
    prints `pvesubscription get`, the subscription key with it"""
    out: list[str] = []
    for command in REPORT_SECTIONS:
        lines = _report_section(report, command)
        if lines is not None:
            out += [f"# {command}", *lines]
    return "\n".join(out)


def _report_section(report: str, command: str) -> list[str] | None:
    """the output lines of one command in a node report (`# lvs` ... up to the next `# `)"""
    lines = report.splitlines()
    try:
        start = lines.index(f"# {command}")
    except ValueError:
        return None
    out = []
    for line in lines[start + 1 :]:
        if line.startswith("# "):
            break
        out.append(line)
    return out


def _report_volumes(report: str, storage: dict) -> list[tuple[str, int, bool]] | None:
    """(name, bytes it holds, whether that is measured) per guest volume of an lvm or zfs
    storage, off the node report. none when the report has no such section"""
    kind = _text(storage.get("type"))
    if kind in ("lvmthin", "lvm"):
        lines = _report_section(report, "lvs")
        if lines is None:
            return None
        vg, pool = _text(storage.get("vgname")), _text(storage.get("thinpool"))
        out = []
        for line in lines:
            # LV VG Attr LSize Pool Origin Data% ..., blank columns leave no token
            cols = line.split()
            if len(cols) < 4 or cols[1] != vg or not _GUEST_NAME.match(cols[0]):
                continue
            size = _report_bytes(cols[3])
            thin = cols[2].startswith("V")
            if kind == "lvm":
                # a thin volume or the pool itself belongs to an lvmthin storage
                if not thin and not cols[2].startswith("t"):
                    out.append((cols[0], size, True))
                continue
            if not thin or len(cols) < 5 or cols[4] != pool:
                continue
            # a linked clone names its base as origin. no data% when it isn't active
            rest = cols[5:]
            if rest and not _PCT.match(rest[0]):
                rest = rest[1:]
            measured = bool(rest) and bool(_PCT.match(rest[0]))
            if measured:
                size = int(size * Decimal(rest[0]) / 100)
            out.append((cols[0], size, measured))
        return out
    if kind == "zfspool":
        lines = _report_section(report, "zfs list")
        if lines is None:
            return None
        parent = _text(storage.get("pool"))
        out = []
        for line in lines:
            cols = line.split()  # NAME USED AVAIL REFER MOUNTPOINT
            if len(cols) < 2:
                continue
            head, _, name = cols[0].rpartition("/")
            if head == parent and _GUEST_NAME.match(name):
                out.append((name, _report_bytes(cols[1]), True))
        return out
    return None


def _report_snapshot_bytes(report: str, storage: dict) -> dict[str, int]:
    """name -> what its snapshots hold, per zfs guest volume where used minus refer is
    just that: a subvol, or a zvol on a sparse storage. a zvol with a reservation counts
    the reservation in used too, so it isn't here"""
    if _text(storage.get("type")) != "zfspool":
        return {}
    parent = _text(storage.get("pool"))
    sparse = bool(_int(storage.get("sparse")))
    out = {}
    for line in _report_section(report, "zfs list") or []:
        cols = line.split()  # NAME USED AVAIL REFER MOUNTPOINT
        if len(cols) < 4:
            continue
        head, _, name = cols[0].rpartition("/")
        if head != parent or not _GUEST_NAME.match(name):
            continue
        if sparse or name.startswith(("subvol-", "basevol-")):
            out[name] = max(_report_bytes(cols[1]) - _report_bytes(cols[3]), 0)
    return out


def _report_bytes(value: str) -> int:
    # lvs `<17.31g`, zfs `96.4G` / `0B`, both binary units
    return _bytes(value.lstrip("<").removesuffix("B").removesuffix("b"))


def _name_vmid(name: str) -> str:
    match = _GUEST_NAME.match(name)
    return match.group(2) if match else ""


def _ds_uid(storage: str, node: str, shared: bool) -> str:
    # a local storage is one per node, `local-lvm` on two nodes is two arrays
    return f"storage/{storage}" if shared else f"storage/{node}/{storage}"


def _vol_key(volid: str, node: str, shared: bool) -> str:
    return volid if shared else f"{node}/{volid}"


def _volume_key(ds_uid: str, volid: str) -> str:
    # the last path part is the volume: `9000/base-9000-disk-0.qcow2/101/vm-101-disk-0.qcow2`
    # (a linked clone on a dir storage) lists as `101/vm-101-disk-0.qcow2`, same last part
    return f"{ds_uid}:{volid.split(':', 1)[-1].rsplit('/', 1)[-1]}"


def _volume_refs(kind: str, config: dict) -> list[str]:
    """every volid a config points at: disks, cdroms (cloud-init is one), unused, vm state"""
    pattern = QEMU_DISK if kind == "qemu" else LXC_DISK
    out = []
    for key, value in config.items():
        if not isinstance(value, str) or not (key == "vmstate" or pattern.match(key)):
            continue
        volume = value.split(",", 1)[0]
        if ":" in volume and not volume.startswith("/"):
            out.append(volume)
    return out


def _resolve(volid: str, node: str, datastores: dict[str, Datastore]) -> str:
    """the one volume key a reference names on the guest's node"""
    storage = volid.partition(":")[0]
    shared = _ds_uid(storage, "", True)
    return _volume_key(shared if shared in datastores else _ds_uid(storage, node, False), volid)


def _ref_keys(volid: str, nodes: tuple[str, ...], datastores: dict[str, Datastore]) -> set[str]:
    """the volume keys one reference holds live. a linked clone names its base too
    (`base-9000-disk-0/vm-101-disk-0`), so every part counts. a local storage resolves
    on the guest's node and on every node a replication job copies to"""
    storage, _, name = volid.partition(":")
    shared = _ds_uid(storage, "", True)
    stores = [shared] if shared in datastores else [_ds_uid(storage, n, False) for n in nodes]
    return {f"{ds}:{part}" for ds in stores for part in name.split("/") if part}


def _version(value: object) -> str | None:
    # `pve-manager/9.0.3/025864202ebb6109` -> `9.0.3`
    parts = _text(value).split("/")
    return parts[1] if len(parts) > 1 and parts[1] else (_text(value) or None)


def _rows(value: object) -> list[dict]:
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _guest_cpu(kind: str, config: dict, row: dict) -> tuple[int, Decimal | None, bool]:
    """whole vcpu, an lxc's cpulimit, and whether it has no cpu limit at all. pve's own
    `cpus` for an lxc is `cores`, else `cpulimit`, else every core of its node"""
    if kind != "lxc" or not config:
        # no config read: the cluster's number is all there is
        return _int(row.get("maxcpu")), None, False
    if config.get("cores"):
        return _int(config.get("cores")), None, False
    try:
        limit = Decimal(str(config.get("cpulimit") or 0))
    except ArithmeticError:
        limit = Decimal(0)
    if limit.is_finite() and limit > 0:
        return max(1, math.ceil(limit)), limit, False
    return _int(row.get("maxcpu")), None, True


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
