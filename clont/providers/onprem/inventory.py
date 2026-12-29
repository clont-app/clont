"""What the hypervisor was asked for, turned into pools, capacity and provisioned usage.

This module holds no vsphere types at all: the wire (`vsphere.py`) does one
`RetrieveProperties` per object type and hands the raw `{moref: {leaf path: value}}`
dicts over, this turns them into the two numbers the rate card needs — a pool's
**capacity** and each vm's **provisioned** consumption. Keeping it pure is what makes the
arithmetic testable without a vcenter. `proxmox.py` reads its cluster into the same
`Pool`, `Vm` and `Datastore`, so everything past this module is one path for both.

The decisions here are the arguable half of the on-prem story, so they are all in one
place:

* **a pool is a cluster**, and a host outside every cluster is its own pool — same rule
  as `finops/onprem/rates.py`, because that is what the operator prices
* **capacity is installed iron, not powered-on iron.** a host that is switched off still
  sits in the capex and still carries its licenses, so it counts; it comes back in
  `hosts_powered_off` instead, which is a finding ("zombie host"), not a discount
* **cores, never threads.** `numCpuThreads` is read only to report the ratio
* **provisioned means powered-on**, so a powered-off vm or a template is charged for its
  disk alone. its ram is not reserved — another vm is using it
* **a vm is charged for the disk it occupies** (`committed_gib`), never for what it was
  promised. `disk_gib` carries `committed + uncommitted` — what it may grow into — and
  that number is a *risk* (`thin-overcommit`), not spend: a 2x thin cluster would
  otherwise bill ~20% over the card the operator actually pays
* **a datastore mounted by two clusters is counted once.** each counts what its own vms
  hold on it and a part of the rest by its cores, either could fill that. in full in both,
  a GiB on it would cost half of what it does and the free space would show up twice.
  `shared_datastores` names them so the report can say so

Measured *usage* is not computed here, only carried: `metrics.py` turns perf counters
into a row per vm and this module merges it into the allocator's payload. vcenter's
`quickStats` would have been the cheap way and are the wrong one — a one-second snapshot
in MHz, needing a host's hz-per-core, dressed up as a p95. A vm with no row keeps no
`used` key at all, and `allocate()` then charges it what it reserved: an absent
measurement must never read as zero usage.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from clont.core.errors import ConfigError

if TYPE_CHECKING:  # metrics.py reads Vm, so the import only goes one way at runtime
    from clont.providers.onprem.metrics import Usage

BYTES_PER_GIB = Decimal(1024**3)
# vcenter sums the per-vm numbers itself, so they match to the byte; this is rounding room
HIDDEN_SLACK_GIB = Decimal(1)
MIB_PER_GIB = Decimal(1024)

# {moref id -> {leaf property path -> value}}, exactly what the property collector gives
Props = dict[str, dict[str, object]]

POWERED_ON = "poweredOn"


@dataclass(frozen=True, slots=True)
class Subscription:
    """a proxmox node's support subscription, as the node reports it. the key never
    leaves the reader, only what it says: its level and how many sockets it covers"""

    status: str                 # active, notfound, new, invalid, expired, suspended
    level: str | None = None    # community, basic, standard, premium, only while active
    sockets: int | None = None  # the key's, `pve2s-…` covers two
    next_due: date | None = None
    message: str | None = None  # pve's reason, e.g. a key for fewer sockets than the host has

    @property
    def active(self) -> bool:
        return self.status == "active" and self.level is not None


@dataclass(frozen=True, slots=True)
class Host:
    """One esxi host. `cores` is the divisor, everything else is for the report."""

    name: str
    cores: int
    threads: int
    ram_gib: Decimal
    powered_on: bool
    version: str | None = None
    sockets: int | None = None
    # none when nobody read it: vsphere, a proxmox node down since before clont started
    subscription: Subscription | None = None
    # proxmox: what it is there for with no guest on it, `2 ceph osds`
    serves: str = ""


@dataclass(frozen=True, slots=True)
class Datastore:
    # moref, same reason as a vm's: two datacenters each have a "LocalDS_0"
    uid: str
    name: str
    capacity_gib: Decimal
    free_gib: Decimal
    # capacity - free + uncommitted: what every thin disk on it could grow to
    provisioned_gib: Decimal
    kind: str | None = None
    # `ds:///vmfs/volumes/<uuid>/` — the id a vsphere csi volume names its datastore by;
    # the shown name is not one, two datacenters each have a "LocalDS_0"
    url: str | None = None
    # morefs of every host that mounts it, including hosts outside this pass
    mount_hosts: tuple[str, ...] = ()
    # the ones of those this pass never saw: a second vcenter, a standalone host
    unseen_hosts: tuple[str, ...] = ()
    # `info.timestamp`, when hostd last refreshed free space
    free_at: datetime | None = None
    # morefs of every vm with a file on it, per `Datastore.vm`
    vms: tuple[str, ...] = ()
    # the ones of those the vm read never returned: a folder this login can't see
    hidden_vms: tuple[str, ...] = ()
    # thin space the datastore promises past what the visible vms claim on it. vcenter
    # drops a vm this login can't see from every list, this sum is the one it doesn't filter
    hidden_gib: Decimal = Decimal(0)
    # ceph: raw bytes written per byte stored (3 for three copies, 1.5 for 4+2 erasure)
    # and the raw size under its crush root. capacity is already after replication
    copies: Decimal | None = None
    raw_gib: Decimal | None = None
    # storages whose free space is the same space (ceph pools on one crush root, zfs
    # datasets of one zpool): the pool counts it once
    free_group: str | None = None
    # proxmox: uid of the storage this one's space is part of, a second id on the same ceph
    # pool or a zfs dataset under another's. only that one is counted
    within: str | None = None
    # proxmox: nobody answered for it this pass (its node down?), so it is as last seen
    stale: bool = False

    @property
    def overcommit(self) -> Decimal:
        return self.provisioned_gib / self.capacity_gib


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One snapshot of a vm, flattened out of the tree.

    `size_gib` is the delta it started plus its own vmsn / vmem, read off `layoutEx`. a
    vm whose layout never came back has snapshots of size 0, not no snapshots.
    """

    uid: str          # the snapshot moref, or the vm-local id when that is missing
    name: str
    path: str         # "before-upgrade / nightly", root first
    created: datetime | None
    size_gib: Decimal = Decimal(0)
    quiesced: bool = False
    # proxmox: it saved the guest's ram too, in a volume of its own
    ram_state: bool = False
    # what that volume holds, none when its storage doesn't say
    state_gib: Decimal | None = None
    # the storage it is on, `local-lvm`
    state_storage: str | None = None
    # proxmox: the volumes it alone keeps, an lvm volume chain has a whole one per disk
    disk_gib: Decimal = Decimal(0)

    @property
    def own_gib(self) -> Decimal:
        """proxmox: what removing just this one gives back, as far as its storage says"""
        return (self.state_gib or Decimal(0)) + self.disk_gib


