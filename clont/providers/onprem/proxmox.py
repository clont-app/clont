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

import http.client
import json
import math
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterable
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
from clont.providers.onprem.wire import beyond_reading, fetch_json, tls_context, untrusted

log = get_logger("clont.providers.onprem.proxmox")

DEFAULT_PORT = 8006
TIMEOUT_SECONDS = 30
# the built-in read-only role, what preflight asks for
ROLE = "PVEAuditor"
# the one request that isn't a read: a password login's ticket
LOGIN = ("POST", "/access/ticket")
# a storage that can't hold a guest volume (iso, backup only) is not vm capacity. pve 9.2
# can narrow `images` and `rootdir` down to the other three
GUEST_CONTENT = frozenset({"images", "rootdir", "vm-vol", "vm-state", "ct-vol"})
QEMU_DISK = re.compile(r"^(ide|sata|scsi|virtio|efidisk|tpmstate|unused)\d+$")
LXC_DISK = re.compile(r"^(rootfs|mp\d+|unused\d+)$")
_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)\s*$", re.IGNORECASE)
_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
# how pve names a guest volume: `vm-101-disk-0`, `base-9000-disk-1`, `subvol-200-disk-0`
_GUEST_NAME = re.compile(r"^(vm|base|subvol|basevol)-(\d+)-\S+$")
# ...and what comes after the vmid when pve picked the name. its storages refuse any other
# start, so a csi driver has to name its volumes `vm-9999-pvc-…` too
_PVE_NAME = re.compile(r"^(vm|base|subvol|basevol)-\d+-(disk-\d|cloudinit|state-|fleece-\d)")
# lvm with `snapshot-as-volume-chain`: the volume a snapshot of `vm-100-disk-0.qcow2` keeps
_CHAIN_NAME = re.compile(r"^snap_(vm|base)-\d+-\S+\.qcow2$")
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
# reads in a row a node leaves unanswered before the pass stops asking it. each one may
# take the whole timeout, and one dead nfs mount hangs a node's storage list alone
SILENT_AFTER = 3
_RRD = "the rrd"
# what pve's proxy says of a node that doesn't answer it
_NO_ANSWER = frozenset({504, 595, 596, 599})
# a guest volume anywhere in a line: `/dev/pve/vm-101-disk-0`, `-drive file=/tank/subvol-…`
_NAME_IN_PATH = re.compile(r"(?:vm|base|subvol|basevol)-\d+-[^\s,:/\"']+")


class NoPermission(Exception):  # noqa: N818 - preflight matches vsphere's fault name
    """a 403, the login lacks a privilege"""


class ProxmoxError(Exception):
    """any other api failure"""


class NoAnswer(ProxmoxError):
    """the api is there, the node behind it doesn't answer"""


