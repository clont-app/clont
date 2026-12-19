"""proxmox leftover volumes: what a storage lists that no guest points at

pve names a guest volume for its guest (`vm-101-disk-0`, `subvol-200-disk-1`), so every
listed volume says whose it is, and every guest config says what it uses. three shapes:

* **unused-disk** — a config's `unusedN`: detached from the guest, kept by it, holding
  its space. read off the config; the size only where the volume is listed
* **orphan-volume** — named for a vmid no guest in the cluster has. a guest removed
  with "destroy unreferenced disks" off, or a restore that failed half way
* **stray-volume** — named for a guest that exists, which points at it from nowhere:
  no disk, no `unusedN`, no snapshot, no pending change. a failed disk move, a copy a
  migration left on the old node, an import that never got attached

clont reads with a read-only token, and pve's content list hides guest volumes from
one. lvm, lvm-thin and zfs pools are listed off the node report instead (Sys.Audit);
ceph rbd and the rest aren't judged, unless the token already sees their whole list.

conservative, a false leftover is somebody's data:

* a datastore not listed whole judges nothing, and neither does one whose list is
  missing a disk some guest names: that list is short, so it may be short a leftover too
* a vmid whose guest is locked (clone, migrate, backup, rollback), named by a running
  task, on an offline node, or whose config, pending list or a snapshot didn't read is
  blind: its volumes get no verdict
* a linked clone holds its template's base volume, a replication job holds the copy on
  its target node, cloud-init and saved vm state count like disks
* a volume younger than `onprem_gc_min_age_days` is live. the node report, rbd and zfs
  don't say when a volume was made, so mostly the age is how long passes have seen
  nothing point at it: `seen` is that memory, kept by the provider. a one-shot run, or
  the first week after a restart, judges nothing there. a volume that gets pointed at,
  or whose guest goes blind, starts over
* shared storage another cluster reaches may hold that cluster's guests. one clont reads
  too (a peer site with the same storage, by server and export, lun or monitors) adds its
  guests: a volume named for one of them is live. one clont doesn't read is named in
  `inventory.shared_storages`, and that storage gets no verdict. every shared verdict
  keeps a doubt, a cluster nobody named may reach it too
* a vmid gets reused: a guest made after the volume was (qemu keeps `meta` ctime) may
  not be the one it belonged to. that is a doubt on the stray, not a reason to call it
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from clont.core.logging import get_logger
from clont.finops.base import FinOpsTuning
from clont.finops.onprem.gc import Peer
from clont.providers.onprem.inventory import Datastore, SiteInventory, Vm, Volume

log = get_logger("clont.finops.onprem.volumes")

UNUSED_DISK = "unused-disk"
ORPHAN_VOLUME = "orphan-volume"
STRAY_VOLUME = "stray-volume"

SHARED_DOUBT = "on shared storage, a guest of another cluster that reaches it may use it"
REUSED_DOUBT = (
    "guest {vmid} was made after this volume, so the vmid was likely reused and it may be "
    "an earlier guest's"
)


@dataclass(frozen=True, slots=True)
class Leftover:
    kind: str
    volid: str
    key: str
    datastore: Datastore | None
    size_gib: Decimal | None  # none when the list hid it
    vmid: str = ""  # the guest its name says it belongs to
    # when it was made, or when a pass first saw it unreferenced (see `seen`)
    created: datetime | None = None
    seen: bool = False  # `created` is the first-seen time, the storage keeps none
    vm: Vm | None = None  # the guest it belongs to: unused-disk, stray-volume
    slot: str = ""  # `unused0`
    doubts: tuple[str, ...] = ()
    snapshots: tuple[str, ...] = ()  # snapshots that still name it, pve frees it after them
    # false when `size_gib` is only what it may hold, see `Volume.exact`
    exact: bool = True


@dataclass(frozen=True, slots=True)
class Verdict:
    leftovers: tuple[Leftover, ...]  # orphan-volume and stray-volume
    unused: tuple[Leftover, ...]
    judged: tuple[str, ...]  # datastore uids
    # datastore name -> why it wasn't judged
    skipped: dict[str, str]


def judge(
    site: SiteInventory,
    tuning: FinOpsTuning,
    now: datetime,
    seen: dict[str, datetime] | None = None,
    peers: Iterable[Peer] = (),
    declared: Iterable[str] = (),
) -> Verdict | None:
    """none when the pass read no volumes (vsphere, or the hourly cost pass). `seen` is
    volume key -> first seen unreferenced, updated in place. `peers` are the other sites
    clont reads, `declared` the storages `inventory.shared_storages` names"""
    index = site.volumes
    if index is None:
        return None
    stores = {ds.uid: ds for ds in site.datastores}
    guests = {vm.uid.split("/", 1)[-1]: vm for vm in site.vms()}
    by_key = {v.key: v for v in index.volumes}
    live = set().union(*index.refs.values()) if index.refs else set()

    skipped: dict[str, str] = {}
    hidden: dict[str, int] = {}
    for key in index.expected:
        ds_uid = _ds(key)
        if ds_uid in stores and key not in by_key:
            hidden[ds_uid] = hidden.get(ds_uid, 0) + 1
    foreign, peer_doubts = _peer_guests(stores, list(peers))
    named = set(declared)
    judged = []
    for uid, ds in sorted(stores.items()):
        if _shared(ds) and {ds.name, uid.split("/", 1)[-1]} & named:
            skipped[ds.name] = (
                "inventory.shared_storages says a cluster clont doesn't read reaches it, so "
                "its volumes count as live"
            )
        elif uid not in index.listed:
            skipped[ds.name] = index.unlisted.get(uid, "its volume list didn't come back")
        elif uid in hidden:
            skipped[ds.name] = (
                f"its list is missing {hidden[uid]} disk(s) the guests name, so it may "
                "be missing leftovers too"
            )
        else:
            judged.append(uid)
    if skipped:
        why = "; ".join(f"{name}: {reason}" for name, reason in skipped.items())
        log.info("leftover volumes not judged on %s", why)

    limit = timedelta(days=float(tuning.onprem_gc_min_age_days))
    memory = seen if seen is not None else {}
    unreferenced: set[str] = set()
    leftovers = []
    for volume in index.volumes:
        if volume.datastore not in judged:
            continue
        if volume.key in live or not volume.vmid or volume.vmid in index.blind:
            continue
        # a guest of a peer cluster that reaches this storage
        if volume.vmid in foreign.get(volume.datastore, ()):
            continue
        unreferenced.add(volume.key)
        since, by_memory = volume.created, False
        if since is None and seen is not None:
            since, by_memory = memory.setdefault(volume.key, now), True
        if since is None or now - since < limit:
            continue
        ds = stores[volume.datastore]
        vm = guests.get(volume.vmid)
        doubts = list(_doubts(ds)) + list(peer_doubts.get(volume.datastore, ()))
        if vm is not None and vm.created is not None and vm.created > since:
            doubts.append(REUSED_DOUBT.format(vmid=volume.vmid))
        leftovers.append(
            Leftover(
                kind=STRAY_VOLUME if vm is not None else ORPHAN_VOLUME,
                volid=volume.volid,
                key=volume.key,
                datastore=ds,
                size_gib=volume.size_gib,
                vmid=volume.vmid,
                created=since,
                seen=by_memory,
                vm=vm,
                doubts=tuple(doubts),
                exact=volume.exact,
            )
        )
    # what a judged storage no longer shows unreferenced starts over next time
    for key in [k for k in memory if _ds(k) in judged and k not in unreferenced]:
        del memory[key]

    vms = {vm.uid: vm for vm in site.vms()}
    unused = []
    for uid, slots in sorted(index.unused.items()):
        vm = vms.get(uid)
        if vm is None:
            continue
        for slot, volid, key in slots:
            listed: Volume | None = by_key.get(key)
            unused.append(
                Leftover(
                    kind=UNUSED_DISK,
                    volid=volid,
                    key=key,
                    datastore=stores.get(_ds(key)),
                    size_gib=listed.size_gib if listed else None,
                    vmid=uid.split("/", 1)[-1],
                    created=listed.created if listed else None,
                    vm=vm,
                    slot=slot,
                    snapshots=index.held.get(key, ()),
                    exact=listed.exact if listed else True,
                )
            )
    return Verdict(
        leftovers=tuple(leftovers), unused=tuple(unused), judged=tuple(judged), skipped=skipped
    )


def _ds(key: str) -> str:
    return key.rsplit(":", 1)[0]


def _shared(ds: Datastore) -> bool:
    # a shared storage's uid has no node in it, see proxmox `_ds_uid`
    return ds.uid.count("/") == 1


def _doubts(ds: Datastore) -> tuple[str, ...]:
    return (SHARED_DOUBT,) if _shared(ds) else ()


def _peer_guests(
    stores: dict[str, Datastore], peers: list[Peer]
) -> tuple[dict[str, set[str]], dict[str, tuple[str, ...]]]:
    """datastore uid -> vmids of the peer sites' guests that reach it, and -> the doubt a
    peer that wasn't read leaves. a peer reaches a storage that has the same `url`"""
    foreign: dict[str, set[str]] = {}
    doubts: dict[str, tuple[str, ...]] = {}
    shared = {uid: ds.url for uid, ds in stores.items() if _shared(ds) and ds.url}
    failed = sorted(peer.alias for peer in peers if peer.site is None)
    for peer in peers:
        if peer.site is None:
            continue
        theirs = {ds.url for ds in peer.site.datastores if ds.url}
        vmids = {vm.uid.split("/", 1)[-1] for vm in peer.site.vms()}
        for uid, url in shared.items():
            if url in theirs:
                foreign.setdefault(uid, set()).update(vmids)
    if failed:
        why = (
            f"site {', '.join(failed)} wasn't read, a guest of it may use this storage"
        )
        doubts = {uid: (why,) for uid in shared}
    return foreign, doubts