@dataclass(frozen=True, slots=True)
class VmFile:
    """One file a vm owns per `layoutEx.file`: disks, deltas, vmx, nvram, swap, logs."""

    path: str  # `[san-01] app-01/app-01-flat.vmdk`
    size_gib: Decimal = Decimal(0)
    kind: str = ""  # diskDescriptor, diskExtent, config, ...


@dataclass(frozen=True, slots=True)
class Vm:
    # moref: the only id vcenter promises is unique, and it survives a rename
    uid: str
    name: str
    host: str | None
    powered_on: bool
    template: bool
    vcpu: int
    ram_gib: Decimal
    disk_gib: Decimal       # committed + uncommitted
    committed_gib: Decimal  # what it actually occupies today
    # true when vcenter answered without the config of the vm, e.g. its host is
    # disconnected. charged on what did come back, and counted in the report
    incomplete: bool = False
    # the two ids a kubernetes node can be matched on. instance uuid is vcenter's own and
    # cannot collide; bios uuid is smbios, so a clone or a restore from backup can carry a
    # duplicate — both are kept because `vsphere://` in a providerID means either one
    instance_uuid: str | None = None
    bios_uuid: str | None = None
    snapshots: tuple[Snapshot, ...] = ()
    # vcenter's own flag that a delete left delta disks behind
    consolidation_needed: bool = False
    vmx_path: str | None = None  # "[san-01] app-01/app-01.vmx"
    # every file it owns. empty when `layoutEx` never came back, and then gc can't know
    # what this vm holds
    files: tuple[VmFile, ...] = ()
    datastores: tuple[str, ...] = ()  # morefs, every datastore it has a file on
    # when `layoutEx` / `summary.storage` were last refreshed, the older of the two,
    # a running vm's lags its datastores' free space by minutes, sometimes far more
    layout_at: datetime | None = None
    # `runtime.bootTime`, a layout from before it has no swap files in it
    booted_at: datetime | None = None
    # every datastore path a device backs onto: disks, cdrom isos, floppies, serial files
    # layoutEx leaves out a mounted iso, this doesn't
    device_files: tuple[str, ...] = ()
    # inventory folder, e.g. "/dc1/vm/payments". none when the walk never reached a datacenter
    folder: str | None = None
    # sorted (key, value) owner tags. none = this collector reads no tags, () = it does and
    # found none, which is what makes the spend count as unattributed in showback
    tags: tuple[tuple[str, str], ...] | None = None
    # proxmox pool / vsphere resource pool, the tenant line operators already keep
    pool: str | None = None
    # when it was made, where the hypervisor says: proxmox qemu's `meta`
    created: datetime | None = None
    # a proxmox lxc's `cpulimit` when it sets no `cores`: cpu time in cores (1.5), the
    # share it is billed for. `vcpu` is then the whole cores that rounds up to
    cpu_limit: Decimal | None = None
    # an lxc with neither may use every core of its node, which `vcpu` says then. it
    # holds none of them, so it is billed on its p95 cores, or ram and disk only while
    # nothing measured it
    cpu_unbounded: bool = False
    # proxmox: what the disks' snapshots hold where the storage says, a sparse zfs zvol
    # or a subvol (used minus refer). none when no snapshotted disk is on one
    snapshot_disk_gib: Decimal | None = None
    # the storages of snapshotted disks that don't say: lvm-thin, rbd, qcow2, a zfs zvol
    # with a reservation, a linked clone or a replicated disk
    snapshot_unsized: tuple[str, ...] = ()
    # proxmox: the nodes a replication job keeps a copy of its local disks on. those
    # copies are in its committed, it is what its failover costs
    replicas: tuple[str, ...] = ()
    # proxmox: a kubernetes csi driver made it to own one replicated volume. it never runs
    # and is no waste, its disk is the cluster's data
    volume_owner: bool = False
    # proxmox: its node is down. nobody knows if it was running, so it isn't a stopped one
    node_down: bool = False
    # proxmox: the part of committed nobody measured. a thin disk pve shows no fill level
    # for counts its size, or what its storage has in use when that is less
    guessed_gib: Decimal = Decimal(0)
    # proxmox: guests that are linked clones of this template, its disk can't go before them
    linked_clones: int = 0
    # proxmox: all the node report shows snapshots of its disks to hold, whoever made them
    # and on a replica too. for the storage gap, no finding prices it
    snapshot_seen_gib: Decimal = Decimal(0)

    @property
    def running(self) -> bool:
        return self.powered_on and not self.template

    @property
    def snapshot_gib(self) -> Decimal:
        """proxmox: what its snapshots are known to hold beyond its disks, ram states
        included. none of it is in `committed_gib`"""
        own = sum((s.own_gib for s in self.snapshots), Decimal(0))
        return own + (self.snapshot_disk_gib or Decimal(0))

    @property
    def cpus(self) -> Decimal:
        """what its cpu % is a share of: its vcpu, or an lxc's cpulimit"""
        return self.cpu_limit if self.cpu_limit is not None else Decimal(self.vcpu)

    def billed_vcpu(self, used: Decimal | None = None) -> Decimal:
        """the cores it is billed for while it runs. `used` is its measured p95"""
        if self.cpu_unbounded:
            return used if used is not None else Decimal(0)
        return self.cpus

    def cpu_rule(self, measured: bool) -> str | None:
        """how its cpu is billed when it isn't whole vcpu, for the report"""
        if self.cpu_unbounded:
            return "p95" if measured else "ram+disk"
        return "cpulimit" if self.cpu_limit is not None else None

    def provisioned(self, used_vcpu: Decimal | None = None) -> dict[str, Decimal]:
        """This vm's row for `rates.allocate()` — cpu and ram only while it runs.

        storage is what the vm *occupies*, not what it promised. a thin disk eats blocks
        as it grows, so charging `committed + uncommitted` bills a 2x thin-provisioned
        cluster ~20% over the operator's own card — money that is nowhere on the invoice.
        the promise is a risk, and `thin-overcommit` is where it is reported.
        """
        return {
            "vcpu": self.billed_vcpu(used_vcpu) if self.running else Decimal(0),
            "ram_gib": self.ram_gib if self.running else Decimal(0),
            "disk_gib": self.committed_gib,
        }