class ProxmoxInventory:
    """a read-only inventory session against one proxmox ve cluster or node"""

    own_ca = (
        "pve signs its own: copy /etc/pve/pve-root-ca.pem off a node and name the copy in "
        "ca_bundle, or in CLONT_PVE_CA_BUNDLE without a yaml"
    )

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
        seen: dict[str, Host | Vm | Datastore] | None = None,
        shares: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        if not endpoint:
            raise ConfigError("proxmox endpoint is empty")
        # node -> (monotonic time, text) of its report, kept by the provider across passes
        self._reports = {} if reports is None else reports
        self._report_max_age = report_max_age
        self._read: dict[str, str | None] = {}
        # node name, guest uid or a node's own storage -> what it was when it last answered,
        # kept the same way. five minutes after a node went down the cluster forgot them all
        self._seen = {} if seen is None else seen
        self._down: set[str] = set()
        # online nodes whose storage list didn't come back, and storages that are enabled
        # and not active on any node
        self._mute: set[str] = set()
        self._away: set[str] = set()
        # `node pve-2` -> reads in a row it left unanswered
        self._silent: dict[str, int] = {}
        # who was silent, answered a plain read and got a second chance this pass
        self._spared: set[str] = set()
        # storage id -> the other ids on the same pool, group or export
        self._twins: dict[str, tuple[str, ...]] = {}
        # storage id -> its row in the storage config
        self._defined: dict[str, dict] = {}
        self._shares = {} if shares is None else shares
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
        try:
            self._status = _rows(self.get("/cluster/status"))
        except NoPermission as exc:
            raise NoPermission(f"{exc}. {self._role_hint()}") from None
        self.instance_uuid = _cluster_id(self._status)
        log.debug("connected to %s (%s)", self.endpoint, self.instance_uuid)

    def _role_hint(self) -> str:
        user = self._user.partition("!")[0]
        hint = f"it needs the read-only role: pveum acl modify / -user {user} -role {ROLE}"
        if self.token:
            hint += f". a token made with --privsep 1 needs it too: -token '{self._user}'"
        return hint

    def write_grants(self) -> list[str] | None:
        """what this login may do that clont has no use for, none when pve doesn't say"""
        try:
            return beyond_reading(self.get("/access/permissions"))
        except (NoPermission, ProxmoxError, OSError) as exc:
            log.debug("%s: permissions not read: %s", self.endpoint, exc)
            return None

    def _login(self) -> dict[str, str]:
        if self.token:
            return {"Authorization": f"PVEAPIToken={self._user}={self._password}"}
        found = self._call(*LOGIN, form={"username": self._user, "password": self._password})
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
        self._down = {_text(r.get("node")) for r in nodes} - online
        self._mute, self._away, self._silent, self._spared = set(), set(), {}, set()
        hosts = [h for h in (self._host(r, online) for r in nodes) if h is not None]
        # what each storage is: the report's vg / pool, and where it lives for a peer
        defined = self._soft("/storage")
        config = (
            {_text(r.get("storage")): r for r in _rows(defined)}
            if isinstance(defined, list)
            else None
        )
        self._defined = config or {}
        self._twins = _twin_ids(self._defined)
        datastores, volumes, listing = self._storages(sorted(online), config or {})
        # a down node's own storages are still in the card, and its guests' disks on them
        datastores = _one_space(datastores | self._last_seen(datastores, config), config or {})
        # what each thin or zfs volume holds, off the node report. a waste pass reads it
        # fresh, a pass that only bills takes one a few hours old
        held, snapped = self._occupancy(datastores, config, fresh=browse)
        replicas = self._replicas()
        guests = [
            r for r in _rows(self.get("/cluster/resources", type="vm"))
            if r.get("vmid") is not None
        ]
        configs = {_guest_uid(r): self._config(r, online) for r in guests}
        payers = self._payers(guests, configs, datastores)
        clones = self._linked_clones(configs)
        vms = [
            replace(vm, linked_clones=clones.get(vm.uid.split("/", 1)[1], 0))
            for vm in (
                self._vm(r, online, datastores, volumes, configs, held, replicas or {}, payers)
                for r in guests
            )
        ]
        vms.sort(key=lambda vm: vm.uid)
        datastores = self._promised(datastores, vms, configs, held, replicas or {})
        datastores = self._ceph(datastores, config, sorted(online))
        self._seen.update({uid: ds for uid, ds in datastores.items() if not ds.stale})
        guest_volumes = None
        taken: dict[str, dict[str, dict]] = {}
        by_key: dict[str, Volume] = {}
        if browse:
            found, whole, why = self._listing(datastores, listing, config)
            guest_volumes = self._guest_volumes(
                vms, configs, datastores, (found, whole, why), online, replicas, taken
            )
            by_key = {v.key: v for v in found}
        nobodys = _unnamed(guest_volumes) if guest_volumes is not None else frozenset()
        kept = _snapshot_space(held, snapped, self._twins, nobodys)
        vms = [
            replace(
                self._sized(
                    vm, taken.get(vm.uid), by_key, snapped, datastores,
                    vm.uid.split("/", 1)[1] in (replicas or {}), configs.get(vm.uid),
                ),
                snapshot_seen_gib=kept.get(vm.uid.split("/", 1)[1], Decimal(0)),
            )
            for vm in vms
        ]
        hosts = self._serving(hosts, vms, replicas or {}, config)

        on_ds: dict[str, list[str]] = {}
        for vm in vms:
            for uid in vm.datastores:
                on_ds.setdefault(uid, []).append(vm.uid)
        stores = tuple(
            replace(ds, vms=tuple(on_ds.get(ds.uid, ())))
            for ds in sorted(datastores.values(), key=lambda ds: ds.uid)
        )
        unread = self._never_read(datastores)
        if unread:
            log.warning(
                "%s: no answer for the storage of %s, and none before: the pool is priced "
                "without it", self.endpoint, ", ".join(unread),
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
            unread=unread,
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
        # a node that is down too: every node keeps the whole cluster's rrd
        nodes: dict[str, Slots | None] = {}
        for name in sorted({h.name for p in site.pools for h in p.hosts}):
            found = self._try(f"/nodes/{name}/rrddata", **_MONTH)
            nodes[name] = Slots.of(found) if isinstance(found, list) else None
        guests: dict[str, Slots | None] = {}
        for vm in site.vms():
            kind, vmid = vm.uid.split("/", 1)
            found = self._try(f"/nodes/{vm.host}/{kind}/{vmid}/rrddata", **_MONTH)
            guests[vm.uid] = Slots.of(found) if isinstance(found, list) else None
        if self._silent.get(_RRD, 0) >= SILENT_AFTER:
            # the rest wasn't asked, and a guest with no rows reads as one that was off
            raise NoAnswer("the rrd stopped answering")
        return rebuild(site, nodes, guests, days, now=time.time())

    def _try(self, path: str, /, **params: object) -> Any:
        # one node or guest failing is not the pass, a missing privilege still is
        whom = _asked_of(path)
        if self._silent.get(whom, 0) >= SILENT_AFTER:
            return None
        try:
            found = self.get(path, **params)
        except (ProxmoxError, urllib.error.URLError, TimeoutError, OSError) as exc:
            log.warning("%s: %s unreadable: %s", self.endpoint, path, exc)
            silent = isinstance(exc, NoAnswer) or not isinstance(exc, ProxmoxError)
            # a dead export hangs its own list, that says nothing of the node
            if whom and silent and not path.endswith("/content"):
                self._silent[whom] = self._silent.get(whom, 0) + 1
                if self._silent[whom] == SILENT_AFTER and self._alive(whom, path):
                    # a few guests that hang, the node is there
                    self._spared.add(whom)
                    del self._silent[whom]
                elif self._silent[whom] == SILENT_AFTER:
                    log.warning(
                        "%s: %s left %d reads in a row unanswered, not asked again this pass",
                        self.endpoint, whom, SILENT_AFTER,
                    )
            return None
        self._silent.pop(whom, None)
        return found

    def _alive(self, whom: str, path: str) -> bool:
        if whom in self._spared:
            return False
        node = f"/nodes/{path.split('/')[2]}"
        try:
            if whom == _RRD:
                self.get(f"{node}/rrddata", timeframe="hour", cf="AVERAGE")
            else:
                self.get(f"{node}/status")
        except (NoPermission, ProxmoxError, OSError):
            return False
        return True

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
                    self._seen[name] = host = Host(
                        name=name,
                        cores=cores,
                        threads=_int(cpu.get("cpus")) or cores,
                        ram_gib=Decimal(ram) / BYTES_PER_GIB,
                        powered_on=True,
                        version=_version(status.get("pveversion")),
                        sockets=_int(cpu.get("sockets")) or None,
                        subscription=_subscription(self._try(f"/nodes/{name}/subscription")),
                    )
                    return host
        known = self._seen.get(name)
        if isinstance(known, Host):
            return replace(known, powered_on=name in online)
        # offline, or status unreadable: /nodes only knows logical cpus, an upper bound
        cpus, ram = _int(row.get("maxcpu")), _int(row.get("maxmem"))
        if cpus <= 0 or ram <= 0:
            cpus, ram = self._last_size(name)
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

    def _last_size(self, name: str) -> tuple[int, int]:
        """a down node's cpus and ram off its rrd, /nodes drops them after five minutes"""
        rows = _rows(self._try(f"/nodes/{name}/rrddata", **_MONTH))
        for row in sorted(rows, key=lambda r: _num(r.get("time")), reverse=True):
            cpus, ram = _int(row.get("maxcpu")), _int(row.get("memtotal"))
            if cpus > 0 and ram > 0:
                return cpus, ram
        return 0, 0

    def _last_seen(
        self, datastores: dict[str, Datastore], config: dict[str, dict] | None
    ) -> dict[str, Datastore]:
        """the storages nobody answered for this pass, as they were: every node of theirs
        is down or silent, or pve has them enabled and can't reach them. one an admin
        disabled or removed is gone"""
        lost = self._down | self._mute

        def kept(sid: str) -> bool:
            return config is None or (sid in config and not _int(config[sid].get("disable")))

        return {
            uid: replace(ds, stale=True, within=None, free_group=None)
            for uid, ds in self._seen.items()
            if isinstance(ds, Datastore) and uid not in datastores
            and kept(uid.rsplit("/", 1)[-1])
            and (uid in self._away or lost.issuperset(ds.mount_hosts))
        }

    def _never_read(self, datastores: dict[str, Datastore]) -> tuple[str, ...]:
        known = {node for ds in datastores.values() for node in ds.mount_hosts}
        return tuple(sorted((self._mute - known) | (self._away - datastores.keys())))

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
            rows = self._try(f"/nodes/{node}/storage")
            if not isinstance(rows, list):
                self._mute.add(node)
            for row in _rows(rows):
                sid = _text(row.get("storage"))
                content = set(_text(row.get("content")).split(","))
                total = _int(row.get("total"))
                if not sid or not content & GUEST_CONTENT:
                    continue
                shared = bool(_int(row.get("shared")))
                uid = _ds_uid(sid, node, shared)
                if row.get("active") is not None and not _int(row.get("active")):
                    if _int(row.get("enabled")):
                        self._away.add(uid)
                    continue
                if total <= 0:
                    continue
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
                    listed.append(
                        Volume(
                            key=_volume_key(uid, volid),
                            volid=volid,
                            datastore=uid,
                            vmid=_text(item.get("vmid")),
                            size_gib=Decimal(size) / BYTES_PER_GIB,
                            created=_moment(item.get("ctime")),
                            by_pve=_by_pve(volid),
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
            if ds.stale:
                why[uid] = "nobody answered for it this time"
                continue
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
                        by_pve=_by_pve(volid),
                    )
                whole.add(uid)
                continue
            if uid not in answered:
                why[uid] = "its volume list didn't come back"
                continue
            if everything is None:
                answer = self._soft("/access/permissions")
                everything = answer if isinstance(answer, dict) else {}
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
        for uid, others in _one_group(datastores, found.values(), config or {}).items():
            whole.discard(uid)
            why[uid] = (
                f"{', '.join(others)} lists the same volumes, so it is one storage that isn't "
                "ticked shared in pve"
            )
        return sorted(found.values(), key=lambda v: v.key), whole, why

    def _report(self, node: str, *, fresh: bool) -> str | None:
        """a node's report, once a pass. it is seconds of work on the node, so a pass
        that only bills takes one up to `report_max_age` old; a stale one beats none"""
        if node in self._read:
            return self._read[node]
        kept = self._reports.get(node)
        young = kept is not None and time.monotonic() - kept[0] < self._report_max_age
        text: str | None
        if kept is not None and not fresh and (young or node in self._down):
            text = kept[1]
        elif node in self._down:
            text = None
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
            snapped |= {_volume_key(uid, f"{sid}:{name}"): n for name, n in snaps.items()}
            for name, size, exact in _report_volumes(text, config[sid]) or []:
                if exact:
                    # zfs used counts the snapshots, they are priced on their own
                    held[_volume_key(uid, f"{sid}:{name}")] = max(size - snaps.get(name, 0), 0)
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
        any. what thin-overcommit is judged on, for two ids on one space together"""
        size: dict[str, dict[str, int]] = {}
        for vm in vms:
            config = configs.get(vm.uid)
            if not config:
                continue
            kind, vmid = vm.uid.split("/", 1)
            node = vm.host or ""
            for storage, volid, full in _disks(kind, config):
                key = _resolve(volid, node, datastores, self._twins)
                stores = [key]
                if key.startswith(_ds_uid(storage, node, False) + ":"):
                    stores += [
                        _volume_key(_ds_uid(storage, target, False), volid)
                        for target in replicas.get(vmid, ())
                    ]
                for one in stores:
                    # a replica counts once the job has written it
                    if one == key or one in held:
                        ds = datastores.get(one.split(":", 1)[0])
                        if ds is not None:
                            size.setdefault(ds.within or ds.uid, {})[one] = full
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
            row = pools.get(_rbd_pool(config.get(sid, {})))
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
        names: set[str] = set()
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
            attached: set[str] = set()
            for snapshot, view in views:
                names |= _names_by_path(kind, view)
                # zfs over iscsi may be served off a node's own pool, under the same name
                names |= {
                    _bare(volid) for volid in _volume_refs(kind, view)
                    if _text(self._defined.get(volid.partition(":")[0], {}).get("type")) == "zfs"
                }
                if not snapshot:
                    slots = {k: v for k, v in view.items() if not k.startswith("unused")}
                    attached.update(_volume_refs(kind, slots))
                for volid in _volume_refs(kind, view):
                    found_keys = _ref_keys(volid, nodes, datastores)
                    keys |= found_keys
                    if snapshot:
                        for key in found_keys:
                            held.setdefault(key, []).append(snapshot)
            refs[vm.uid] = frozenset(keys)
            expected.update(
                _resolve(volid, node, datastores, self._twins)
                for _, volid, _ in _disks(kind, config)
            )
            detached = []
            in_use = {(v.partition(":")[0], _bare(v)) for v in attached}
            for key, value in sorted(config.items()):
                if key.startswith("unused") and isinstance(value, str) and ":" in value:
                    volid = value.split(",", 1)[0]
                    sid = volid.partition(":")[0]
                    # `qm rescan` lists a disk in use as unused, under a second id of its
                    # pool. and a csi driver's disk a node vm let go of is the cluster's
                    if _by_pve(volid) and not any(
                        (one, _bare(volid)) in in_use for one in (sid, *self._twins.get(sid, ()))
                    ):
                        at = _resolve(volid, node, datastores, self._twins)
                        detached.append((key, volid, at))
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
            held={key: tuple(dict.fromkeys(snaps)) for key, snaps in held.items()},
            names=frozenset(names),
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
        config: dict | None = None,
    ) -> Vm:
        """what its snapshots hold where the storage says: each ram state's volume, each
        one's own volumes on an lvm chain, and the zfs space its disks' snapshots keep. a
        guest whose snapshot configs weren't all read only names the storages that don't"""
        if not vm.snapshots:
            return vm
        kind = vm.uid.split("/", 1)[0]
        node = vm.host or ""
        if taken is None or len(taken) != len(vm.snapshots):
            disks = _disks(kind, config or {})
            silent = {storage for storage, volid, _ in disks
                      if not _says(_resolve(volid, node, datastores, self._twins), snapped)}
            return replace(vm, snapshot_unsized=tuple(sorted(silent)))
        snaps = []
        # every disk a snapshot covers, once. an lvm chain's are counted per snapshot
        covered: dict[str, str] = {}
        for snap in vm.snapshots:
            own = 0
            for storage, volid, _ in _disks(kind, taken[snap.name]):
                key = _resolve(_chain_volid(volid, snap.name), node, datastores, self._twins)
                if key in snapped:
                    own += snapped[key]
                else:
                    covered[volid] = storage
            snap = replace(snap, disk_gib=Decimal(own) / BYTES_PER_GIB)
            state = _text(taken[snap.name].get("vmstate")).split(",", 1)[0]
            if ":" not in state:
                snaps.append(snap)
                continue
            volume = found.get(_resolve(state, node, datastores, self._twins))
            snaps.append(
                replace(
                    snap,
                    ram_state=True,
                    state_gib=volume.size_gib if volume is not None and volume.exact else None,
                    state_storage=state.partition(":")[0],
                )
            )
        held: int | None = None
        unsized: set[str] = set()
        for volid, storage in sorted(covered.items()):
            key = _resolve(volid, node, datastores, self._twins)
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

    def _payers(
        self, guests: list[dict], configs: dict[str, dict | None],
        datastores: dict[str, Datastore],
    ) -> dict[str, str]:
        """disk -> the guest it is billed to, for one that more than one names (a cluster of
        two vms, a kubernetes volume and the helper vm that owns it): a running one first,
        then the one pve named it for"""
        rows = {_guest_uid(r): r for r in guests}
        named: dict[str, list[str]] = {}
        for uid, config in sorted(configs.items()):
            node = _text(rows[uid].get("node"))
            for _, volid, _ in _disks(uid.split("/", 1)[0], config or {}):
                key = _resolve(volid, node, datastores, self._twins)
                named.setdefault(_place(key, self._twins), []).append(uid)

        def rank(uid: str, place: str) -> tuple[bool, bool, str]:
            off = _text(rows[uid].get("status")) != RUNNING
            return off, uid.split("/", 1)[1] != _name_vmid(place.rsplit(":", 1)[-1]), uid

        # one that isn't read this time stays as last seen, with the disk it paid for
        out = {
            place: uid for place, uid in self._shares.get("payers", {}).items()
            if uid in configs and configs[uid] is None
        }
        for place, uids in named.items():
            if place not in out and len(set(uids)) > 1:
                out[place] = min(uids, key=lambda uid: rank(uid, place))
        self._shares["payers"] = out
        return out

    def _linked_clones(self, configs: dict[str, dict | None]) -> dict[str, int]:
        """vmid of a template -> how many guests are linked clones on its disks"""
        known = self._shares.get("bases", {})
        bases: dict[str, set[str]] = {}
        for uid, config in configs.items():
            if config is None:
                bases[uid] = known.get(uid, set())
                continue
            # `local-lvm:base-9000-disk-0/vm-101-disk-0`
            parts = {
                _name_vmid(part) for _, volid, _ in _disks(uid.split("/", 1)[0], config)
                for part in volid.partition(":")[2].split("/")[:-1]
            }
            bases[uid] = parts - {"", uid.split("/", 1)[1]}
        self._shares["bases"] = bases
        out: dict[str, int] = {}
        for vmid in (vmid for found in bases.values() for vmid in found):
            out[vmid] = out.get(vmid, 0) + 1
        return out

    def _config(self, row: dict, online: set[str]) -> dict | None:
        """a guest's config. none = not read, which is not a guest with no disks"""
        node = _text(row.get("node"))
        if node not in online:
            return None
        found = self._try(f"/nodes/{node}/{_guest_uid(row)}/config")
        return found if isinstance(found, dict) else None

    def _serving(
        self,
        hosts: list[Host],
        vms: list[Vm],
        replicas: dict[str, tuple[str, ...]],
        config: dict[str, dict] | None,
    ) -> list[Host]:
        """what the nodes with no guest running are there for: they keep the copies of a
        replication job, or ceph's disks. asked of ceph only when there is such a node"""
        busy = {vm.host for vm in vms if vm.running}
        idle = {h.name for h in hosts if h.powered_on} - busy
        if not idle:
            return hosts
        ours = any(
            _text(row.get("type")) in ("rbd", "cephfs") and not _text(row.get("monhost"))
            for row in (config or {}).values()
        )
        found = self._try("/cluster/ceph/metadata") if ours else None
        osds = [_text(r.get("hostname")) for r in _rows(
            found.get("osd") if isinstance(found, dict) else None
        )]
        guests = {vm.uid.split("/", 1)[1] for vm in vms}
        out = []
        for host in hosts:
            what = []
            if host.name in idle:
                copies = sum(host.name in to for vmid, to in replicas.items() if vmid in guests)
                if disks := osds.count(host.name):
                    what.append(f"{disks} ceph osd(s)")
                if copies:
                    what.append(f"the replicas of {copies} guest(s)")
            out.append(replace(host, serves=", ".join(what)))
        return out

    def _vm(
        self,
        row: dict,
        online: set[str],
        datastores: dict[str, Datastore],
        volumes: dict[str, tuple[int, int | None]],
        configs: dict[str, dict | None],
        held: dict[str, int],
        replicas: dict[str, tuple[str, ...]],
        payers: dict[str, str],
    ) -> Vm:
        uid = _guest_uid(row)
        kind, vmid = uid.split("/", 1)
        node = _text(row.get("node"))
        found = configs.get(uid)
        config = found or {}
        name = _text(row.get("name"))
        known = self._seen.get(uid)
        if (
            found is None and isinstance(known, Vm)
            # another name is another guest on the same vmid
            and name in ("", known.name)
        ):
            return replace(
                known,
                host=node or None,
                powered_on=_text(row.get("status")) == RUNNING,
                node_down=node not in online,
                incomplete=True,
            )
        snapshots: tuple[Snapshot, ...] = ()
        if config.get("parent"):
            # `parent` in the config is the newest snapshot, none means there are none
            snapshots = _snapshots(uid, self._try(f"/nodes/{node}/{kind}/{vmid}/snapshot"))

        disk = committed = guessed = 0
        stores: set[str] = set()
        disks = _disks(kind, config)
        targets = replicas.get(vmid, ())
        copied: set[str] = set()
        counted: set[str] = set()
        for _, volid, size in disks:
            key = _resolve(volid, node, datastores, self._twins)
            ds_uid = key.rpartition(":")[0]
            ds = datastores.get(ds_uid)
            if ds is None:
                # a lun handed through, a storage pve can't size: not in the card's gib either
                continue
            stores.add(ds_uid)
            place = _place(key, self._twins)
            if place in counted or payers.get(place, uid) != uid:
                # two guests name one disk, one of them pays for it
                continue
            counted.add(place)
            local, sid = ds_uid.count("/") == 2, ds_uid.rsplit("/", 1)[-1]
            listed = volumes.get(_vol_key(f"{sid}:{volid.partition(':')[2]}", node, not local))
            full = size or (listed[0] if listed else 0)
            # the report knows what a thin or zfs disk holds, a content list doesn't say
            used = held.get(key, listed[1] if listed else None)
            if used is None:
                used = full
                if ds.kind != "lvm":
                    # nobody knows its fill, but it can't be more than its storage has in use
                    used = min(full, int((ds.capacity_gib - ds.free_gib) * BYTES_PER_GIB))
                    guessed += used
            disk += full
            committed += min(used, full) if full else used
            if not local:
                continue
            # a replication job's copy on another node is this guest's space too
            for target in targets:
                there = _ds_uid(sid, target, False)
                copy = held.get(_volume_key(there, volid))
                if copy is None:
                    continue
                disk += full
                committed += min(copy, full) if full else copy
                stores.add(there)
                copied.add(target)
        if found is None:
            # no config read, the cluster's own number is all there is
            disk = committed = guessed = _int(row.get("maxdisk"))

        vcpu, cpu_limit, unbounded = _guest_cpu(kind, config, row)
        ram = _int(row.get("maxmem"))
        # both ride on the cluster resource row, no extra call. the config carries the same
        # tags, the row is used so a guest on an offline node still has its owner. a row
        # with no tag field at all (pdm's) takes the config's
        pool = _text(row.get("pool")) or None
        tags = row.get("tags") if "tags" in row else config.get("tags")
        vm = Vm(
            uid=uid,
            name=name or uid,
            host=node or None,
            powered_on=_text(row.get("status")) == RUNNING,
            node_down=node not in online,
            template=bool(_int(row.get("template")) or _int(config.get("template"))),
            vcpu=vcpu,
            ram_gib=Decimal(ram) / BYTES_PER_GIB,
            disk_gib=Decimal(disk) / BYTES_PER_GIB,
            committed_gib=Decimal(committed) / BYTES_PER_GIB,
            guessed_gib=Decimal(guessed) / BYTES_PER_GIB,
            incomplete=found is None or vcpu <= 0 or ram <= 0,
            bios_uuid=_smbios_uuid(config.get("smbios1")),
            snapshots=snapshots,
            datastores=tuple(sorted(stores)),
            tags=owner_tags(tags, self._tag_keys, pool),
            pool=pool,
            created=_meta_ctime(config.get("meta")),
            cpu_limit=cpu_limit,
            cpu_unbounded=unbounded,
            replicas=tuple(sorted(copied)),
            volume_owner=_owns_a_volume(kind, vmid, name, disks),
        )
        if not vm.incomplete:
            self._seen[uid] = vm
        return vm

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, object] | None = None,
        form: dict[str, str] | None = None,
    ) -> Any:
        if method != "GET" and (method, path) != LOGIN:
            raise ProxmoxError(f"{method} {path}: clont only reads, not sent")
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
            kind = NoAnswer if exc.code in _NO_ANSWER else ProxmoxError
            raise kind(f"{method} {path}: http {exc.code} {exc.reason}") from None
        except urllib.error.URLError as exc:
            refused = untrusted(exc, self.endpoint, self._ca_bundle, self.own_ca)
            if refused is None:
                raise
            raise refused from None
        except (ValueError, http.client.HTTPException) as exc:
            # a proxy's html page, or a body cut short. its repr may quote all of it
            raise ProxmoxError(f"{method} {path}: no json came back, {exc}") from None
        return payload.get("data") if isinstance(payload, dict) else None

    def _fetch(self, request: urllib.request.Request) -> Any:
        """the one place that touches the network, tests swap it"""
        return fetch_json(request, timeout=TIMEOUT_SECONDS, context=self._ssl)

    def _require(self) -> None:
        if not self._connected:
            raise ConfigError("proxmox session is not connected")

    def _ssl_context(self) -> ssl.SSLContext:
        if not self._verify_ssl:
            log.warning("proxmox tls verification is off for %s", self.endpoint)
        return tls_context(verify=self._verify_ssl, ca_bundle=self._ca_bundle)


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
        volume = _volume_of(value)
        options = dict(part.split("=", 1) for part in value.split(",") if "=" in part)
        if options.get("media") == "cdrom":
            continue
        # `none`, or a passthrough `/dev/...`, is no storage's space
        if ":" not in volume or volume.startswith("/"):
            continue
        out.append((volume.split(":", 1)[0], volume, _bytes(options.get("size"))))
    return out


