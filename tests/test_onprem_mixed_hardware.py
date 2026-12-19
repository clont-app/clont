"""mixed hardware in one cluster: each node priced on its own card, vms at their node's rate"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from clont.core.errors import ConfigError
from clont.core.models import Cloud, Period
from clont.finops.base import FinOpsTuning
from clont.finops.onprem import subscription
from clont.finops.onprem.config import OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.rates import allocate, node_rates
from clont.finops.onprem.waste import pool_findings, usage_findings
from clont.providers.onprem.inventory import (
    Datastore,
    Host,
    Pool,
    SiteInventory,
    Subscription,
    Vm,
)
from clont.providers.onprem.metrics import Usage

H = 730
W = {"cpu": 0.5, "ram": 0.3, "storage": 0.2}
DAY = date(2026, 12, 19)
DAY_SHARE = Decimal(24) / Decimal(730)


def node(vcpu, ram, card=None):
    out = {"rate_card": card or {}}
    if vcpu is not None:
        out["capacity"] = {"vcpu": vcpu, "ram_gib": ram}
    return out


def vm_row(name, node_name, vcpu, ram, disk=0):
    row = {"name": name, "provisioned": {"vcpu": vcpu, "ram_gib": ram, "disk_gib": disk}}
    if node_name is not None:
        row["node"] = node_name
    return row


def mixed(shared=None, nodes=None, vms=None):
    """a new 64-core node and an old 16-core one, same price each"""
    return {
        "hours_per_month": H,
        "weights": W,
        "rate_card": shared if shared is not None else {},
        "capacity": {"vcpu": 80, "ram_gib": 640, "storage_gib": 1000},
        "nodes": nodes
        if nodes is not None
        else {
            "new": node(64, 512, {"hardware_amortization": 1000}),
            "old": node(16, 128, {"hardware_amortization": 1000}),
        },
        "vms": vms if vms is not None else [vm_row("a", "new", 4, 16), vm_row("b", "old", 4, 16)],
    }


def test_the_same_vm_costs_more_on_the_old_node():
    got = allocate(mixed())
    new = 4 * 1000 * 0.5 / 64 + 16 * 1000 * 0.3 / 512
    old = 4 * 1000 * 0.5 / 16 + 16 * 1000 * 0.3 / 128
    assert got["vms"]["a"]["provisioned"] == pytest.approx(new)
    assert got["vms"]["b"]["provisioned"] == pytest.approx(old)
    assert got["pool_monthly"] == pytest.approx(2000)
    assert got["nodes"]["old"]["rates"]["vcpu_hour"] == pytest.approx(1000 * 0.5 / (16 * H))


def test_a_full_cluster_bills_exactly_the_pool():
    vms = [vm_row("a", "new", 64, 512, 600), vm_row("b", "old", 16, 128, 400)]
    got = allocate(mixed(shared={"rack_and_network": 300}, vms=vms))
    assert got["total_provisioned"] == pytest.approx(2300)
    assert got["headroom"] == pytest.approx(0, abs=1e-9)


def test_the_shared_card_spreads_over_every_core():
    got = allocate(mixed(shared={"rack_and_network": 800}))
    shared_cpu = 800 * 0.5 / (80 * H)
    assert got["shared_rates"]["vcpu_hour"] == pytest.approx(shared_cpu)
    assert got["nodes"]["new"]["rates"]["vcpu_hour"] == pytest.approx(
        shared_cpu + 1000 * 0.5 / (64 * H)
    )
    # storage is the cluster's, every card's share of it over every GiB
    assert got["rates"]["storage_gib_month"] == pytest.approx(2800 * 0.2 / 1000)
    assert got["nodes"]["old"]["rates"]["storage_gib_month"] == got["rates"]["storage_gib_month"]


def test_a_node_with_no_card_pays_the_shared_part_alone():
    nodes = {"new": node(64, 512, {"hardware_amortization": 1000}), "old": node(16, 128)}
    got = allocate(mixed(shared={"rack_and_network": 800}, nodes=nodes))
    assert got["nodes"]["old"]["rates"]["vcpu_hour"] == pytest.approx(800 * 0.5 / (80 * H))
    assert got["nodes"]["old"]["monthly"] == 0


def test_a_vm_on_no_known_node_pays_the_shared_part():
    vms = [vm_row("x", "gone", 2, 8), vm_row("y", None, 2, 8)]
    got = allocate(mixed(shared={"rack_and_network": 800}, vms=vms))
    want = 2 * 800 * 0.5 / 80 + 8 * 800 * 0.3 / 640
    assert got["vms"]["x"]["provisioned"] == pytest.approx(want)
    assert got["vms"]["y"]["provisioned"] == pytest.approx(want)


def test_a_card_with_no_iron_is_paid_by_the_shared_part():
    nodes = {
        "new": node(64, 512, {"hardware_amortization": 1000}),
        "old": node(16, 128, {"hardware_amortization": 1000}),
        "dead": node(None, None, {"hardware_amortization": 400}),
    }
    got = allocate(mixed(shared={"rack_and_network": 400}, nodes=nodes))
    assert got["folded"] == ["dead"]
    assert got["pool_monthly"] == pytest.approx(2800)
    assert got["shared_monthly"] == pytest.approx(800)
    assert "dead" not in got["nodes"]


def test_no_nodes_is_the_single_rate_pool_to_the_digit():
    plain = {**mixed(shared={"hardware_amortization": 2000}), "nodes": None}
    plain["vms"] = [{k: v for k, v in row.items() if k != "node"} for row in plain["vms"]]
    single = allocate(plain)
    blank_nodes = {"new": node(64, 512), "old": node(16, 128)}
    blank = allocate(mixed(shared={"hardware_amortization": 2000}, nodes=blank_nodes))
    assert "nodes" not in single
    for name in ("a", "b"):
        want = single["vms"][name]["provisioned"]
        assert blank["vms"][name]["provisioned"] == pytest.approx(want)
    assert blank["rates"] == single["rates"]


def test_the_shared_card_may_be_empty_but_not_the_pool():
    assert allocate(mixed(shared={}))["pool_monthly"] == pytest.approx(2000)
    with pytest.raises(ConfigError, match="totals 0"):
        allocate(mixed(shared={}, nodes={"new": node(64, 512), "old": node(16, 128)}))


def test_each_node_reports_its_own_overcommit():
    vms = [vm_row("a", "old", 24, 64), vm_row("b", "new", 8, 64)]
    got = allocate(mixed(vms=vms))
    assert got["nodes"]["old"]["overcommit"]["vcpu"] == pytest.approx(1.5)
    assert got["nodes"]["new"]["overcommit"]["vcpu"] == pytest.approx(0.125)
    assert got["overcommit"]["vcpu"] == pytest.approx(32 / 80)


def test_node_rates_falls_back_the_way_the_bill_does():
    got = allocate(mixed(shared={"rack_and_network": 80}))
    assert node_rates(got, "old")[0] == got["nodes"]["old"]["rates"]
    assert node_rates(got, "gone")[0] == got["shared_rates"]
    plain = allocate({**mixed(shared={"rack_and_network": 80}), "nodes": None})
    assert node_rates(plain, "old") == (plain["rates"], plain["overcommit"])


# --- config ---


def site(**cluster):
    return OnPremSite(
        rate_card={"power_and_cooling": 500, "lifetime_months": 60, "hardware_capex": 60000},
        clusters={"lab": cluster},
    )


def test_a_cluster_names_its_nodes():
    got = site(
        rate_card={"rack_and_network": 300},
        nodes={"pve-1": {"hardware_capex": 24000}, "pve-2": {"hardware_amortization": 150}},
    ).pool("lab")
    # the nodes own the iron, so the site's capex is not the cluster's any more
    assert got["rate_card"] == {
        "power_and_cooling": Decimal(500),
        "lifetime_months": Decimal(60),
        "rack_and_network": Decimal(300),
    }
    # a lifetime is a duration, the node takes the site's
    assert got["node_cards"]["pve-1"] == {
        "hardware_capex": Decimal(24000),
        "lifetime_months": Decimal(60),
    }
    assert got["node_cards"]["pve-2"] == {"hardware_amortization": Decimal(150)}


def test_a_line_the_nodes_name_drops_the_sites_copy_but_not_the_clusters():
    got = site(nodes={"pve-1": {"power_and_cooling": 90}}).pool("lab")
    assert "power_and_cooling" not in got["rate_card"]
    assert "hardware_capex" in got["rate_card"]
    own = site(
        rate_card={"power_and_cooling": 40}, nodes={"pve-1": {"power_and_cooling": 90}}
    ).pool("lab")
    assert own["rate_card"]["power_and_cooling"] == Decimal(40)


def test_a_cluster_without_nodes_is_priced_as_before():
    got = site(rate_card={"licenses": 10}).pool("lab")
    assert "node_cards" not in got
    assert got["rate_card"]["hardware_capex"] == Decimal(60000)


def test_a_node_card_with_nothing_on_it_fails_at_load():
    with pytest.raises(ValidationError, match="cluster 'lab', node 'pve-1'"):
        site(nodes={"pve-1": {"lifetime_months": 48}})


def test_a_node_capex_with_no_lifetime_anywhere_fails_at_load():
    with pytest.raises(ValidationError, match="needs lifetime_months"):
        OnPremSite(
            rate_card={"power_and_cooling": 500},
            clusters={"lab": {"nodes": {"pve-1": {"hardware_capex": 9000}}}},
        )


def test_a_node_card_needs_a_name():
    with pytest.raises(ValidationError, match="empty name"):
        site(nodes={" ": {"hardware_amortization": 1}})


def test_the_shared_part_may_be_nothing_when_the_nodes_carry_it_all():
    got = OnPremSite(
        clusters={"lab": {"nodes": {"pve-1": {"hardware_amortization": 100}}}}
    ).pool("lab")
    assert got["rate_card"] == {}


def test_yaml_shape_loads():
    raw = {
        "rate_card": {"power_and_cooling": 300, "lifetime_months": 60},
        "clusters": {
            "lab-pve": {
                "rate_card": {"rack_and_network": 100},
                "nodes": {
                    "pve-1": {"hardware_capex": 24000, "power_and_cooling": 120},
                    "pve-2": {"hardware_capex": 9000, "power_and_cooling": 60},
                },
            }
        },
    }
    got = OnPremSite(**raw).card_for("lab-pve", "lab-pve")
    assert set(got["node_cards"]) == {"pve-1", "pve-2"}
    assert got["rate_card"] == {"lifetime_months": Decimal(60), "rack_and_network": Decimal(100)}


# --- the pool and the collectors ---


def host(name, cores, ram, on=True, sub=None):
    return Host(
        name=name,
        cores=cores,
        threads=cores,
        ram_gib=Decimal(ram),
        powered_on=on,
        sockets=1,
        subscription=sub,
    )


def guest(uid, on_host, vcpu, ram, disk=0, running=True):
    return Vm(
        uid=uid,
        name=uid,
        host=on_host,
        powered_on=running,
        template=False,
        vcpu=vcpu,
        ram_gib=Decimal(ram),
        disk_gib=Decimal(disk),
        committed_gib=Decimal(disk),
    )


DS = Datastore(
    uid="ceph",
    name="ceph",
    capacity_gib=Decimal(1000),
    free_gib=Decimal(500),
    provisioned_gib=Decimal(500),
)


def lab_pool(hosts=None, vms=None):
    return Pool(
        name="lab-pve",
        kind="cluster",
        datacenter=None,
        hosts=tuple(hosts or (host("pve-1", 64, 512), host("pve-2", 16, 128))),
        datastores=(DS,),
        vms=tuple(vms or (guest("101", "pve-1", 4, 16, 50), guest("102", "pve-2", 4, 16, 50))),
    )


def lab_site(nodes=None, **extra):
    return OnPremSite(
        weights=W,
        clusters={
            "lab-pve": {
                "rate_card": {"rack_and_network": 400},
                "nodes": nodes
                if nodes is not None
                else {
                    "pve-1": {"hardware_amortization": 1000},
                    "pve-2": {"hardware_amortization": 1000},
                },
            }
        },
        **extra,
    )


class FakeProvider:
    cloud = Cloud.ONPREM
    alias = "lab"

    def __init__(self, site_config, inventory):
        self.site = site_config
        self._inventory = inventory

    def inventory(self, *, refresh: bool = False):
        return self._inventory


def collect(site_config, pool=None):
    inv = SiteInventory(pools=(pool or lab_pool(),))
    return OnPremCostCollector(FakeProvider(site_config, inv)).collect(
        Period(start=DAY, end=DAY)
    )


def test_the_payload_puts_each_card_next_to_its_node():
    card = lab_site().card_for("lab-pve", "lab-pve")
    got = lab_pool().allocation_payload(card)
    assert "node_cards" not in got
    assert got["nodes"]["pve-2"]["capacity"] == {"vcpu": "16", "ram_gib": "128"}
    assert got["nodes"]["pve-1"]["rate_card"] == {"hardware_amortization": Decimal(1000)}
    assert [row["node"] for row in got["vms"]] == ["pve-1", "pve-2"]


def test_a_card_for_a_node_the_pool_lacks_comes_with_no_iron():
    card = lab_site(
        nodes={"pve-1": {"hardware_amortization": 1}, "pve9": {"hardware_amortization": 2}}
    ).card_for("lab-pve", "lab-pve")
    got = lab_pool().allocation_payload(card)
    assert "capacity" not in got["nodes"]["pve9"]
    assert got["nodes"]["pve-2"]["rate_card"] == {}
    assert lab_pool().unplaced_node_cards(card) == ("pve9",)


def test_a_plain_card_sends_no_nodes():
    got = lab_pool().allocation_payload({"rate_card": {"rack_and_network": 1}, "weights": W})
    assert "nodes" not in got
    assert all("node" not in row for row in got["vms"])


def test_each_vm_record_carries_its_nodes_rates():
    records = collect(lab_site())
    vms = {r.resource.resource_id: r for r in records if r.service == "vm"}
    assert vms["102"].cost.amount > vms["101"].cost.amount
    old = float(vms["102"].dimensions["rate_vcpu_hour"])
    assert old == pytest.approx(400 * 0.5 / (80 * H) + 1000 * 0.5 / (16 * H), rel=1e-6)


def test_the_pool_record_defends_the_node_rates():
    records = collect(lab_site())
    pool = next(r for r in records if r.service == "headroom")
    dims = pool.dimensions
    assert dims["pool_monthly"] == "2400"
    assert dims["shared_monthly"] == "400"
    assert dims["node_monthly"] == "pve-1=1000,pve-2=1000"
    assert dims["node_rate_vcpu_hour"].startswith("pve-1=")
    assert dims["node_cards_unplaced"] == ""


def test_the_site_total_is_still_the_whole_card():
    records = collect(lab_site())
    total = sum(r.cost.amount for r in records)
    assert total == pytest.approx(Decimal(2400) * DAY_SHARE, abs=Decimal("0.02"))


def test_a_plain_cluster_gets_no_node_dimensions():
    plain = OnPremSite(weights=W, clusters={"lab-pve": {"rate_card": {"rack_and_network": 400}}})
    records = collect(plain)
    assert all("rate_vcpu_hour" not in r.dimensions for r in records if r.service == "vm")
    pool = next(r for r in records if r.service == "headroom")
    assert "node_monthly" not in pool.dimensions


def test_a_card_for_a_missing_node_is_warned_and_still_paid(caplog):
    config = lab_site(
        nodes={"pve-1": {"hardware_amortization": 1000}, "pve-9": {"hardware_amortization": 600}}
    )
    with caplog.at_level(logging.WARNING, logger="clont.finops.onprem"):
        records = collect(config)
    assert "node card for pve-9" in caplog.text
    pool = next(r for r in records if r.service == "headroom")
    assert pool.dimensions["node_cards_unplaced"] == "pve-9"
    assert pool.dimensions["pool_monthly"] == "2000"
    total = sum(r.cost.amount for r in records)
    assert total == pytest.approx(Decimal(2000) * DAY_SHARE, abs=Decimal("0.02"))


def test_each_nodes_subscription_goes_on_its_own_card():
    premium = Subscription(status="active", level="premium", sockets=2)
    community = Subscription(status="active", level="community", sockets=1)
    pool = lab_pool(
        hosts=(host("pve-1", 64, 512, sub=premium), host("pve-2", 16, 128, sub=community))
    )
    config = lab_site(
        nodes={"pve-1": {"hardware_amortization": 1000}, "pve-2": {"licenses": 5}},
        subscription={"eur_rate": 1},
    )
    own = config.card_for("lab-pve", "lab-pve")
    card = subscription.card(own, pool, config.subscription)
    assert card["node_cards"]["pve-1"]["licenses"] == Decimal(1100 * 2) / 12
    # a node card with a licenses line keeps it
    assert card["node_cards"]["pve-2"]["licenses"] == 5
    assert "licenses" not in card["rate_card"]
    dims = subscription.dimensions(pool, config.subscription, own)
    assert dims["licenses_from"] == "card,subscription"


def test_a_node_with_no_card_still_gets_its_subscription():
    sub = Subscription(status="active", level="basic", sockets=1)
    pool = lab_pool(hosts=(host("pve-1", 64, 512), host("pve-2", 16, 128, sub=sub)))
    config = lab_site(
        nodes={"pve-1": {"hardware_amortization": 1000}}, subscription={"eur_rate": 1}
    )
    card = subscription.card(config.card_for("lab-pve", "lab-pve"), pool, config.subscription)
    assert card["node_cards"]["pve-2"] == {"licenses": Decimal(370) / 12}


def priced(config, pool):
    card = config.card_for("lab-pve", "lab-pve")
    return allocate(pool.allocation_payload(card))


def test_an_idle_vm_gives_back_what_its_node_charges():
    pool = lab_pool()
    result = priced(lab_site(), pool)
    idle = Usage(
        vcpu=Decimal("0.01"),
        ram_gib=Decimal("0.5"),
        cpu_pct=Decimal(1),
        ram_pct=Decimal(3),
        samples=500,
    )
    found = {
        f.uid: f.monthly
        for f in usage_findings(pool, result, {"101": idle, "102": idle}, FinOpsTuning())
    }
    cpu = 400 * 0.5 / 80 + 1000 * 0.5 / 16
    ram = 400 * 0.3 / 640 + 1000 * 0.3 / 128
    assert float(found["102"]) == pytest.approx(4 * cpu + 16 * ram, rel=1e-6)
    assert found["102"] > found["101"]


def test_an_empty_node_is_its_own_card_plus_its_share():
    pool = lab_pool(vms=(guest("101", "pve-1", 4, 16, 50),))
    result = priced(lab_site(), pool)
    found = [f for f in pool_findings(pool, result, FinOpsTuning()) if f.kind == "zombie-host"]
    assert [f.resource_id for f in found] == ["pve-2"]
    want = 1000 * 0.8 + 400 * (0.5 * 16 / 80 + 0.3 * 128 / 640)
    assert float(found[0].monthly) == pytest.approx(want, rel=1e-6)
