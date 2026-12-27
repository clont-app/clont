"""backups on a proxmox backup server: what each guest keeps there, and its share of what
the box costs.

the split is by logical size (see `providers/onprem/pbs.py`): a datastore's share of the
card is its share of the server's capacity; its used part goes over its groups by their
logical size, and its free part is its own `headroom` line, the way a pool's is. so a
day's backup records add up to the card, whatever dedup does. a past day is split by the
snapshots taken by its end that are still there: pruned ones are gone from the server
and from the split with them.

a group whose guest is gone, from this site and every peer clont reads, is an
`orphan-backup` once its newest snapshot is old enough. a vmid pve handed to a new guest
after the old one's last backup is one too: the backups' notes name the old guest.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from clont.providers.onprem.inventory import Vm
from clont.providers.onprem.pbs import BackupGroup, BackupSite, BackupStore


@dataclass(frozen=True, slots=True)
class StoreSplit:
    store: BackupStore
    monthly: Decimal
    used_monthly: Decimal
    free_monthly: Decimal
    logical_gib: Decimal
    # group key -> its monthly share
    groups: dict[str, Decimal]


def end_of(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(), tzinfo=UTC)


def split(site: BackupSite, monthly: Decimal, until: datetime | None = None) -> list[StoreSplit]:
    """the card over the stores by capacity, each store's used part over its groups by
    logical size. a store with nothing in it is all free"""
    stores = list(site.stores)
    if not stores:
        return []
    capacity = sum((s.total_gib for s in stores), Decimal(0))
    out: list[StoreSplit] = []
    for store in stores:
        share = (
            monthly * store.total_gib / capacity if capacity > 0 else monthly / len(stores)
        )
        logical = store.logical_gib(until)
        used = (
            min(store.used_gib / store.total_gib, Decimal(1)) if store.total_gib > 0 else Decimal(0)
        )
        used_monthly = share * used if logical > 0 else Decimal(0)
        out.append(
            StoreSplit(
                store=store,
                monthly=share,
                used_monthly=used_monthly,
                free_monthly=share - used_monthly,
                logical_gib=logical,
                groups={
                    g.key: used_monthly * g.logical_gib(until) / logical
                    for g in store.groups
                    if logical > 0 and g.kept(until)
                },
            )
        )
    return out


def mine(
    group: BackupGroup, namespaces: list[str], elsewhere: tuple[tuple[str, str, bool], ...] = ()
) -> bool:
    """the groups this site answers for: those in its namespaces, or with none named every
    one no other site has named. `elsewhere` is `BackupSite.elsewhere`"""
    if namespaces:
        return group.ns in namespaces
    return not _named(group, elsewhere)


def unpaid(
    group: BackupGroup, namespaces: list[str], elsewhere: tuple[tuple[str, str, bool], ...]
) -> bool:
    """another site's group that one has no card for, so its share is billed here, on nobody"""
    named = _named(group, elsewhere)
    return not namespaces and bool(named) and not any(named)


def _named(
    group: BackupGroup, elsewhere: tuple[tuple[str, str, bool], ...]
) -> list[bool]:
    return [
        card for store, ns, card in elsewhere if ns == group.ns and store in ("", group.store)
    ]


def guest_backups(site: BackupSite, namespaces: list[str]) -> dict[str, list[BackupGroup]]:
    """guest uid -> its groups, over every store"""
    out: dict[str, list[BackupGroup]] = {}
    for group in site.groups():
        uid = group.guest_uid
        if uid and mine(group, namespaces, site.elsewhere):
            out.setdefault(uid, []).append(group)
    return out


@dataclass(frozen=True, slots=True)
class Gone:
    group: BackupGroup
    # the guest that has the vmid now, when the vmid was reused
    reused_by: Vm | None
    age_days: int


def gone(
    site: BackupSite,
    vms: dict[str, Vm],
    peer_uids: set[str],
    namespaces: list[str],
    now: datetime,
    min_days: int,
) -> list[Gone]:
    """the guest groups no guest here or at a peer has, or whose vmid went to a new guest
    after their newest backup. only once that newest backup is `min_days` old, and never
    off an earlier read of a store that can't be listed now"""
    out: list[Gone] = []
    for group in site.groups():
        uid, newest = group.guest_uid, group.newest
        if uid is None or newest is None or not mine(group, namespaces, site.elsewhere):
            continue
        if group.store in site.blind:
            continue
        age = (now - newest.time).days
        if age < min_days:
            continue
        vm = vms.get(uid)
        if vm is None:
            if uid not in peer_uids:
                out.append(Gone(group, None, age))
            continue
        # the notes name the guest backed up, vzdump's default; a rename keeps the vmid
        # and is caught by the create time: a renamed guest was made before its backups
        named = newest.comment.strip()
        if named and named != vm.name and vm.created is not None and vm.created > newest.time:
            out.append(Gone(group, vm, age))
    return out
