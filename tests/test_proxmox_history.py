"""proxmox past days off the rrd: a month to date on the first run.

the rrd rows are shaped like pve 9.3's month series (30-minute slots, a stopped guest's
slot has its sizes and no cpu), read off lab-pve 2026-12-19
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from clont.core.models import Period
from clont.demo import proxmox as demo
from clont.events.detectors import SpendForecastDetector
from clont.finops.onprem.config import InventoryConfig, OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.providers.onprem.history import Slots, rebuild
from clont.providers.onprem.inventory import Host, Pool, SiteInventory, Vm
from clont.providers.onprem.metrics import Usage
from clont.providers.onprem.provider import OnPremProvider

GIB = 1024**3
STEP = 1800
D1, D2, D3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)


def at(day: date, hour: float) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() + hour * 3600)


def node_rows(*days: date) -> list[dict]:
    # pve stamps a slot with its end: 00:30 is the day's first, 24:00 its last
    return [{"time": at(d, (h + 1) / 2), "maxcpu": 8, "cpu": 0.1, "memtotal": 64 * GIB}
            for d in days for h in range(48)] + [{"time": at(days[-1], 24.5)}]


def guest_rows(day: date, running: int, *, slots: int = 48, cpus: float = 2,
               ram_gib: int = 4, start: float = 0) -> list[dict]:
    """`slots` half-hours from `start`, the first `running` of them up"""
    out = []
    for i in range(slots):
        row = {"time": at(day, start + (i + 1) / 2), "maxcpu": cpus, "maxmem": ram_gib * GIB,
               "maxdisk": 32 * GIB, "disk": 0}
        if i < running:
            row.update(cpu=0.3, mem=GIB)
        out.append(row)
    return out


def vm(uid: str, **kw) -> Vm:
    base = {"uid": uid, "name": uid.replace("/", "-"), "host": "pve-1", "powered_on": True,
            "template": False, "vcpu": 2, "ram_gib": Decimal(4), "disk_gib": Decimal(32),
            "committed_gib": Decimal(32)}
    return Vm(**(base | kw))


def site(*vms: Vm, hosts=("pve-1", "pve-2")) -> SiteInventory:
    pool = Pool("lab", "cluster", None,
                tuple(Host(h, 8, 16, Decimal(64), True) for h in hosts), (), vms)
    return SiteInventory(pools=(pool,))


def one(built, day) -> dict[str, Vm]:
    return {v.uid: v for v in built.days[day].vms()}


# --- the slots -------------------------------------------------------------------------


def test_slots_keep_rows_with_data_by_the_utc_day_they_began():
    rows = [{"time": at(D1, 23.5), "maxcpu": 2},
            {"time": at(D2, 0), "maxcpu": 2},     # 23:30 to midnight, the day before's
            {"time": at(D2, 0.5), "maxcpu": 2},
            {"time": at(D2, 1)},                  # a gap, or before it existed
            {"time": at(D2, 1.5), "cpu": 0.1},    # no sizes is no slot
            "not a row", {"maxcpu": 2}]
    slots = Slots.of(rows)
    assert slots.first == D1 and slots.step == 1800
    assert {d: len(r) for d, r in slots.days.items()} == {D1: 2, D2: 1}


def test_an_unread_rrd_is_no_slots():
    assert Slots.of(None).first is None
    assert Slots.of({"errors": "x"}).days == {}


# --- the rebuild -----------------------------------------------------------------------


def test_a_guest_made_later_is_not_in_the_days_before():
    built = rebuild(site(vm("qemu/100")), {"pve-1": Slots.of(node_rows(D1, D2))},
                    {"qemu/100": Slots.of(guest_rows(D2, 48))}, [D1, D2])
    assert "qemu/100" not in one(built, D1)
    assert one(built, D2)["qemu/100"].powered_on


def test_a_reused_vmid_is_not_the_old_guest_on_the_days_before_it_was_made():
    # pve keeps a destroyed guest's rrd: 64 gib guest 100 ran on D1, a new 100 made on D3
    old = guest_rows(D1, 48, ram_gib=64) + guest_rows(D2, 48, ram_gib=64)
    made = datetime(D3.year, D3.month, D3.day, 9, tzinfo=UTC)
    built = rebuild(site(vm("qemu/100", created=made)),
                    {"pve-1": Slots.of(node_rows(D1, D2, D3))},
                    {"qemu/100": Slots.of(old + guest_rows(D3, 30))}, [D1, D2, D3])
    assert "qemu/100" not in one(built, D1) and "qemu/100" not in one(built, D2)
    assert one(built, D3)["qemu/100"].ram_gib == 4


def test_the_state_is_what_most_of_the_day_was():
    nodes = {"pve-1": Slots.of(node_rows(D1, D2, D3))}
    rows = guest_rows(D1, 48) + guest_rows(D2, 20) + guest_rows(D3, 24)
    built = rebuild(site(vm("qemu/100")), nodes, {"qemu/100": Slots.of(rows)}, [D1, D2, D3])
    assert [one(built, d)["qemu/100"].powered_on for d in (D1, D2, D3)] == [True, False, True]


def test_made_late_in_the_day_did_not_run_that_day():
    nodes = {"pve-1": Slots.of(node_rows(D1, D2))}
    # two running slots from 23:00: both of its own slots, two of the node's 48
    rows = guest_rows(D1, 2, slots=2, start=23) + guest_rows(D2, 48)
    built = rebuild(site(vm("qemu/100")), nodes, {"qemu/100": Slots.of(rows)}, [D1, D2])
    first = one(built, D1)["qemu/100"]
    assert not first.powered_on
    # it existed, so its disk is still held that day
    assert first.committed_gib == 32
    assert one(built, D2)["qemu/100"].powered_on


def test_a_resize_shows_the_old_size_on_the_old_days():
    nodes = {"pve-1": Slots.of(node_rows(D1, D2))}
    rows = guest_rows(D1, 48, cpus=2, ram_gib=4) + guest_rows(D2, 48, cpus=8, ram_gib=32)
    now = vm("qemu/100", vcpu=8, ram_gib=Decimal(32))
    built = rebuild(site(now), nodes, {"qemu/100": Slots.of(rows)}, [D1, D2])
    old, new = one(built, D1)["qemu/100"], one(built, D2)["qemu/100"]
    assert (old.vcpu, old.ram_gib) == (2, 4)
    assert (new.vcpu, new.ram_gib) == (8, 32)
    # the rrd keeps the boot disk only, so the disks are today's
    assert old.disk_gib == now.disk_gib


def test_an_lxc_keeps_its_cpu_rule():
    ct = vm("lxc/201", vcpu=8, cpu_unbounded=True)
    nodes = {"pve-1": Slots.of(node_rows(D1))}
    # an lxc with no limit reports every node cpu as maxcpu
    built = rebuild(site(ct), nodes, {"lxc/201": Slots.of(guest_rows(D1, 48, cpus=8))}, [D1])
    past = one(built, D1)["lxc/201"]
    assert past.cpu_unbounded and past.vcpu == 8


def test_a_template_never_ran():
    tmpl = vm("qemu/9000", template=True, powered_on=False)
    nodes = {"pve-1": Slots.of(node_rows(D1))}
    built = rebuild(site(tmpl), nodes, {"qemu/9000": Slots.of(guest_rows(D1, 48))}, [D1])
    assert not one(built, D1)["qemu/9000"].powered_on


def test_a_node_down_that_day_is_a_powered_off_host():
    nodes = {"pve-1": Slots.of(node_rows(D1, D2)),
             "pve-2": Slots.of(node_rows(D1) + node_rows(D3))}
    built = rebuild(site(vm("qemu/100")), nodes,
                    {"qemu/100": Slots.of(guest_rows(D1, 48) + guest_rows(D2, 48))}, [D1, D2])
    [pool] = built.days[D2].pools
    assert {h.name: h.powered_on for h in pool.hosts} == {"pve-1": True, "pve-2": False}


def test_a_node_not_joined_yet_is_left_out():
    nodes = {"pve-1": Slots.of(node_rows(D1, D2)), "pve-2": Slots.of(node_rows(D2))}
    built = rebuild(site(vm("qemu/100")), nodes,
                    {"qemu/100": Slots.of(guest_rows(D1, 48) + guest_rows(D2, 48))}, [D1, D2])
    assert [h.name for h in built.days[D1].pools[0].hosts] == ["pve-1"]
    assert len(built.days[D2].pools[0].hosts) == 2


def test_a_day_no_node_reaches_is_unreached_not_guessed():
    built = rebuild(site(vm("qemu/100")), {"pve-1": Slots.of(node_rows(D2))},
                    {"qemu/100": Slots.of(guest_rows(D2, 48))}, [D1, D2])
    assert list(built.days) == [D2]
    assert built.unreached == [D1]


def test_a_day_every_node_was_off_still_costs():
    guest = vm("qemu/100")
    built = rebuild(
        site(guest),
        {n: Slots.of(node_rows(D1, D3)) for n in ("pve-1", "pve-2")},
        {"qemu/100": Slots.of(guest_rows(D1, 48) + guest_rows(D3, 48))},
        [D1, D2, D3],
    )
    # the iron was there and paid for, its guests were down and kept their disks
    assert (sorted(built.days), built.unreached) == ([D1, D2, D3], [])
    assert [h.powered_on for p in built.days[D2].pools for h in p.hosts] == [False, False]
    off = one(built, D2)["qemu/100"]
    assert (off.powered_on, off.node_down, off.committed_gib) == (False, True, Decimal(32))


def test_a_guest_seen_before_with_no_slots_that_day_was_off():
    nodes = {"pve-1": Slots.of(node_rows(D1, D2, D3))}
    rows = guest_rows(D1, 48) + guest_rows(D3, 48)
    built = rebuild(site(vm("qemu/100")), nodes, {"qemu/100": Slots.of(rows)}, [D2])
    assert not one(built, D2)["qemu/100"].powered_on


def test_an_unread_guest_is_priced_as_today_and_named():
    built = rebuild(site(vm("qemu/100"), vm("qemu/101")), {"pve-1": Slots.of(node_rows(D1))},
                    {"qemu/100": Slots.of(guest_rows(D1, 48)), "qemu/101": None}, [D1])
    assert one(built, D1)["qemu/101"].powered_on
    assert built.unread == ["qemu-101"]


def test_usage_rides_only_on_the_guests_that_ran_that_day():
    row = Usage(vcpu=Decimal(1), ram_gib=Decimal(2), cpu_pct=Decimal(50),
                ram_pct=Decimal(50), samples=200)
    now = site(vm("qemu/100"), vm("qemu/101"))
    now.usage.update({"qemu/100": row, "qemu/101": row})
    rows = {"qemu/100": Slots.of(guest_rows(D1, 48)), "qemu/101": Slots.of(guest_rows(D1, 0))}
    built = rebuild(now, {"pve-1": Slots.of(node_rows(D1))}, rows, [D1])
    assert set(built.days[D1].usage) == {"qemu/100"}


# --- the provider and the collector, on the demo cluster ------------------------------


@pytest.fixture
def pve(monkeypatch):
    provider = demo.DemoProvider(demo.ALIAS, demo.config())
    provider.authenticate()
    sessions = []
    real = provider._session

    def counted():
        session = real()
        sessions.append(session)
        return session

    monkeypatch.setattr(provider, "_session", counted)
    provider.sessions = sessions
    return provider


def month(end: date | None = None) -> Period:
    end = end or datetime.now(UTC).date() - timedelta(days=1)
    return Period(start=end.replace(day=1), end=end)


def test_the_window_before_the_pass_is_priced_off_the_rrd(pve):
    period = month()
    records = OnPremCostCollector(pve).collect(period)
    days = sorted({r.period.end for r in records})
    assert days == [period.start + timedelta(days=i) for i in range(len(days))]
    assert days[-1] == period.end
    live = [r for r in records if r.period.end == period.end]
    past = [r for r in records if r.period.end != period.end]
    assert all(r.dimensions.get("source") == "rrd" for r in past)
    assert all("source" not in r.dimensions for r in live)


def test_every_day_bills_the_whole_pool(pve):
    records = OnPremCostCollector(pve).collect(month())
    totals: dict[date, Decimal] = {}
    for r in records:
        totals[r.period.end] = totals.get(r.period.end, Decimal(0)) + r.cost.amount
    # the card prices the iron, not the guests: a cent of rounding per line at most
    assert max(totals.values()) - min(totals.values()) <= Decimal("0.10")


def test_a_guest_stopped_weeks_ago_bills_its_disk_since():
    provider = demo.DemoProvider(demo.ALIAS, demo.config())
    provider.authenticate()
    end = datetime.now(UTC).date() - timedelta(days=1)
    period = Period(start=end - timedelta(days=28), end=end)
    rows = [r for r in OnPremCostCollector(provider).collect(period)
            if r.service == "vm" and r.resource.resource_id == "erp-legacy"]
    states = {r.period.end: r.dimensions["state"] for r in rows}
    # it stopped on this day at the clock's time now, so the day is either
    halted = end - timedelta(days=24)
    assert states[period.start] == "running"
    assert all(s == "stopped" for d, s in states.items() if d > halted)
    made = {r.period.end for r in OnPremCostCollector(provider).collect(period)
            if r.service == "vm" and r.resource.resource_id == "build-01"}
    assert min(made) == end - timedelta(days=8)


def test_the_forecast_counts_the_past_days(pve):
    period = month()
    events = SpendForecastDetector().detect(OnPremCostCollector(pve).collect(period))
    [forecast] = [e for e in events if "forecast" in e.key]
    assert f"MTD over {period.end.day}/" in forecast.message


def test_the_rrd_is_read_once_a_day(pve):
    collector = OnPremCostCollector(pve)
    collector.collect(month())
    reads = len(pve.sessions)
    collector.collect(month())
    collector.collect(month())
    # the pass is cached for its ttl, the past for the day
    assert len(pve.sessions) == reads
    assert all(m == "GET" for s in pve.sessions for m, _ in s.calls)


def test_backfill_off_prices_the_pass_day_only(pve):
    pve._config = pve._config.model_copy(update={"backfill": False})
    period = month()
    assert {r.period.end for r in OnPremCostCollector(pve).collect(period)} == {period.end}


def test_a_failed_read_keeps_the_pass_day(pve, monkeypatch, caplog):
    def broken(*_a, **_k):
        raise RuntimeError("rrdcached is down")

    monkeypatch.setattr(demo.DemoSession, "history", broken)
    period = month()
    with caplog.at_level(logging.WARNING):
        records = OnPremCostCollector(pve).collect(period)
    assert {r.period.end for r in records} == {period.end}
    assert "past days not read off the rrd" in caplog.text


def test_vsphere_has_no_past_to_read():
    site_ = OnPremSite(inventory=InventoryConfig(endpoint="vc", username="ro", password="x"),
                       rate_card={"hardware_amortization": 7300})
    assert OnPremProvider("vc", site_).history([D1]) is None