@dataclass(frozen=True, slots=True)
class Pool:
    """A cluster (or a standalone host) with the iron and the vms that belong to it."""

    name: str
    kind: str                      # "cluster" or "host"
    datacenter: str | None
    hosts: tuple[Host, ...]
    datastores: tuple[Datastore, ...]
    vms: tuple[Vm, ...]
    shared_datastores: tuple[str, ...] = ()
    # what the other pools that mount those count of them, see `_elsewhere`
    elsewhere_gib: Decimal = Decimal(0)

    @property
    def key(self) -> str:
        """Stable id for the result dict — two datacenters may both hold a "prod"."""
        return f"{self.datacenter}/{self.name}" if self.datacenter else self.name

    def capacity(self) -> dict[str, Decimal]:
        """The three divisors, in `allocate()`'s vocabulary."""
        return {
            "vcpu": Decimal(sum(host.cores for host in self.hosts)),
            "ram_gib": sum((host.ram_gib for host in self.hosts), Decimal(0)),
            "storage_gib": storage_capacity(self.datastores) - self.elsewhere_gib,
        }

    def labels(self) -> dict[str, str]:
        """moref -> the id a report shows it under.

        vcenter happily holds two vms called `web-01` — different folders, different
        datacenters — so a colliding name carries its moref. without it one vm's line
        would overwrite the other's and the cluster would silently lose a vm's spend.
        """
        seen = Counter(vm.name for vm in self.vms)
        return {
            vm.uid: vm.name if seen[vm.name] == 1 else f"{vm.name} ({vm.uid})" for vm in self.vms
        }

    def allocation_payload(self, pool_card: dict, usage: dict[str, Usage] | None = None) -> dict:
        """Capacity + vms merged into the operator's card, ready for `allocate()`.

        Keyed by moref, not name: `allocate()` rejects a duplicate key rather than eat a
        vm, and a pair of same-named vms would make the whole pool unpriceable.

        A vm with no measured row simply carries no `used`, and `allocate()` charges it
        what it reserved — an absent measurement must never read as zero usage.
        """
        measured = usage or {}
        cards = pool_card.get("node_cards") or {}
        payload = {
            **{key: value for key, value in pool_card.items() if key != "node_cards"},
            "capacity": {key: str(value) for key, value in self.capacity().items()},
            "vms": [self._vm_row(vm, measured.get(vm.uid), bool(cards)) for vm in self.vms],
        }
        if cards:
            payload["nodes"] = self._nodes(cards)
        return payload

    def _nodes(self, cards: dict[str, dict]) -> dict[str, dict]:
        """every host with its iron and its own card, `{}` where it has none. a card for a
        node this pass does not have comes with no iron, the shared part pays it"""
        nodes: dict[str, dict] = {
            host.name: {
                "rate_card": cards.get(host.name) or {},
                "capacity": {"vcpu": str(host.cores), "ram_gib": str(host.ram_gib)},
            }
            for host in self.hosts
        }
        for name, card in cards.items():
            nodes.setdefault(name, {"rate_card": card})
        return nodes

    def unplaced_node_cards(self, pool_card: dict) -> tuple[str, ...]:
        """node cards that name no host of this pool: a typo, or a node gone"""
        hosts = {host.name for host in self.hosts}
        return tuple(sorted(set(pool_card.get("node_cards") or {}) - hosts))

    @staticmethod
    def _vm_row(vm: Vm, row: Usage | None, by_node: bool = False) -> dict:
        provisioned = vm.provisioned(row.vcpu if row is not None else None)
        out = {"name": vm.uid, "provisioned": {k: str(v) for k, v in provisioned.items()}}
        if row is not None:
            out["used"] = {k: str(v) for k, v in row.used(vm.committed_gib).items()}
        if by_node and vm.host:
            out["node"] = vm.host
        return out

    @property
    def hosts_powered_off(self) -> tuple[str, ...]:
        return tuple(host.name for host in self.hosts if not host.powered_on)

    @property
    def incomplete_vms(self) -> tuple[str, ...]:
        return tuple(vm.name for vm in self.vms if vm.incomplete)


def storage_capacity(datastores: Iterable[Datastore]) -> Decimal:
    """what the datastores hold, a free space two of them report counted once. two ceph
    pools on one crush root each say used + the same max avail"""
    total = Decimal(0)
    seen: set[str] = set()
    for ds in datastores:
        if ds.within is not None:
            continue
        if ds.free_group is not None and ds.free_group in seen:
            total += ds.capacity_gib - ds.free_gib
            continue
        if ds.free_group is not None:
            seen.add(ds.free_group)
        total += ds.capacity_gib
    return total


def vm_place(vm: Vm, pool: Pool | None) -> tuple[str, ...]:
    """(folder, pool, cluster) for alert routing, whichever is known. the datacenter's root
    vm folder says nothing about an owner, so it is left out. the pool goes before the
    cluster: routing's owner fallback is the first entry, and a pool is a tenant"""
    folder = vm.folder if vm.folder and vm.folder.strip("/").count("/") > 1 else None
    tenant = f"pool/{vm.pool}" if vm.pool else None
    cluster = pool.name if pool is not None and pool.kind == "cluster" else None
    return tuple(p for p in (folder, tenant, cluster) if p)


# tag keys a flat hypervisor tag (proxmox `team-web`) is split on. longest match wins, so
# `cost-center-42` is cost-center=42 and not cost=center-42
DEFAULT_TAG_KEYS = (
    "owner", "team", "env", "environment", "cost-center", "costcenter", "app", "project",
)
_TAG_SEPARATORS = "-_.+:="


def split_tag(tag: str, keys: tuple[str, ...] | list[str]) -> tuple[str, str]:
    """`team-web` -> ("team", "web") when team is a known key, else (tag, "")

    proxmox tags are flat strings with no key, so a key only exists by convention. an
    unknown tag stays whole with an empty value: kept for routing, never a made-up key
    """
    tag = tag.strip()
    low = tag.lower()
    for key in sorted({k.strip().lower() for k in keys if k.strip()}, key=len, reverse=True):
        if len(low) > len(key) + 1 and low.startswith(key) and low[len(key)] in _TAG_SEPARATORS:
            return key, tag[len(key) + 1 :]
    return low, ""


def owner_tags(
    raw: object, keys: tuple[str, ...] | list[str], pool: str | None = None
) -> tuple[tuple[str, str], ...]:
    """flat tag string (`a;b`, `a,b` or spaces) + pool -> sorted unique (key, value) pairs.
    the pool rides along as `pool=<name>`, so `required_tags: [pool]` works in showback"""
    text = raw if isinstance(raw, str) else ""
    pairs = {split_tag(t, keys) for t in re.split(r"[;,\s]+", text) if t.strip()}
    if pool:
        # membership is the fact, a `pool-x` tag only a label: one pool value, not two
        pairs = {p for p in pairs if p[0] != "pool"} | {("pool", pool)}
    return tuple(sorted(pairs))


