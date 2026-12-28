"""what each vm and container costs a month, off the records one cycle made"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from clont.api.uplink import Batch
from clont.core.models import Cloud, CloudResource, Money, Period
from clont.demo import proxmox as pve_demo
from clont.demo import vsphere as vsphere_demo
from clont.finops.models import CostRecord
from clont.finops.onprem.config import OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.reporting.guests import guest_costs
from clont.reporting.summary import (
    REPORT_GUEST_LIMIT,
    TEXT_GUEST_LIMIT,
    SummaryFormat,
    render,
    summarize,
)

from tests.test_onprem_costs import CARD, HOSTS, POOL_MONTHLY, VMS, FakeProvider, site_inventory

TODAY = date(2026, 12, 28)


def record(service, amount="0.00", day=TODAY, alias="lab", name=None, **dims):
    resource = None
    if name:
        resource = CloudResource(
            cloud=Cloud.ONPREM, service=service, resource_id=name, region="lab", alias=alias
        )
    return CostRecord(
        cloud="onprem", service=service, period=Period(start=day, end=day), alias=alias,
        cost=Money(amount=Decimal(amount), currency="USD"), resource=resource,
        dimensions={"cluster": "lab", **dims},
    )


def vm(name, moref, monthly, **kwargs):
    dims = {"vcpu": "2", "ram_gib": "4", "disk_gib": "32", "state": "running"} | kwargs
    return record("vm", name=name, moref=moref, monthly=monthly, **dims)


def report(*records, fmt=SummaryFormat.REPORT):
    return render(summarize(Batch(costs=list(records)), accounts=["lab"]), fmt)


def test_a_small_guest_has_a_month_though_its_day_rounds_to_nothing():
    found = guest_costs([vm("dns", "lxc/200", "0.12"), vm("web", "qemu/100", "7.5")])
    assert [(g.name, g.number, g.amount) for g in found.guests] == [
        ("web", "vm 100", Decimal("7.5")),
        ("dns", "ct 200", Decimal("0.12")),
    ]


def test_its_backups_and_its_traffic_are_part_of_it():
    day = [TODAY - timedelta(days=1), TODAY]
    found = guest_costs([
        *(vm("web", "qemu/100", "10", day=d) for d in day),
        # 0.24 a day, 24/730 of a month each
        record("network", "0.18", day[0], name="web", moref="qemu/100"),
        record("network", "0.30", day[1], name="web", moref="qemu/100"),
        record("backup", "0.10", name="web", moref="qemu/100", monthly="3"),
        # yesterday's share is the same backup, not a second one
        record("backup", "0.10", day[0], name="web", moref="qemu/100", monthly="3"),
        record("backup", "0.01", name="main/host/pbs-etc", monthly="0.5"),
        record("headroom", "0.05", headroom_monthly="1.5"),
        record("headroom", "0.05", day[0], headroom_monthly="1.5"),
    ])
    (web,) = found.guests
    assert (web.backup, web.network) == (Decimal(3), Decimal("7.30"))
    assert web.amount == Decimal("20.30")
    assert (found.other_backups, found.free) == (Decimal("0.5"), Decimal("1.5"))
    assert found.total == Decimal("22.30")


def test_a_guest_is_what_it_was_in_the_last_pass_of_its_own_site():
    old = TODAY - timedelta(days=3)
    found = guest_costs([
        vm("grown", "qemu/1", "5", day=old, vcpu="2"),
        vm("grown", "qemu/1", "9", vcpu="4"),
        vm("deleted", "qemu/2", "5", day=old),
        # another site's pass ended earlier
        vm("far", "qemu/1", "3", day=old, alias="dc2"),
    ])
    assert [(g.name, g.account, g.vcpu) for g in found.guests] == [
        ("grown", "lab", 4), ("far", "dc2", 2),
    ]


def test_one_overcommitted_pool_leaves_the_next_ones_free_capacity_alone():
    records = [
        vm("web", "qemu/1", "49"), record("headroom", headroom_monthly="-40"),
        vm("dns", "qemu/2", "3", cluster="far"),
        record("headroom", cluster="far", headroom_monthly="6"),
    ]
    found = guest_costs(records)
    assert (found.free, found.over, found.total) == (6, 40, 18)
    text = report(*records)
    assert "$6.00   free capacity" in text and "-$40.00   overcommit" in text
    assert "$18.00   all together" in text


@pytest.mark.parametrize("guests", [1, 6, 20])
def test_the_list_adds_up_to_the_card_however_much_is_reserved(guests):
    # 4 vcpu and 8 gib each, on 8 cores and 64 gib
    base = VMS["vim.VirtualMachine:vm-10"]
    names = [f"vim.VirtualMachine:vm-{n}" for n in range(guests)]
    hosts = {key: host | {"vm": names} for key, host in HOSTS.items()}
    site = site_inventory(hosts=hosts, vms={n: base | {"name": n[-5:]} for n in names})
    records = OnPremCostCollector(
        FakeProvider(OnPremSite.model_validate(CARD), site)
    ).collect(Period(start=TODAY, end=TODAY))
    found = guest_costs(records)
    assert len(found.guests) == guests
    assert found.total == pytest.approx(Decimal(POOL_MONTHLY), rel=Decimal("0.0001"))
    assert bool(found.over) is (guests > 1) and bool(found.free) is (guests == 1)
    assert "$7,300.00   all together" in report(*records)


def test_aws_and_records_without_a_guest_make_no_guests():
    ec2 = CostRecord(
        cloud="aws", service="vm", period=Period(start=TODAY, end=TODAY),
        cost=Money(amount=Decimal(5), currency="USD"), alias="prod",
    )
    bare = CostRecord(
        cloud="onprem", service="vm", period=Period(start=TODAY, end=TODAY),
        cost=Money(amount=Decimal(5), currency="USD"), alias="lab",
    )
    assert guest_costs([ec2, bare]).guests == []
    assert "COSTS A MONTH" not in report(ec2)
    assert "a month:" not in report(ec2, fmt=SummaryFormat.TEXT)


def test_the_report_has_a_line_a_guest():
    text = report(
        vm("web-01", "qemu/100", "61.2"),
        vm("dns", "lxc/200", "0.4", billed_vcpu="0.04", ram_gib="0.5", disk_gib="4.2"),
        vm("old", "qemu/9000", "1.1", state="stopped", ram_gib="16", disk_gib="1200"),
        vm("cache", "lxc/201", "0.3", billed_vcpu="1.65209"),
        record("headroom", headroom_monthly="12"),
    )
    part = text.split("COSTS A MONTH")[1].split("TOP SPEND")[0]
    assert [line.split() for line in part.splitlines() if "$" in line] == [
        "$61.20 vm 100 web-01 2 vcpu, 4 GiB ram, 32 GiB disk".split(),
        "$1.10 vm 9000 old 2 vcpu, 16 GiB ram, 1,200 GiB disk, stopped".split(),
        # next to no cpu isn't a size
        "$0.40 ct 200 dns 0.5 GiB ram, 4 GiB disk".split(),
        "$0.30 ct 201 cache 1.7 vcpu, 4 GiB ram, 32 GiB disk".split(),
        "$12.00 free capacity, paid for all the same".split(),
        "$75.00 all together".split(),
    ]


def test_markdown_has_the_same_guests_in_a_table():
    records = [
        vm("web|01", "qemu/100", "49"), vm("dns", "vm-7", "3", cluster="far"),
        record("headroom", headroom_monthly="-40"),
        record("headroom", cluster="far", headroom_monthly="6"),
    ]
    part = report(*records, fmt=SummaryFormat.MARKDOWN).split("costs a month\n\n")[1]
    assert part.split("\n\n")[0].splitlines() == [
        "| Monthly | Guest | Cluster | Size |",
        "| ---: | --- | --- | --- |",
        "| $49.00 | vm 100 web\\|01 | lab | 2 vcpu, 4 GiB ram, 32 GiB disk |",
        "| $3.00 | dns | far | 2 vcpu, 4 GiB ram, 32 GiB disk |",
        "| $6.00 | free capacity, paid for all the same | | |",
        "| -$40.00 | overcommit, the guests reserve more than there is | | |",
        "| **$18.00** | **all together** | | |",
    ]
    many = [vm(f"g{n:03}", f"qemu/{n}", "2") for n in range(REPORT_GUEST_LIMIT + 3)]
    assert "| $6.00 | 3 more, all of them in --summary x.json | | |" in report(
        *many, fmt=SummaryFormat.MARKDOWN
    )
    assert "costs a month" not in report(fmt=SummaryFormat.MARKDOWN)


def test_two_clusters_of_one_name_are_told_apart_by_the_site():
    # a standalone node is called `pve` unless someone named it
    text = report(
        vm("web", "qemu/101", "5", alias="home", cluster="pve"),
        vm("web", "qemu/101", "5", alias="office", cluster="pve"),
    )
    assert "[home/pve]" in text and "[office/pve]" in text


def test_a_guest_names_its_cluster_only_when_there_are_several():
    one, two = vm("web", "vm-7", "5"), vm("web", "vm-7", "4", alias="dc2", cluster="far")
    assert "[lab]" not in report(one)
    text = report(one, two)
    assert "[lab]" in text and "[far]" in text
    # a vsphere moref tells nobody anything
    assert "vm-7" not in text


@pytest.mark.parametrize(
    ("fmt", "limit"), [("report", REPORT_GUEST_LIMIT), ("text", TEXT_GUEST_LIMIT)]
)
def test_a_long_list_is_cut_with_the_rest_summed(fmt, limit):
    records = [vm(f"g{n:03}", f"qemu/{n}", "2") for n in range(limit + 3)]
    text = report(*records, fmt=SummaryFormat(fmt))
    assert f"g{limit - 1:03}" in text and f"g{limit:03}" not in text
    assert "$6.00   3 more" in text
    data = json.loads(report(*records, fmt=SummaryFormat.JSON))
    assert len(data["guest_costs"]["guests"]) == limit + 3


@pytest.mark.parametrize("demo", [pve_demo, vsphere_demo], ids=["proxmox", "vsphere"])
def test_the_demo_guests_and_the_rest_are_the_whole_card(demo):
    provider = demo.DemoProvider(demo.ALIAS, demo.config())
    provider.authenticate()
    end = date.today()
    records = OnPremCostCollector(provider).collect(Period(start=end - timedelta(days=2), end=end))
    found = guest_costs(records)
    site = provider.inventory()
    assert len(found.guests) == sum(len(pool.vms) for pool in site.pools)
    cards = {
        r.dimensions["cluster"]: Decimal(r.dimensions["pool_monthly"])
        for r in records if r.service == "headroom"
    }
    assert found.total == pytest.approx(sum(cards.values()), rel=Decimal("0.0001"))
