"""past days off proxmox's rrd: which nodes and guests there were, what ran, how big.

pvestatd writes a slot for every guest each interval, running or not: a stopped guest's
slot holds its max sizes and no cpu. a node's slot is there while the node is up. so a
past day is today's pool with each member set the way most of that day's slots show it,
and the members left out that the rrd had not met yet.

the rrd keeps a guest's boot disk and its cpu count, never its other disks or what bounds
an lxc, so disks, an lxc's cpu rule, tags and the card are today's. a guest deleted since
is in no list any more and is not in a past day either, its share stays in headroom

the same slots meter each guest's traffic: `netin`/`netout` are bytes a second over the
slot, so a day is their sum times the slot's length. pve counts every byte on the
guest's nics, traffic to its neighbours on the same bridge too, so this is a meter of
what it moved and not an internet egress bill

a row's `time` is when its slot ends (perl's `RRDs::fetch` hands back start + step), and
pve answers only slots that are over: a burst at 01:00:10 is in the 01:01:00 row, and a
read at 01:00:40 has no row for it yet. so the slot ending at midnight is the day before's
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal

from clont.providers.onprem.inventory import (
    BYTES_PER_GIB,
    Host,
    Pool,
    SiteInventory,
    Vm,
)


@dataclass(frozen=True, slots=True)
class Slots:
    """one node's or guest's rrd, the slots that carry data, by utc day"""

    first: date | None = None
    days: dict[date, tuple[dict, ...]] = field(default_factory=dict)
    # seconds a slot covers, the most common gap between two. none with under two slots
    step: float | None = None

    @classmethod
    def of(cls, rows: object) -> Slots:
        kept = [
            row for row in (rows if isinstance(rows, list) else ())
            if isinstance(row, dict) and isinstance(row.get("time"), int | float)
            # one from before the guest existed, or a gap, is time alone
            and len(row) > 1 and row.get("maxcpu") is not None
        ]
        step = _step([float(r["time"]) for r in kept])
        by_day: dict[date, list[dict]] = {}
        for row in kept:
            # stamped with its end, so it is the day its slot began
            day = datetime.fromtimestamp(row["time"] - (step or 1), UTC).date()
            by_day.setdefault(day, []).append(row)
        days = {d: tuple(sorted(r, key=lambda x: x["time"])) for d, r in by_day.items()}
        return cls(first=min(days) if days else None, days=days, step=step)


@dataclass(frozen=True, slots=True)
class Traffic:
    """what a guest's nics moved in one day"""

    in_gib: Decimal
    out_gib: Decimal


@dataclass(slots=True)
class Rebuilt:
    """the days put back, and what could not be"""

    days: dict[date, SiteInventory] = field(default_factory=dict)
    # before any node's rrd reaches: no record, not a guess
    unreached: list[date] = field(default_factory=list)
    # guests whose rrd didn't come back: priced as they are today on every day
    unread: list[str] = field(default_factory=list)
    # day -> guest uid -> its traffic, for every day asked about the guest's rrd covers
    traffic: dict[date, dict[str, Traffic]] = field(default_factory=dict)


def rebuild(
    site: SiteInventory,
    nodes: dict[str, Slots | None],
    guests: dict[str, Slots | None],
    days: list[date],
    now: float | None = None,
) -> Rebuilt:
    """each of `days` as a site, off the rrd slots. `None` is an rrd that wasn't read,
    `now` when the slots were read, nothing later is metered"""
    out = Rebuilt(
        unread=sorted(vm.name for vm in site.vms() if guests.get(vm.uid) is None),
        traffic=traffic(guests, days, now),
    )
    first = min((s.first for s in nodes.values() if s is not None and s.first), default=None)
    for day in sorted(days):
        # a day every node was off is a day all the same: the iron was there and costs
        if first is None or day < first:
            out.unreached.append(day)
            continue
        pools = tuple(p for p in (_pool(p, nodes, guests, day) for p in site.pools) if p)
        if not pools:
            out.unreached.append(day)
            continue
        ran = {vm.uid for pool in pools for vm in pool.vms if vm.running}
        built = SiteInventory(pools=pools, datastores=site.datastores)
        # the trailing window's measurement, for the guests that ran that day
        built.usage.update({uid: row for uid, row in site.usage.items() if uid in ran})
        out.days[day] = built
    return out