@dataclass(frozen=True, slots=True)
class DatastoreFile:
    """One file the datastore browser listed. gc's raw material, judged elsewhere."""

    datastore: str  # moref
    # `[LocalDS_0] web-1/web-1-flat.vmdk`, the form `layoutEx.file` names it by
    path: str
    size_gib: Decimal
    # none when the host didn't say. an unknown age is never old enough to be garbage
    modified: datetime | None = None

    @property
    def folder(self) -> str:
        return self.path.rsplit("/", 1)[0] if "/" in self.path else self.path


@dataclass(frozen=True, slots=True)
class Volume:
    """one guest volume a proxmox storage listed. the raw material of leftover volumes"""

    # `<datastore uid>:<volume name>`, what a guest config's reference resolves to
    key: str
    volid: str      # `local-lvm:vm-101-disk-0`, as pve names it
    datastore: str  # uid
    # the guest its name says it belongs to, "" when the name says none
    vmid: str
    size_gib: Decimal
    # none when the storage didn't say. an unknown age is never old enough to be a leftover
    created: datetime | None = None
    # false when `size_gib` is only what it may hold: an inactive thin volume prints no
    # data%, so its size is the whole lv
    exact: bool = True
    # false when the name isn't one pve gives (`disk-0`, `cloudinit`): a csi driver's
    # `vm-9999-pvc-…`, or somebody's own. its owner is not in any guest config
    by_pve: bool = True


@dataclass(frozen=True, slots=True)
class GuestVolumes:
    """proxmox: every guest volume the storages listed, and what every guest points at.

    a guest points at a volume from its config (disks, `unusedN`, cloud-init, vm state),
    from every snapshot's config, and from its pending changes, so a disk that a reboot
    removes or adds is still one of its own. what nothing points at is a leftover, judged
    in `finops/onprem/volumes.py`
    """

    volumes: tuple[Volume, ...] = ()
    # vm uid -> every volume key it points at, `unused` ones included
    refs: dict[str, frozenset[str]] = field(default_factory=dict)
    # one key per disk a config names (cdroms and a clone's base aside): each has to be in
    # its datastore's list, or that list is hiding guest volumes and nothing on it is judged
    expected: frozenset[str] = frozenset()
    # vm uid -> (`unused0`, volid, key) per detached disk: still the guest's, not in use
    unused: dict[str, tuple[tuple[str, str, str], ...]] = field(default_factory=dict)
    # vmids nothing is judged for: config unreadable, node offline, locked, a task running
    blind: frozenset[str] = frozenset()
    # datastore uids listed whole: the node report, or a content list that hides nothing,
    # a failed list is not an empty one
    listed: frozenset[str] = frozenset()
    # datastore uid -> why it isn't listed whole
    unlisted: dict[str, str] = field(default_factory=dict)
    # volume key -> the snapshots that name it. pve won't free such a volume, not even a
    # detached one, until those snapshots are gone
    held: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # volumes a config uses by path (`/dev/pve/vm-101-disk-0`, `args`), the bare names: in
    # use on whatever storage has one
    names: frozenset[str] = frozenset()


# a template was used: cloned or deployed from, failed attempts included. -> the field
# naming the source, on the "being cloned" one that is `vm` itself
CLONE_SOURCES = {
    "VmClonedEvent": "sourceVm",
    "VmBeingClonedEvent": "vm",
    "VmDeployedEvent": "srcTemplate",
    "VmBeingDeployedEvent": "srcTemplate",
}
# a vm turned up inside the window, so the window says nothing about its past. a clone
# or a deploy names the new vm in `vm`
ARRIVALS = (
    "VmCreatedEvent",
    "VmRegisteredEvent",
    "VmDiscoveredEvent",
    "VmClonedEvent",
    "VmDeployedEvent",
)
CLONE_EVENTS = tuple(sorted(set(CLONE_SOURCES) | set(ARRIVALS)))


@dataclass(frozen=True, slots=True)
class CloneHistory:
    """What vcenter's event log says about the templates, over the history it still holds.

    `since` is the oldest event the server has at all, not the oldest clone. vcenter
    prunes by age (30 days by default), so that is how far back "never" can reach.
    """

    since: datetime
    read_at: datetime
    # template moref -> the newest clone or deploy from it
    last_cloned: dict[str, datetime] = field(default_factory=dict)
    # created, registered or discovered inside the window, too young to judge
    too_young: frozenset[str] = frozenset()

    @property
    def days(self) -> int:
        return max(0, (self.read_at - self.since).days)


def clone_history(
    events: list[dict],
    since: datetime,
    templates: dict[str, str],
    *,
    created: dict[str, datetime] | None = None,
    now: datetime | None = None,
) -> CloneHistory:
    """Plain event dicts (`type` plus the event's own fields) into a per-template answer.

    An event names a vm by moref and by name. The moref wins, the name is used only when
    the moref is missing, and then it may match two templates. Both count as cloned,
    which can only ever take a "never" away.
    """
    by_name: dict[str, set[str]] = {}
    for uid, name in templates.items():
        by_name.setdefault(name, set()).add(uid)

    def match(arg: object) -> set[str]:
        if not isinstance(arg, dict):
            return set()
        ref = _text(arg.get("vm"))
        if ref:
            return {ref} if ref in templates else set()
        return set(by_name.get(_text(arg.get("name")), ()))

    last: dict[str, datetime] = {}
    young: set[str] = set()
    for event in events:
        kind = _text(event.get("type")).rsplit(".", 1)[-1]
        source = CLONE_SOURCES.get(kind)
        when = _when(event.get("createdTime"))
        if source and when is not None:
            for uid in match(event.get(source)):
                last[uid] = max(when, last.get(uid, when))
        if kind in ARRIVALS:
            young |= match(event.get("vm"))
    for uid, moment in (created or {}).items():
        if uid in templates and moment > since:
            young.add(uid)
    return CloneHistory(
        since=since,
        read_at=now or datetime.now(UTC),
        last_cloned=last,
        too_young=frozenset(young),
    )


BLOCK = "block"
FILE = "file"
# the flavor vanilla vsphere csi writes. supervisor and guest clusters hand volumes back
# and forth by pvc name, so a handle there never matches a cns id and is not judged
VANILLA = "VANILLA"


@dataclass(frozen=True, slots=True)
class CnsEntity:
    """One kubernetes object cns still records against a volume."""

    kind: str        # PERSISTENT_VOLUME / PERSISTENT_VOLUME_CLAIM / POD
    name: str
    namespace: str = ""
    cluster: str = ""