def _volume_of(value: str) -> str:
    # `local-lvm:vm-100-disk-0,size=8G`. by hand it may say `file=` or `volume=`, anywhere
    parts = value.split(",")
    named = (p.split("=", 1)[1] for p in parts if p.startswith(("file=", "volume=")))
    return next(named, parts[0])


def _guest_uid(row: dict) -> str:
    return f"{_text(row.get('type')) or 'qemu'}/{_text(row.get('vmid'))}"


def _unnamed(index: GuestVolumes) -> frozenset[str]:
    """the volumes nobody points at, where that can be told"""
    live = set().union(*index.refs.values())
    return frozenset(
        v.key for v in index.volumes
        if v.key not in live and v.vmid not in index.blind and _bare(v.volid) not in index.names
    )


def _place(key: str, twins: dict[str, tuple[str, ...]]) -> str:
    """a volume key that is the same under every id that lists the volume. sharing the
    space isn't enough: a dataset in the pool, or a namespace, has volumes of its own"""
    uid, _, name = key.rpartition(":")
    where, _, sid = uid.rpartition("/")
    return f"{where}/{min((sid, *twins.get(sid, ())))}:{name}"


def _snapshot_space(
    held: dict[str, int], snapped: dict[str, int], twins: dict[str, tuple[str, ...]],
    nobodys: frozenset[str],
) -> dict[str, Decimal]:
    """vmid -> gib the node reports show snapshots of its disks to hold: zfs space, lvm
    chain volumes, saved ram. two ids on one space show the same volume, it counts once.
    a leftover's are in its own size"""
    seen: dict[tuple[str, bool], int] = {}
    for sizes, own in ((held, True), (snapped, False)):
        for key, size in sizes.items():
            if key in nobodys or (own and "-state-" not in key.rpartition(":")[2]):
                continue
            seen[(_place(key, twins), own)] = size
    out: dict[str, Decimal] = {}
    for (place, _), size in seen.items():
        vmid = _name_vmid(place.rpartition(":")[2].removeprefix("snap_"))
        out[vmid] = out.get(vmid, Decimal(0)) + Decimal(size) / BYTES_PER_GIB
    return out


