"""proxmox network metering: each guest's traffic a day off its rrd, priced only on ask"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from clont.core.models import Period
from clont.demo import proxmox as demo
from clont.finops.onprem.config import NetworkConfig, OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.providers.onprem.history import Slots, rebuild, traffic
from clont.providers.onprem.inventory import Host, Pool, SiteInventory, Vm

GIB = Decimal(1024**3)
D1, D2 = date(2026, 12, 1), date(2026, 12, 2)


def at(day: date, hour: float) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() + hour * 3600)


def rows(day: date, *, netin=1000.0, netout=250.0, running=48, slots=48) -> list[dict]:
    out = []
    for i in range(slots):
        # stamped with the slot's end, as pve does
        row = {"time": at(day, (i + 1) / 2), "maxcpu": 2, "maxmem": 4 * 1024**3}
        if i < running:
            row.update(cpu=0.1, mem=1024**3, netin=netin, netout=netout)
        out.append(row)
    return out


def test_a_day_is_the_rates_times_the_slot():
    got = traffic({"qemu/100": Slots.of(rows(D1))}, [D1])
    moved = got[D1]["qemu/100"]
    assert moved.in_gib == Decimal(1000) * 1800 * 48 / GIB
    assert moved.out_gib == Decimal(250) * 1800 * 48 / GIB


def test_a_slot_with_the_guest_off_moved_nothing():
    got = traffic({"qemu/100": Slots.of(rows(D1, running=12))}, [D1])
    assert got[D1]["qemu/100"].in_gib == Decimal(1000) * 1800 * 12 / GIB


def test_a_day_the_rrd_has_nothing_of_is_not_metered():
    got = traffic({"qemu/100": Slots.of(rows(D1)), "qemu/101": None}, [D1, D2])
    assert set(got) == {D1}
    assert set(got[D1]) == {"qemu/100"}


def test_the_slot_length_is_read_off_the_rrd():
    ten = [{**row, "time": at(D1, (i + 1) / 6)}
           for i, row in enumerate(rows(D1, slots=144, running=144))]
    slots = Slots.of(ten)
    assert slots.step == 600
    assert traffic({"q": slots}, [D1])[D1]["q"].in_gib == Decimal(1000) * 600 * 144 / GIB


def test_the_slot_ending_at_midnight_is_the_day_before():
    data = rows(D1, slots=48, running=48)
    assert data[-1]["time"] == at(D2, 0)
    got = traffic({"q": Slots.of(data)}, [D1, D2])
    assert set(got) == {D1}
    assert got[D1]["q"].in_gib == Decimal(1000) * 1800 * 48 / GIB


def test_every_slot_pve_answered_is_over_and_metered():
    data = rows(D1, slots=4, running=4)
    slots = Slots.of(data)
    # read 10 minutes after the fourth slot ended: all four are in
    assert traffic({"q": slots}, [D1], data[3]["time"] + 600)[D1]["q"].in_gib == (
        Decimal(1000) * 1800 * 4 / GIB
    )
    # a row stamped later than the read is a skewed clock, not metered
    assert traffic({"q": slots}, [D1], data[2]["time"])[D1]["q"].in_gib == (
        Decimal(1000) * 1800 * 3 / GIB
    )


def test_one_slot_has_no_length_and_no_traffic():
    assert traffic({"q": Slots.of(rows(D1, slots=1, running=1))}, [D1]) == {}


def test_a_negative_or_missing_rate_counts_zero():
    data = rows(D1)
    data[0]["netin"] = -5.0
    del data[1]["netout"]
    got = traffic({"q": Slots.of(data)}, [D1])[D1]["q"]
    assert got.in_gib == Decimal(1000) * 1800 * 47 / GIB
    assert got.out_gib == Decimal(250) * 1800 * 47 / GIB


def test_rebuild_meters_every_day_asked():
    vm = Vm(uid="qemu/100", name="web", host="pve-1", powered_on=True, template=False, vcpu=2,
            ram_gib=Decimal(4), disk_gib=Decimal(32), committed_gib=Decimal(32))
    site = SiteInventory(pools=(Pool("lab", "cluster", None,
                                     (Host("pve-1", 8, 16, Decimal(64), True),), (), (vm,)),))
    node = [{"time": at(d, (h + 1) / 2), "maxcpu": 8, "cpu": 0.1}
            for d in (D1, D2) for h in range(48)]
    built = rebuild(site, {"pve-1": Slots.of(node)},
                    {"qemu/100": Slots.of(rows(D1) + rows(D2, netin=10.0))}, [D1, D2])
    assert built.traffic[D2]["qemu/100"].in_gib == Decimal(10) * 1800 * 48 / GIB


# --- config ---


def test_prices_default_to_nothing():
    net = OnPremSite(rate_card={"hardware_amortization": 1}).network
    assert net.meter and not net.priced


def test_a_negative_price_is_refused():
    with pytest.raises(ValidationError):
        NetworkConfig(price_out_gib=-1)


def test_one_price_is_enough():
    assert NetworkConfig(price_out_gib="0.02").priced


# --- the collector, on the demo cluster ---


def provider(**network):
    config = demo.config()
    if network:
        config = config.model_copy(update={"network": NetworkConfig(**network)})
    out = demo.DemoProvider(demo.ALIAS, config)
    out.authenticate()
    return out


def window() -> Period:
    end = datetime.now(UTC).date() - timedelta(days=1)
    return Period(start=end - timedelta(days=3), end=end)


def vm_records(records):
    return [r for r in records if r.service == "vm"]


def test_every_day_has_each_guests_traffic_the_pass_day_too():
    period = window()
    records = OnPremCostCollector(provider()).collect(period)
    web = [r for r in vm_records(records) if r.resource.resource_id == "web-01"]
    assert {r.period.end for r in web} == {period.start + timedelta(days=i) for i in range(4)}
    for r in web:
        # the demo writes 10 kB/s to 1 MB/s each way, all day
        assert 0.5 < float(r.dimensions["net_in_gib"]) < 90, r.dimensions
        assert float(r.dimensions["net_out_gib"]) > 0
    assert not [r for r in records if r.service == "network"]


def test_a_stopped_guest_moved_nothing():
    records = OnPremCostCollector(provider()).collect(window())
    erp = [r for r in vm_records(records) if r.resource.resource_id == "erp-legacy"]
    assert erp and all(r.dimensions["net_in_gib"] == "0" for r in erp)


def test_a_price_makes_a_network_line_per_guest_a_day():
    period = window()
    records = OnPremCostCollector(provider(price_out_gib="0.05", price_in_gib="0.01")).collect(
        period
    )
    net = [r for r in records if r.service == "network"]
    assert net
    vms = {(r.resource.resource_id, r.period.end): r for r in vm_records(records)}
    for r in net:
        d = r.dimensions
        twin = vms[(r.resource.resource_id, r.period.end)]
        assert d["net_out_gib"] == twin.dimensions["net_out_gib"]
        want = Decimal(d["net_in_gib"]) * Decimal("0.01") + Decimal(d["net_out_gib"]) * Decimal(
            "0.05"
        )
        assert abs(r.cost.amount - want) <= Decimal("0.01")
        assert d["price_out_gib"] == "0.05"
        assert r.resource.tags == twin.resource.tags
        assert r.resource.place == twin.resource.place
    assert not [r for r in net if r.resource.resource_id == "erp-legacy"]


def test_the_network_line_is_on_top_of_the_card():
    period = window()
    plain = OnPremCostCollector(provider()).collect(period)
    priced = OnPremCostCollector(provider(price_out_gib="0.05")).collect(period)
    base = sum(r.cost.amount for r in plain)
    net = sum(r.cost.amount for r in priced if r.service == "network")
    assert net > 0
    assert sum(r.cost.amount for r in priced) == base + net


def test_meter_off_reads_no_traffic():
    records = OnPremCostCollector(provider(meter=False)).collect(window())
    assert all("net_in_gib" not in r.dimensions for r in records)


def test_backfill_off_still_meters_the_pass_day():
    pve = provider()
    pve._config = pve._config.model_copy(update={"backfill": False})
    period = window()
    records = OnPremCostCollector(pve).collect(period)
    assert {r.period.end for r in records} == {period.end}
    assert any("net_in_gib" in r.dimensions for r in vm_records(records))


def test_both_off_reads_no_rrd():
    pve = provider(meter=False)
    pve._config = pve._config.model_copy(update={"backfill": False})
    assert pve.history([date.today()]) is None


def test_a_one_day_window_meters_that_day():
    end = datetime.now(UTC).date() - timedelta(days=1)
    records = OnPremCostCollector(provider()).collect(Period(start=end, end=end))
    assert {r.period.end for r in records} == {end}
    assert any("net_in_gib" in r.dimensions for r in vm_records(records))