@dataclass(frozen=True, slots=True)
class CnsVolume:
    """One container volume vcenter's cns knows about. judged in `finops/onprem/cns.py`."""

    id: str
    name: str = ""
    datastore_url: str = ""
    capacity_mib: int = 0
    backing: str = BLOCK
    # `[ds] fcd/<id>.vmdk`, the join onto the browse and the vm layouts. "" when not sent
    disk_path: str = ""
    clusters: tuple[str, ...] = ()  # container cluster ids, the array when there is one
    flavor: str = ""
    entities: tuple[CnsEntity, ...] = ()
    # the vsphere users the csi driver wrote it as. two clusters on one cluster id
    # usually differ here, and that is the only trace of them cns keeps
    users: tuple[str, ...] = ()

    @property
    def capacity_gib(self) -> Decimal:
        return Decimal(self.capacity_mib) / MIB_PER_GIB

    def named(self, kind: str) -> tuple[str, ...]:
        """`namespace/name` (or just the name) of every recorded entity of one kind."""
        return tuple(
            f"{e.namespace}/{e.name}" if e.namespace else e.name
            for e in self.entities
            if e.kind == kind and e.name
        )


@dataclass(frozen=True, slots=True)
class CnsVolumes:
    """What `CnsQueryVolume` returned, and when."""

    volumes: tuple[CnsVolume, ...] = ()
    read_at: datetime | None = None


def cns_volumes(items: object) -> tuple[CnsVolume, ...]:
    """Plain `CnsVolume` dicts (the wire's `_plain`) into `CnsVolume`s. no id, no volume."""
    out: list[CnsVolume] = []
    for item in _items(items):
        if not isinstance(item, dict):
            continue
        ref = item.get("volumeId")
        vid = _text(ref.get("id")) if isinstance(ref, dict) else _text(ref)
        if not vid:
            continue
        meta = _dict(item.get("metadata"))
        array = [c for c in _items(meta.get("containerClusterArray")) if isinstance(c, dict)]
        rows = array or [_dict(meta.get("containerCluster"))]
        clusters = [_text(c.get("clusterId")) for c in rows]
        flavors = {_text(c.get("clusterFlavor")).upper() for c in rows} - {""}
        users = [_text(c.get("vSphereUser")).lower() for c in rows]
        backing = _dict(item.get("backingObjectDetails"))
        kind = _text(item.get("volumeType")).lower()
        if kind not in (BLOCK, FILE):
            kind = FILE if "backingFileId" in backing else BLOCK
        if len(flavors) > 1:
            flavor = "mixed"  # two flavors on one volume is odd enough to not judge it
        else:
            flavor = next(iter(flavors), "")
        out.append(
            CnsVolume(
                id=vid,
                name=_text(item.get("name")),
                datastore_url=_text(item.get("datastoreUrl")),
                capacity_mib=_int(backing.get("capacityInMb")),
                backing=kind,
                disk_path=_text(backing.get("backingDiskPath")),
                clusters=tuple(dict.fromkeys(c for c in clusters if c)),
                flavor=flavor,
                users=tuple(dict.fromkeys(u for u in users if u)),
                entities=tuple(
                    _cns_entity(e) for e in _items(meta.get("entityMetadata"))
                    if isinstance(e, dict)
                ),
            )
        )
    return tuple(out)


def _cns_entity(item: dict) -> CnsEntity:
    return CnsEntity(
        kind=_text(item.get("entityType")).upper(),
        name=_text(item.get("entityName")),
        namespace=_text(item.get("namespace")),
        cluster=_text(item.get("clusterId")),
    )


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True, slots=True)
class SiteInventory:
    """One pass over one vcenter. The leftovers are findings, not errors."""

    pools: tuple[Pool, ...]
    orphan_vms: tuple[Vm, ...] = ()                   # on no host vcenter will admit to
    unmounted_datastores: tuple[Datastore, ...] = ()  # no host mounts them, nothing can use them
    # every datastore of the site, once. a san mounted by three clusters is on three pools'
    # lists, so what is on the site's datastores can only be summed here
    datastores: tuple[Datastore, ...] = ()
    # moref -> measured usage, for the vms with enough perf history. empty when the pass
    # read no counters at all, which is not the same as every vm sitting at zero
    usage: dict[str, Usage] = field(default_factory=dict)
    # datastore moref -> every vmdk/vmx on it. a datastore that wasn't browsed (no grant,
    # timed out, failed) is absent, and absent means every file on it is live
    files: dict[str, tuple[DatastoreFile, ...]] = field(default_factory=dict)
    # vcenter's clone events for the templates. none on a host agent, which keeps no
    # such history, or when the read failed, and then a template gets no verdict
    clones: CloneHistory | None = None
    # vcenter's cns volumes. none on a host agent (no cns), when not asked or the read
    # failed, and then no volume gets a verdict
    cns: CnsVolumes | None = None
    # vm morefs a host or a datastore names that the vm read never returned, i.e. vms in
    # folders this login can't see. their files are nobody's as far as gc can tell
    hidden_vms: tuple[str, ...] = ()
    # proxmox's volume lists and guest references, read on the waste pass only. none on
    # vsphere, and on a pass that didn't ask
    volumes: GuestVolumes | None = None
    # proxmox: nodes and storages that are there, didn't answer and were never seen
    # before, so the capacity is short by them
    unread: tuple[str, ...] = ()

    def pool(self, key: str) -> Pool | None:
        return next((pool for pool in self.pools if pool.key == key or pool.name == key), None)

    def vms(self) -> tuple[Vm, ...]:
        """Every vm, placed or not. A vm runs on one host, so pools cannot overlap."""
        return tuple(vm for pool in self.pools for vm in pool.vms) + self.orphan_vms