def _says(key: str, snapped: dict[str, int]) -> bool:
    # a zfs disk by its own name, a disk on an lvm chain by its snapshots' names
    uid, _, name = key.rpartition(":")
    chain = f"{uid}:snap_{name.removesuffix('.qcow2')}_"
    return key in snapped or any(one.startswith(chain) for one in snapped)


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
        out.append(
            Snapshot(
                uid=f"{vm_uid}@{name}",
                name=name,
                path=path(name),
                created=_moment(row.get("snaptime")),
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


def _keeps_in(storage: dict, config: dict[str, dict]) -> tuple[str, ...] | None:
    """where a storage's guest volumes are, the same for every id on it"""
    kind = _text(storage.get("type"))
    if (found := _backing(storage)) is not None:
        return found
    if kind == "rbd":
        mons = sorted(m for m in re.split(r"[\s,;]+", _text(storage.get("monhost"))) if m)
        return (kind, ",".join(mons), _text(storage.get("pool")) or "rbd",
                _text(storage.get("namespace")))
    if kind in ("dir", "btrfs"):
        return ("dir", _text(storage.get("path")).rstrip("/"))
    where = _storage_id(storage, config)
    return (where, _text(storage.get("subdir")).strip("/")) if where else None


def _rbd_pool(storage: dict) -> str:
    # an erasure coded storage keeps its images' data in another pool, pve sizes it off that
    return _text(storage.get("data-pool")) or _text(storage.get("pool")) or "rbd"


def _one_space(
    datastores: dict[str, Datastore], config: dict[str, dict]
) -> dict[str, Datastore]:
    """which storages are part of another one's space, and which share a zpool's free one.
    each id on a ceph pool, a thin pool or an export reports all of it as its own, and a zfs
    dataset's used is in its parent's too. a volume group counts a thin pool on it as used,
    so its size comes off the plain lvm storage on that group"""
    out = dict(datastores)
    spaces: dict[tuple[str, ...], list[tuple[str, str]]] = {}
    for uid, ds in sorted(datastores.items()):
        row = config.get(uid.rsplit("/", 1)[-1]) or {}
        kind, path = _text(row.get("type")), ""
        found = _backing(row)
        if kind == "zfspool":
            path = f"{_text(row.get('pool'))}/"
            found = (kind, path.partition("/")[0])
            if uid.count("/") == 2:
                out[uid] = replace(ds, free_group="/".join(("zpool", *ds.mount_hosts, found[1])))
        if found is not None:
            # a pool of the same name on another node is another pool
            keys = [(node, *found) for node in ds.mount_hosts]
            if kind == "lvm" and uid.count("/") == 1:
                # ticked shared: one group, whatever nodes each id is limited to. with no
                # lun named, two arrays may each have a group of that name
                size = "" if row.get("base") else str(ds.capacity_gib)
                keys.append((_storage_id(row, config) or "", size, *found))
        elif kind == "rbd":
            keys = [(kind, _text(row.get("monhost")), _rbd_pool(row))]
        else:
            where = _storage_id(row, config)
            keys = [(where,)] if where else []
        for key in keys:
            spaces.setdefault(key, []).append((path, uid))
    for ids in spaces.values():
        ids.sort(key=lambda one: (len(one[0]), one[1]))
        for path, uid in ids:
            first = next(one for one in ids if path.startswith(one[0]))[1]
            if first != uid and out[uid].within is None:
                out[uid] = replace(out[uid], within=out[first].within or first)

    def group(uid: str) -> str:
        return _text((config.get(uid.rsplit("/", 1)[-1]) or {}).get("vgname"))

    for uid, ds in datastores.items():
        thin = sum(
            (t.capacity_gib for t in out.values()
             if ds.kind == "lvm" and t.kind == "lvmthin" and t.within is None
             # no group named is a config that wasn't read, not the same group
             and group(uid) and group(uid) == group(t.uid)
             and set(t.mount_hosts) <= set(ds.mount_hosts)),
            Decimal(0),
        )
        # one as last seen had it taken off back then
        if 0 < thin < ds.capacity_gib and not ds.stale:
            out[uid] = replace(
                out[uid],
                capacity_gib=ds.capacity_gib - thin,
                provisioned_gib=max(ds.provisioned_gib - thin, Decimal(0)),
            )
    return out


def _backing_name(kind: str) -> str:
    return {
        "lvmthin": "thin pool", "lvm": "volume group", "zfspool": "zfs pool",
        "rbd": "ceph pool", "nfs": "export", "cifs": "share", "dir": "folder",
    }.get(kind, "backing")


def _twin_ids(config: dict[str, dict]) -> dict[str, tuple[str, ...]]:
    """storage id -> the other ids that keep their volumes in the same place. a disabled
    one counts too, a running guest may still name it"""
    spots: dict[tuple[str, ...], list[str]] = {}
    for sid, row in sorted(config.items()):
        if (found := _keeps_in(row, config)) is not None:
            spots.setdefault(found, []).append(sid)
    return {
        sid: tuple(one for one in sids if one != sid)
        for sids in spots.values() if len(sids) > 1 for sid in sids
    }


def _same_backing(
    datastores: dict[str, Datastore], config: dict[str, dict] | None
) -> dict[str, tuple[str, ...]]:
    """datastore uid -> its twin ids that may be on the same node. a local group or pool
    of that name on other nodes is another one"""
    config = config or {}
    twins = _twin_ids(config)
    out = {}
    for uid, ds in datastores.items():
        others = []
        for other in twins.get(uid.rsplit("/", 1)[-1], ()):
            nodes = {n for n in re.split(r"[\s,;]+", _text(config[other].get("nodes"))) if n}
            shared = uid.count("/") == 1 or _int(config[other].get("shared"))
            if shared or not nodes or nodes & set(ds.mount_hosts):
                others.append(other)
        if others:
            out[uid] = tuple(others)
    return out


def _one_group(
    datastores: dict[str, Datastore], found: Iterable[Volume], config: dict[str, dict]
) -> dict[str, tuple[str, ...]]:
    """datastore uid -> the names of the ones on other nodes with its size and its volumes:
    a volume group on a lun every node sees, or an export mounted as a folder, that nobody
    ticked shared. each node may have its own id for it"""
    lists: dict[str, set[str]] = {}
    for volume in found:
        lists.setdefault(volume.datastore, set()).add(_bare(volume.volid))

    def where(uid: str) -> tuple:
        row = config.get(uid.rsplit("/", 1)[-1]) or {}
        return datastores[uid].capacity_gib, datastores[uid].kind, _keeps_in(row, config)

    def one(uid: str, other: str) -> bool:
        if uid.split("/")[1] == other.split("/")[1] or where(uid) != where(other):
            return False
        # the nodes' lists are read one after the other, a disk made in between is in one
        # only. a thin pool is hardly ever on a shared lun, there half isn't enough
        both, either = lists[uid] & lists[other], lists[uid] | lists[other]
        return 2 * len(both) >= len(either) + (datastores[uid].kind == "lvmthin")

    local = [
        uid for uid in sorted(lists) if uid.count("/") == 2 and uid in datastores
        and datastores[uid].kind in ("lvm", "lvmthin", "dir")
    ]
    out = {
        uid: tuple(datastores[other].name for other in local if one(uid, other))
        for uid in local
    }
    return {uid: others for uid, others in out.items() if others}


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
    the reservation in used too, so it isn't here. on lvm a snapshot is a volume of its
    own in a chain, `snap_vm-100-disk-0_nightly.qcow2`, so that name -> its size"""
    kind = _text(storage.get("type"))
    out = {}
    if kind == "lvm":
        for line in _report_section(report, "lvs") or []:
            cols = line.split()  # LV VG Attr LSize
            if (
                len(cols) >= 4 and cols[1] == _text(storage.get("vgname"))
                and _CHAIN_NAME.match(cols[0]) and not cols[2].startswith("V")
            ):
                out[cols[0]] = _report_bytes(cols[3])
        return out
    if kind != "zfspool":
        return {}
    parent = _text(storage.get("pool"))
    sparse = bool(_int(storage.get("sparse")))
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


def _bare(volid: str) -> str:
    # `nfs:9999/vm-9999-pvc-1.raw` -> `vm-9999-pvc-1.raw`
    return volid.split(":", 1)[-1].rsplit("/", 1)[-1]


def _chain_volid(volid: str, snapshot: str) -> str:
    # `san:vm-100-disk-0.qcow2` at `nightly` -> `san:snap_vm-100-disk-0_nightly.qcow2`
    stem = _bare(volid).removesuffix(".qcow2")
    return f"{volid.partition(':')[0]}:snap_{stem}_{snapshot}.qcow2"


def _by_pve(volid: str) -> bool:
    return bool(_PVE_NAME.match(_bare(volid)))


def _owns_a_volume(kind: str, vmid: str, name: str, disks: list[tuple[str, str, int]]) -> bool:
    """the proxmox csi driver's replicated volumes: pve only replicates a guest's disk, so
    the driver makes a vm named for the pv, its one disk is `vm-<vmid>-<that name>`"""
    own = f"vm-{vmid}-{name}"
    return (
        kind == "qemu" and bool(disks) and not _PVE_NAME.match(own)
        and all(_bare(volid) == own for _, volid, _ in disks)
    )


def _ds_uid(storage: str, node: str, shared: bool) -> str:
    # a local storage is one per node, `local-lvm` on two nodes is two arrays
    return f"storage/{storage}" if shared else f"storage/{node}/{storage}"


def _vol_key(volid: str, node: str, shared: bool) -> str:
    return volid if shared else f"{node}/{volid}"


def _volume_key(ds_uid: str, volid: str) -> str:
    # the last path part is the volume: `9000/base-9000-disk-0.qcow2/101/vm-101-disk-0.qcow2`
    # (a linked clone on a dir storage) lists as `101/vm-101-disk-0.qcow2`, same last part
    return f"{ds_uid}:{_bare(volid)}"


def _volume_refs(kind: str, config: dict) -> list[str]:
    """every volid a config points at: disks, cdroms (cloud-init is one), unused, vm state"""
    pattern = QEMU_DISK if kind == "qemu" else LXC_DISK
    out = []
    for key, value in config.items():
        if not isinstance(value, str) or not (key == "vmstate" or pattern.match(key)):
            continue
        volume = _volume_of(value)
        if ":" in volume and not volume.startswith("/"):
            out.append(volume)
    return out


def _names_by_path(kind: str, config: dict) -> set[str]:
    """guest volumes a config uses by path and not by storage: a mount of
    `/tank/subvol-170-disk-0`, `/dev/pve/vm-101-disk-0`, qemu's `args`, lxc's raw lines"""
    pattern = QEMU_DISK if kind == "qemu" else LXC_DISK
    out: set[str] = set()
    for key, value in config.items():
        text = value if isinstance(value, str) else json.dumps(value)
        by_storage = (
            (key == "vmstate" or pattern.match(key)) and not _volume_of(text).startswith("/")
        )
        if by_storage or key == "description" or "/" not in text:
            continue
        # device mapper doubles every dash, `/dev/mapper/pve-vm--101--disk--0`
        out |= {*_NAME_IN_PATH.findall(text), *_NAME_IN_PATH.findall(text.replace("--", "-"))}
    return out


def _asked_of(path: str) -> str:
    # `/nodes/pve-2/qemu/101/config` -> `node pve-2`, whose silence it is when nothing comes
    # back. the node clont talks to answers every rrd itself, those count together
    parts = path.split("/")
    if parts[-1] == "rrddata":
        return _RRD
    return f"node {parts[2]}" if parts[1] == "nodes" and len(parts) > 3 else ""


def _resolve(
    volid: str, node: str, datastores: dict[str, Datastore], twins: dict[str, tuple[str, ...]]
) -> str:
    """the one volume key a reference names on the guest's node. nothing is read of a
    disabled id, a disk on it is found under another id of its space"""
    storage = volid.partition(":")[0]
    for uid in (_ds_uid(storage, "", True), _ds_uid(storage, node, False)):
        if uid in datastores:
            return _volume_key(uid, volid)
    for sid in twins.get(storage, ()):
        for uid in (_ds_uid(sid, "", True), _ds_uid(sid, node, False)):
            if uid in datastores and node in datastores[uid].mount_hosts:
                return _volume_key(uid, volid)
    return _volume_key(_ds_uid(storage, node, False), volid)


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


def _moment(value: object) -> datetime | None:
    when = _num(value)
    try:
        return datetime.fromtimestamp(when, UTC) if when > 0 else None
    except (OverflowError, ValueError, OSError):
        return None


def _num(value: object) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0