def _pool(
    pool: Pool, nodes: dict[str, Slots | None], guests: dict[str, Slots | None], day: date
) -> Pool | None:
    hosts = tuple(h for h in (_host(h, nodes.get(h.name), day) for h in pool.hosts) if h)
    if not hosts:
        return None
    # a node reports every slot it is up, so the day's length in slots is the longest
    # node's: a guest made at 23:00 has two slots, both running, and did not run that day
    length = max((len(s.days.get(day, ())) for s in map(nodes.get, (h.name for h in hosts))
                  if s is not None), default=0)
    vms = tuple(v for v in (_vm(v, guests.get(v.uid), day, length) for v in pool.vms) if v)
    return replace(pool, hosts=hosts, vms=vms)


def _host(host: Host, slots: Slots | None, day: date) -> Host | None:
    if slots is None:
        # not read (the node is down now): as today
        return host
    if slots.first is None or day < slots.first:
        # not in the cluster yet
        return None
    return replace(host, powered_on=day in slots.days)


def _vm(vm: Vm, slots: Slots | None, day: date, length: int = 0) -> Vm | None:
    if slots is None:
        return vm
    if slots.first is None or day < slots.first:
        # made after that day
        return None
    if vm.created is not None and day < vm.created.astimezone(UTC).date():
        # pve keeps a destroyed guest's rrd, a new guest on its vmid starts with its rows
        return None
    rows = slots.days.get(day)
    if not rows:
        # it was there before and the rrd has nothing that day: its node was down
        return replace(vm, powered_on=False, node_down=True)
    ran = sum(1 for r in rows if r.get("cpu") is not None)
    last = rows[-1]
    changes: dict[str, object] = {
        # the state most of the day was in, a guest up for an hour was not up that day
        "powered_on": not vm.template and 2 * ran >= max(len(rows), length),
        # its node may be down now, that day it was up
        "node_down": False,
    }
    ram = last.get("maxmem")
    if isinstance(ram, int | float) and ram > 0:
        changes["ram_gib"] = Decimal(str(ram)) / BYTES_PER_GIB
    cpus = last.get("maxcpu")
    if vm.uid.startswith("qemu/") and isinstance(cpus, int | float) and cpus >= 1:
        changes["vcpu"] = int(cpus)
    return replace(vm, **changes)


def traffic(
    guests: dict[str, Slots | None], days: list[date], now: float | None = None
) -> dict[date, dict[str, Traffic]]:
    """each guest's bytes in and out a day: the slots' rates times the slot length. a slot
    with no rate (the guest was off) moved nothing. pve answers only slots that are over,
    a row stamped after `now` would be a clock skew and is left out"""
    out: dict[date, dict[str, Traffic]] = {}
    for uid, slots in guests.items():
        if slots is None or slots.step is None:
            continue
        step = Decimal(str(slots.step))
        for day in days:
            rows = tuple(
                r for r in slots.days.get(day, ()) if now is None or r["time"] <= now
            )
            if not rows:
                continue
            moved = Traffic(
                in_gib=_bytes(rows, "netin") * step / BYTES_PER_GIB,
                out_gib=_bytes(rows, "netout") * step / BYTES_PER_GIB,
            )
            out.setdefault(day, {})[uid] = moved
    return out


def _bytes(rows: tuple[dict, ...], key: str) -> Decimal:
    return sum(
        (Decimal(str(r[key])) for r in rows if isinstance(r.get(key), int | float) and r[key] > 0),
        Decimal(0),
    )


def _step(times: list[float]) -> float | None:
    gaps = sorted(b - a for a, b in zip(sorted(times), sorted(times)[1:], strict=False) if b > a)
    return gaps[len(gaps) // 2] if gaps else None