def build_site(
    clusters: Props,
    hosts: Props,
    datastores: Props,
    vms: Props,
    ancestry: Props | None = None,
    datacenters: Props | None = None,
) -> SiteInventory:
    """Assemble pools out of a handful of property calls. Membership comes off the hosts.

    `clusters[id]["host"]` lists a cluster's hosts, and each host lists its `vm` and
    `datastore`, so the whole membership graph arrives with the objects themselves — no
    per-object round trip, and no second traversal to maintain.

    `ancestry` is anything that carries a `parent` — folders and compute resources — and
    is used for two things: naming the datacenter a pool sits in, and a vm's folder path.
    """
    dc_of = _datacenter_index(ancestry or {}, datacenters or {})
    folder_of = _folder_paths(ancestry or {}, datacenters or {})
    host_objects = {host_id: _host(host_id, props) for host_id, props in hosts.items()}
    host_names = {host_id: host.name for host_id, host in host_objects.items()}
    vm_objects = {
        vm_id: _vm(vm_id, props, host_names, folder_of.get(_text(props.get("parent"))))
        for vm_id, props in vms.items()
    }
    ds_objects = {
        ds_id: _seen_by(_datastore(ds_id, props), host_objects, vm_objects, props, vms)
        for ds_id, props in datastores.items()
    }

    # (name, kind, datacenter, host ids) — membership first, objects once it is settled,
    # because "is this datastore shared" can only be answered across all pools
    members: list[tuple[str, str, str | None, list[str]]] = []
    claimed: set[str] = set()
    for cluster_id, props in clusters.items():
        own = [host_id for host_id in _refs(props.get("host")) if host_id in host_objects]
        claimed.update(own)
        members.append(
            (
                _text(props.get("name")) or cluster_id,
                "cluster",
                dc_of.get(_text(props.get("parent"))),
                own,
            )
        )
    # a host in no cluster is its own pool: its own iron, its own price
    for host_id, host in host_objects.items():
        if host_id not in claimed:
            members.append(
                (host.name, "host", dc_of.get(_text(hosts[host_id].get("parent"))), [host_id])
            )

    grouped = [
        (name, kind, datacenter, own, _group(own, hosts, ds_objects, vm_objects))
        for name, kind, datacenter, own in members
    ]
    # by moref, never by name: two datacenters each have a "LocalDS_0" and they are
    # different arrays, so a name key would call every one of them shared
    mounts: dict[str, list[int]] = {}
    for i, (*_, (pool_ds, _)) in enumerate(grouped):
        for ds_id in pool_ds:
            mounts.setdefault(ds_id, []).append(i)
    shared = {ds_id: at for ds_id, at in mounts.items() if len(at) > 1}
    cores = [sum(host_objects[host_id].cores for host_id in own) for *_, own, _ in grouped]
    elsewhere = _elsewhere([content for *_, content in grouped], cores, shared)

    pools = tuple(
        Pool(
            name=name,
            kind=kind,
            datacenter=datacenter,
            hosts=tuple(host_objects[host_id] for host_id in own),
            datastores=tuple(pool_ds.values()),
            vms=tuple(pool_vms.values()),
            shared_datastores=tuple(
                sorted(ds.name for ds_id, ds in pool_ds.items() if ds_id in shared)
            ),
            elsewhere_gib=elsewhere[i],
        )
        for i, (name, kind, datacenter, own, (pool_ds, pool_vms)) in enumerate(grouped)
    )

    mounted = {ds_id for props in hosts.values() for ds_id in _refs(props.get("datastore"))}
    placed = {vm_id for props in hosts.values() for vm_id in _refs(props.get("vm"))}
    named = placed | {vm_id for ds in ds_objects.values() for vm_id in ds.vms}
    return SiteInventory(
        pools=pools,
        orphan_vms=tuple(vm for vm_id, vm in vm_objects.items() if vm_id not in placed),
        unmounted_datastores=tuple(
            sorted(
                (ds for ds_id, ds in ds_objects.items() if ds_id not in mounted),
                key=lambda ds: ds.name,
            )
        ),
        datastores=tuple(ds_objects.values()),
        hidden_vms=tuple(sorted(named - set(vm_objects))),
    )


def datastore_files(ds_id: str, results: object) -> tuple[DatastoreFile, ...]:
    """`HostDatastoreBrowserSearchResults` (plain dicts) -> one row per file, path sorted."""
    out = []
    for folder in _items(results):
        if not isinstance(folder, dict):
            continue
        base = _text(folder.get("folderPath"))
        for info in _items(folder.get("file")):
            if not isinstance(info, dict):
                continue
            name = _text(info.get("path"))
            if not name:
                continue
            path = _ds_path(base, name)
            out.append(
                DatastoreFile(
                    datastore=ds_id,
                    path=path,
                    size_gib=Decimal(_int(info.get("fileSize"))) / BYTES_PER_GIB,
                    modified=_when(info.get("modification")),
                )
            )
    return tuple(sorted(out, key=lambda row: row.path))


def _ds_path(folder: str, name: str) -> str:
    """`[ds] vm/` + `a.vmdk` -> `[ds] vm/a.vmdk`, the form `layoutEx.file` uses.

    esxi answers `[ds]`, `[ds] ` or `[ds] vm/`, vcsim `[ds]/vm`. all land the same
    """
    if folder.startswith("[") and "]" in folder:
        end = folder.index("]") + 1
        ds, rest = folder[:end], folder[end:].strip().strip("/")
        return f"{ds} {rest}/{name}" if rest else f"{ds} {name}"
    return f"{folder.rstrip('/')}/{name}" if folder else name


def _group(
    members: list[str],
    hosts: Props,
    ds_objects: dict[str, Datastore],
    vm_objects: dict[str, Vm],
) -> tuple[dict[str, Datastore], dict[str, Vm]]:
    """The datastores and vms hanging off a set of hosts, deduped.

    A shared datastore is mounted by every host that can see it, so without the dedupe a
    three-host cluster would count the same san three times.
    """
    pool_ds: dict[str, Datastore] = {}
    pool_vms: dict[str, Vm] = {}
    for host_id in members:
        props = hosts[host_id]
        for ds_id in _refs(props.get("datastore")):
            if ds_id in ds_objects:
                pool_ds[ds_id] = ds_objects[ds_id]
        for vm_id in _refs(props.get("vm")):
            if vm_id in vm_objects:
                pool_vms[vm_id] = vm_objects[vm_id]
    return pool_ds, pool_vms


def _elsewhere(
    pools: list[tuple[dict[str, Datastore], dict[str, Vm]]],
    cores: list[int],
    shared: dict[str, list[int]],
) -> list[Decimal]:
    """pool by pool, how much of the datastores it mounts the other pools count.

    A pool counts what its own vms hold there. What is left is free or nobody's, any of
    them could fill it, so it goes by cores. The parts add up to the datastore, so its GiB
    cost what they do and none is paid for twice.
    """
    out = [Decimal(0)] * len(pools)
    held: dict[str, dict[int, Decimal]] = {ds_id: dict.fromkeys(at, Decimal(0))
                                           for ds_id, at in shared.items()}
    for i in {i for at in shared.values() for i in at}:
        pool_ds, pool_vms = pools[i]
        for vm in pool_vms.values():
            for ds_id, gib in _held(vm, pool_ds).items():
                if ds_id in held:
                    held[ds_id][i] += gib
    for ds_id, by_pool in held.items():
        datastore = pools[shared[ds_id][0]][0][ds_id]
        claimed = sum(by_pool.values(), Decimal(0))
        # dedup lets vms claim more than is written, they can't hold more than that
        taken = min(claimed, datastore.capacity_gib - datastore.free_gib)
        rest = datastore.capacity_gib - taken
        able = sum(cores[i] for i in by_pool)
        for i, gib in by_pool.items():
            part = rest * cores[i] / able + (taken * gib / claimed if claimed else 0)
            out[i] += datastore.capacity_gib - part
    return out


def _held(vm: Vm, pool_ds: dict[str, Datastore]) -> dict[str, Decimal]:
    """what a vm occupies on each datastore: divided the way its files are, evenly when
    their layout didn't come back"""
    on = [ds_id for ds_id in vm.datastores if ds_id in pool_ds] or list(pool_ds)
    size = dict.fromkeys(on, Decimal(0))
    named = {pool_ds[ds_id].name: ds_id for ds_id in on}
    for file in vm.files if len(on) > 1 else ():
        ds_id = named.get(file.path.partition("]")[0].lstrip("["))
        if ds_id is not None:
            size[ds_id] += file.size_gib
    total = sum(size.values(), Decimal(0))
    return {
        ds_id: vm.committed_gib * (gib / total if total else Decimal(1) / len(on))
        for ds_id, gib in size.items()
    }


def _datacenter_index(ancestry: Props, datacenters: Props) -> dict[str, str]:
    """moref of anything under a datacenter -> that datacenter's name.

    A cluster sits in the datacenter's host folder, possibly nested; a standalone host
    sits under a compute resource that sits in that same folder. Both are the same walk
    upwards. Absent ancestry just means pools come back unqualified.
    """
    names = {dc_id: _text(props.get("name")) or dc_id for dc_id, props in datacenters.items()}
    parent = {
        node_id: _text(props.get("parent")) or "" for node_id, props in ancestry.items()
    }
    index: dict[str, str] = dict(names)
    for node_id in parent:
        seen: set[str] = set()
        current = node_id
        while current and current not in seen:
            seen.add(current)
            if current in names:
                for step in seen:
                    index[step] = names[current]
                break
            current = parent.get(current, "")
    return index


def _folder_paths(ancestry: Props, datacenters: Props) -> dict[str, str]:
    """moref of a folder -> its inventory path, `/dc1/vm/payments`, govc style.

    only nodes whose walk ends at a datacenter get one. a datacenter nested in folders of
    its own is named alone, its parents are not part of the path
    """
    names = {dc_id: _text(props.get("name")) or dc_id for dc_id, props in datacenters.items()}
    out: dict[str, str] = {}
    for node_id in ancestry:
        parts: list[str] = []
        seen: set[str] = set()
        current = node_id
        while current and current not in seen:
            seen.add(current)
            if current in names:
                out[node_id] = "/" + "/".join([names[current], *reversed(parts)])
                break
            props = ancestry.get(current)
            if props is None:
                break
            parts.append(_text(props.get("name")) or current)
            current = _text(props.get("parent"))
    return out


def _host(host_id: str, props: dict[str, object]) -> Host:
    name = _text(props.get("name")) or host_id
    # cores and memory are the divisors under every rate, so a host that will not say
    # is a failed pass and not a free host. there are tens of hosts, not thousands
    cores = _int(props.get("hardware.cpuInfo.numCpuCores"))
    ram_bytes = _int(props.get("hardware.memorySize"))
    if cores <= 0 or ram_bytes <= 0:
        raise ConfigError(f"host {name!r} reported no cpu cores or memory, inventory incomplete")
    return Host(
        name=name,
        cores=cores,
        threads=_int(props.get("hardware.cpuInfo.numCpuThreads")) or cores,
        ram_gib=Decimal(ram_bytes) / BYTES_PER_GIB,
        powered_on=_text(props.get("runtime.powerState")) == POWERED_ON,
        version=_text(props.get("config.product.version")) or None,
    )


def _datastore(ds_id: str, props: dict[str, object]) -> Datastore:
    name = _text(props.get("name")) or ds_id
    capacity = _int(props.get("summary.capacity"))
    if capacity <= 0:
        raise ConfigError(f"datastore {name!r} reported no capacity, inventory incomplete")
    free = _int(props.get("summary.freeSpace"))
    return Datastore(
        uid=ds_id,
        name=name,
        capacity_gib=Decimal(capacity) / BYTES_PER_GIB,
        free_gib=Decimal(free) / BYTES_PER_GIB,
        provisioned_gib=Decimal(capacity - free + _int(props.get("summary.uncommitted")))
        / BYTES_PER_GIB,
        kind=_text(props.get("summary.type")) or None,
        url=_text(props.get("summary.url")) or None,
        mount_hosts=tuple(_mount_hosts(props.get("host"))),
        free_at=_when(props.get("info.timestamp")),
        vms=tuple(_refs(props.get("vm"))),
    )


def _vm(
    vm_id: str, props: dict[str, object], host_names: dict[str, str], folder: str | None = None
) -> Vm:
    name = _text(props.get("name")) or vm_id
    host = _text(props.get("runtime.host"))
    vcpu = _int(props.get("config.hardware.numCPU"))
    ram_mib = _int(props.get("config.hardware.memoryMB"))
    committed = _int(props.get("summary.storage.committed"))
    uncommitted = _int(props.get("summary.storage.uncommitted"))
    return Vm(
        uid=vm_id,
        name=name,
        # a finding names the host an operator can log into, not its moref
        host=host_names.get(host, host) or None,
        powered_on=_text(props.get("runtime.powerState")) == POWERED_ON,
        template=bool(props.get("config.template")),
        vcpu=vcpu,
        ram_gib=Decimal(ram_mib) / MIB_PER_GIB,
        disk_gib=Decimal(committed + uncommitted) / BYTES_PER_GIB,
        committed_gib=Decimal(committed) / BYTES_PER_GIB,
        # a vm whose host is disconnected answers name and little else: charge what came
        # back, and let the report name it rather than dropping it
        incomplete=vcpu <= 0 or ram_mib <= 0,
        instance_uuid=_text(props.get("config.instanceUuid")) or None,
        bios_uuid=_text(props.get("config.uuid")) or None,
        snapshots=_snapshots(props),
        consolidation_needed=props.get("runtime.consolidationNeeded") is True,
        vmx_path=_text(props.get("config.files.vmPathName")) or None,
        files=_vm_files(props.get("layoutEx.file")),
        datastores=tuple(_refs(props.get("datastore"))),
        layout_at=_oldest(
            _when(props.get("layoutEx.timestamp")),
            _when(props.get("summary.storage.timestamp")),
        ),
        booted_at=_when(props.get("runtime.bootTime")),
        device_files=_device_files(props.get("config.hardware.device")),
        folder=folder,
    )


def _seen_by(
    datastore: Datastore,
    hosts: dict[str, Host],
    vms: dict[str, Vm],
    props: dict[str, object],
    vm_props: Props,
) -> Datastore:
    unseen = tuple(host for host in datastore.mount_hosts if host not in hosts)
    hidden = tuple(vm for vm in datastore.vms if vm not in vms)
    gap = _hidden_gib(datastore, props, vm_props)
    if not unseen and not hidden and not gap:
        return datastore
    return replace(datastore, unseen_hosts=unseen, hidden_vms=hidden, hidden_gib=gap)


def _hidden_gib(datastore: Datastore, props: dict[str, object], vm_props: Props) -> Decimal:
    """`summary.uncommitted` minus what the visible vms claim there, 0 under the slack.

    no answer either way (no total, a vm without `storage.perDatastoreUsage`) is 0: the
    check only adds doubt, it never clears any. a thick hidden vm has nothing uncommitted
    and stays invisible to it
    """
    total = props.get("summary.uncommitted")
    if total is None:
        return Decimal(0)
    claimed = 0
    for vm_id in datastore.vms:
        if vm_id not in vm_props:
            continue
        usage = vm_props[vm_id].get("storage.perDatastoreUsage")
        if usage is None:
            return Decimal(0)
        for row in _items(usage):
            if isinstance(row, dict) and _text(row.get("datastore")) == datastore.uid:
                claimed += _int(row.get("uncommitted"))
    gap = Decimal(_int(total) - claimed) / BYTES_PER_GIB
    return gap if gap > HIDDEN_SLACK_GIB else Decimal(0)


def _device_files(value: object) -> tuple[str, ...]:
    """every `backing.fileName` on a vm's devices, a disk's parent chain included"""
    out: list[str] = []
    for device in _items(value):
        backing = device.get("backing") if isinstance(device, dict) else None
        seen = 0
        while isinstance(backing, dict) and seen < 64:
            name = _text(backing.get("fileName"))
            if name.startswith("["):
                out.append(name)
            backing = backing.get("parent")
            seen += 1
    return tuple(dict.fromkeys(out))


def _vm_files(value: object) -> tuple[VmFile, ...]:
    out = []
    for item in _items(value):
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        if name:
            out.append(
                VmFile(
                    path=name,
                    size_gib=Decimal(_int(item.get("size"))) / BYTES_PER_GIB,
                    kind=_text(item.get("type")),
                )
            )
    return tuple(out)


def _mount_hosts(value: object) -> list[str]:
    """`DatastoreHostMount` list -> host morefs. a bare moref list is taken as-is."""
    out = []
    for mount in _items(value):
        key = mount.get("key") if isinstance(mount, dict) else mount
        if key:
            out.append(str(key))
    return out


# file types that are a snapshot's own state, never a disk
_SNAPSHOT_FILES = ("snapshotData", "snapshotMemory")


def _snapshots(props: dict[str, object]) -> tuple[Snapshot, ...]:
    """The snapshot tree flattened root first, each sized off `layoutEx`.

    A snapshot freezes the disk chain it lists in `layoutEx.snapshot`, and the vm writes
    to the next link from then on — so the delta a snapshot *started* is the unit right
    after its own chain, in any chain that extends it (a child snapshot's, or the disk's
    current one in `layoutEx.disk`). plus its vmsn and vmem. a missing layout is size 0
    """
    info = props.get("snapshot")
    roots = _items(info.get("rootSnapshotList")) if isinstance(info, dict) else []
    if not roots:
        return ()
    files = {
        _int(item.get("key")): item
        for item in _items(props.get("layoutEx.file"))
        if isinstance(item, dict) and item.get("key") is not None
    }
    layouts = {
        _text(item.get("key")): item
        for item in _items(props.get("layoutEx.snapshot"))
        if isinstance(item, dict)
    }
    # every chain we know of per disk, snapshot ones and the live one
    chains: dict[int, list[list[tuple[int, ...]]]] = {}
    for disks in [_items(layout.get("disk")) for layout in layouts.values()] + [
        _items(props.get("layoutEx.disk"))
    ]:
        for disk in disks:
            if isinstance(disk, dict):
                chains.setdefault(_int(disk.get("key")), []).append(_chain(disk))

    def size(layout: dict | None) -> Decimal:
        if layout is None:
            return Decimal(0)
        own: set[int] = set()
        for key in ("dataKey", "memoryKey"):
            file_key = _int(layout.get(key)) if layout.get(key) is not None else None
            # memoryKey is -1 or unset with no memory file, and key 0 is usually the vmx
            if file_key in files and files[file_key].get("type") in _SNAPSHOT_FILES:
                own.add(file_key)
        for disk in _items(layout.get("disk")):
            if not isinstance(disk, dict):
                continue
            frozen = _chain(disk)
            for other in chains.get(_int(disk.get("key")), []):
                if len(other) > len(frozen) and other[: len(frozen)] == frozen:
                    own.update(other[len(frozen)])
        return Decimal(sum(_int(files[k].get("size")) for k in own if k in files)) / BYTES_PER_GIB

    out: list[Snapshot] = []

    def walk(nodes: list, parent: str) -> None:
        for node in nodes:
            if not isinstance(node, dict):
                continue
            name = _text(node.get("name"))
            path = f"{parent} / {name}" if parent else name
            ref = _text(node.get("snapshot"))
            out.append(
                Snapshot(
                    uid=ref or _text(node.get("id")) or path,
                    name=name,
                    path=path,
                    created=_when(node.get("createTime")),
                    size_gib=size(layouts.get(ref)),
                    quiesced=node.get("quiesced") is True,
                )
            )
            walk(_items(node.get("childSnapshotList")), path)

    walk(roots, "")
    return tuple(out)


def _chain(disk: dict) -> list[tuple[int, ...]]:
    """One disk's chain as file-key tuples, base first. a unit is descriptor + extent."""
    return [
        tuple(_int(key) for key in _items(unit.get("fileKey")))
        for unit in _items(disk.get("chain"))
        if isinstance(unit, dict)
    ]


def _items(value: object) -> list:
    if value is None:
        return []
    if isinstance(value, list | tuple):
        return list(value)
    return [value]


def _when(value: object) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        try:
            moment = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    # vcenter sends utc, a naive time is taken as that
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _oldest(*moments: datetime | None) -> datetime | None:
    known = [m for m in moments if m is not None]
    return min(known) if known else None


def _refs(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list | tuple):
        return [str(item) for item in value]
    return [str(value)]


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _int(value: object) -> int:
    # an unset property is absent rather than None, and vcenter sends longs as str
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
