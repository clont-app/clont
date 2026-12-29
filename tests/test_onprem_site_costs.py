"""one site card, several clusters: what is written once is charged once"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from clont.agent import bootstrap
from clont.core.errors import ConfigError
from clont.core.models import Period
from clont.finops.onprem.config import OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.rates import allocate, card_total, pool_monthly
from clont.finops.onprem.waste import OnPremWasteCollector
from clont.providers.onprem.history import Rebuilt
from clont.providers.onprem.inventory import (
    Datastore,
    Host,
    Pool,
    SiteInventory,
    Vm,
    build_site,
)
from clont.providers.onprem.provider import OnPremProvider

DAY = date(2026, 12, 29)
DAY_SHARE = 24 / 730
# 2200 a month: 60000 / 60 + 450 + 400 + 350
CARD = {
    "hardware_capex": 60000,
    "lifetime_months": 60,
    "power_and_cooling": 450,
    "rack_and_network": 400,
    "licenses": 350,
}
VSPHERE = {"endpoint": "vc1.dc1", "username": "clont-ro", "password": "s3cret"}
PDM = {
    "kind": "proxmox", "via": "pdm", "endpoint": "pdm.invalid",
    "username": "clont@pdm!ro", "password": "s3cret",
}


def a_pool(name, cores=16, ram=128, disk=2000, dc="DC0", kind="cluster", vms=()):
    return Pool(
        name=name,
        kind=kind,
        datacenter=dc,
        hosts=(
            Host(
                name=f"esx-{name}", cores=cores, threads=cores, ram_gib=Decimal(ram),
                powered_on=True,
            ),
        ),
        datastores=(
            Datastore(
                uid=f"ds-{dc}-{name}", name=f"ds-{name}", capacity_gib=Decimal(disk),
                free_gib=Decimal(disk), provisioned_gib=Decimal(0),
            ),
        ) if disk else (),
        vms=tuple(vms),
    )


def a_vm(uid, on_host, disk=100, running=True):
    return Vm(
        uid=uid, name=uid, host=on_host, powered_on=running, template=False, vcpu=2,
        ram_gib=Decimal(8), disk_gib=Decimal(disk), committed_gib=Decimal(disk),
    )


def cards(site, *pools):
    """pool key -> the flat card it is priced on"""
    out = site.spread(pools)
    return {pool.key: out.card_for(pool.key, pool.name)["rate_card"] for pool in pools}


def monthly(card):
    return float(pool_monthly(card))


def rates(site, *pools):
    """pool key -> what a core hour, a gib hour and a gib of disk cost there"""
    out = site.spread(pools)
    return {
        pool.key: allocate(pool.allocation_payload(out.card_for(pool.key, pool.name)))["rates"]
        for pool in pools
    }


# --- the shares ---


def test_two_clusters_pay_one_site_card_between_them():
    got = cards(OnPremSite(rate_card=CARD), a_pool("prod"), a_pool("dev"))
    # the same iron, so half each, and not the whole card twice
    assert {key: monthly(card) for key, card in got.items()} == {
        "DC0/prod": pytest.approx(1100), "DC0/dev": pytest.approx(1100),
    }


def test_a_bigger_cluster_pays_more_by_the_sites_weights():
    site = OnPremSite(rate_card=CARD, weights={"cpu": 0.6, "ram": 0.3, "storage": 0.1})
    got = cards(site, a_pool("prod", 48, 384, 1000), a_pool("dev", 16, 128, 3000))
    # 48 of 64 cores, 384 of 512 gib, 1000 of 4000 gib of disk
    assert monthly(got["DC0/prod"]) == pytest.approx(2200 * (0.6 * 0.75 + 0.3 * 0.75 + 0.1 * 0.25))
    assert sum(monthly(card) for card in got.values()) == pytest.approx(2200)


def test_a_core_and_a_gib_cost_the_same_in_every_cluster_on_the_card():
    # few cores with a lot of disk next to many cores with little
    site = OnPremSite(rate_card=CARD)
    got = rates(site, a_pool("prod", 48, 384, 1000), a_pool("dev", 16, 128, 9000))
    assert got["DC0/prod"] == pytest.approx(got["DC0/dev"])
    # as if the two were one, a site average
    assert got["DC0/dev"] == pytest.approx({
        "vcpu_hour": 2200 * 0.5 / 64 / 730,
        "ram_gib_hour": 2200 * 0.3 / 512 / 730,
        "storage_gib_month": 2200 * 0.2 / 10000,
    })


def test_what_a_cluster_pays_itself_comes_on_top_of_that_price():
    site = OnPremSite(rate_card=CARD, clusters={"dev": {"rate_card": {"support": 730}}})
    got = rates(site, a_pool("prod", 48, 384, 1000), a_pool("dev", 16, 128, 9000))
    # 730 a month over its own 16 cores, by the site's weights
    extra = got["DC0/dev"]["vcpu_hour"] - got["DC0/prod"]["vcpu_hour"]
    assert extra == pytest.approx(0.5 / 16)


def test_a_clusters_own_weights_split_its_part():
    own = {"cpu": 0.2, "ram": 0.2, "storage": 0.6}
    site = OnPremSite(rate_card=CARD, clusters={"dev": {"weights": own}})
    out = site.spread([a_pool("prod"), a_pool("dev")])
    card = out.card_for("DC0/dev", "dev")
    assert {key: float(value) for key, value in card["weights"].items()} == own
    assert monthly(card["rate_card"]) == pytest.approx(1100)


def test_a_host_outside_every_cluster_takes_its_part():
    got = cards(OnPremSite(rate_card=CARD), a_pool("prod"), a_pool("esx-9", kind="host"))
    assert sum(monthly(card) for card in got.values()) == pytest.approx(2200)


def test_one_cluster_pays_the_site_card_as_it_is():
    site = OnPremSite(rate_card=CARD, clusters={"prod": {"rate_card": {"licenses": 900}}})
    assert site.spread([a_pool("prod")]) is site


def test_a_card_a_cluster_is_the_same_as_it_was():
    # nothing on the site card to share, so nothing moves
    site = OnPremSite(
        rate_card={"lifetime_months": 48},
        clusters={"prod": {"rate_card": {"hardware_capex": 500000}},
                  "dev": {"rate_card": {"licenses": 333}}},
    )
    pools = (a_pool("prod", 48, 384, 1000), a_pool("dev", 16, 128, 9000))
    out = site.spread(pools)
    for pool in pools:
        before, after = site.card_for(pool.key, pool.name), out.card_for(pool.key, pool.name)
        assert after["rate_card"] == before["rate_card"]
        was, now = (allocate(pool.allocation_payload(card)) for card in (before, after))
        assert now == was


def test_a_line_a_cluster_names_is_its_own_and_the_rest_share_the_sites():
    site = OnPremSite(rate_card=CARD, clusters={"prod": {"rate_card": {"licenses": 900}}})
    got = cards(site, a_pool("prod"), a_pool("dev"), a_pool("lab"))
    assert got["DC0/prod"]["licenses"] == 900
    # the site's 350 is for the two that say nothing of licenses
    assert [float(got[key]["licenses"]) for key in ("DC0/dev", "DC0/lab")] == [175, 175]
    assert float(got["DC0/prod"]["power_and_cooling"]) == pytest.approx(150)


def test_a_cluster_with_a_zero_line_takes_no_part_of_it():
    site = OnPremSite(rate_card=CARD, clusters={"dev": {"rate_card": {"licenses": 0}}})
    got = cards(site, a_pool("prod"), a_pool("dev"))
    assert got["DC0/prod"]["licenses"] == 350
    assert got["DC0/dev"]["licenses"] == 0


@pytest.mark.parametrize(
    "own", [{"hardware_amortization": 100}, {"hardware_capex": 6000}]
)
def test_own_hardware_in_either_spelling_takes_no_part_of_the_sites(own):
    site = OnPremSite(rate_card=CARD, clusters={"dev": {"rate_card": own}})
    got = cards(site, a_pool("prod"), a_pool("dev"))
    # 60000 / 60 stays whole on prod, dev pays its own 100
    assert got["DC0/prod"]["hardware_capex"] == 60000
    assert monthly(got["DC0/dev"]) == pytest.approx(100 + (450 + 400 + 350) / 2)


def test_a_lifetime_is_never_shared_out():
    site = OnPremSite(rate_card=CARD, clusters={"dev": {"rate_card": {"lifetime_months": 30}}})
    got = cards(site, a_pool("prod"), a_pool("dev"))
    assert got["DC0/prod"]["lifetime_months"] == 60
    assert got["DC0/dev"]["lifetime_months"] == 30
    # half the iron each, dev writes its half off in half the time
    assert got["DC0/dev"]["hardware_capex"] == got["DC0/prod"]["hardware_capex"] == 30000


def test_a_line_its_nodes_name_keeps_a_cluster_out_of_the_sites():
    site = OnPremSite(
        rate_card=CARD,
        clusters={"lab": {"nodes": {"esx-lab": {"hardware_capex": 12000}}}},
    )
    out = site.spread([a_pool("lab"), a_pool("prod")])
    lab = out.card_for("DC0/lab", "lab")
    assert "hardware_capex" not in lab["rate_card"]
    # the node's capex still finds the site's lifetime
    assert lab["node_cards"] == {"esx-lab": {"hardware_capex": 12000, "lifetime_months": 60}}
    assert out.card_for("DC0/prod", "prod")["rate_card"]["hardware_capex"] == 60000


@pytest.mark.parametrize("others", [(), ("dev",)])
def test_a_pool_nobody_can_price_takes_no_part(others):
    # no datastore came back for it, its part would be missing from the total
    pools = [a_pool(name) for name in ("prod", *others)]
    got = provider(*pools, a_pool("dark", disk=0))
    assert total(got) == pytest.approx(2200 * DAY_SHARE, abs=0.03)


def test_a_purchase_with_no_lifetime_is_refused_as_before():
    # legal on load, the only cluster named has one
    site = OnPremSite(
        rate_card={"hardware_capex": 1000},
        clusters={"prod": {"rate_card": {"lifetime_months": 60}}},
    )
    out = site.spread([a_pool("prod"), a_pool("dev"), a_pool("lab")])
    with pytest.raises(ConfigError, match="needs lifetime_months"):
        pool_monthly(out.card_for("DC0/dev", "dev")["rate_card"])


def test_a_bare_name_is_one_card_for_that_cluster_in_every_datacenter():
    both = (a_pool("prod", dc="DC0"), a_pool("prod", dc="DC1"))
    site = OnPremSite(clusters={"prod": {"rate_card": CARD}})
    assert sum(monthly(card) for card in cards(site, *both).values()) == pytest.approx(2200)
    # a qualified one is that cluster's alone
    told = OnPremSite(
        clusters={"DC0/prod": {"rate_card": CARD}, "prod": {"rate_card": {"licenses": 70}}}
    )
    got = cards(told, *both)
    assert (monthly(got["DC0/prod"]), monthly(got["DC1/prod"])) == (2200, 70)


def test_a_node_card_goes_where_its_host_is():
    both = (a_pool("prod", dc="DC0"), a_pool("prod", dc="DC1"))
    hosts = [
        Host(name=f"esx-{n}", cores=16, threads=16, ram_gib=Decimal(128), powered_on=True)
        for n in (1, 2)
    ]
    first, second = (
        Pool(p.name, p.kind, p.datacenter, (h,), p.datastores, ())
        for p, h in zip(both, hosts, strict=True)
    )
    nodes = {f"esx-{n}": {"hardware_amortization": n * 100} for n in (1, 2, 3)}
    out = OnPremSite(clusters={"prod": {"nodes": nodes}}).spread([first, second])
    got = {p.key: set(out.card_for(p.key, p.name).get("node_cards", {})) for p in (first, second)}
    # esx-3 is nowhere: still paid, once
    assert got == {"DC0/prod": {"esx-1", "esx-3"}, "DC1/prod": {"esx-2"}}


def test_a_node_card_keeps_only_its_own_datacenter_out_of_the_sites():
    # `prod` is both clusters, the node with a card of its own is in one of them
    first = a_pool("prod", dc="DC0")
    second = replace(
        a_pool("prod", dc="DC1"), hosts=(replace(first.hosts[0], name="esx-other"),)
    )
    nodes = {"esx-prod": {"hardware_amortization": 700}}
    site = OnPremSite(rate_card=CARD, clusters={"prod": {"nodes": nodes}})
    out = site.spread([first, second])
    card = {p.key: out.card_for(p.key, p.name) for p in (first, second)}
    assert card["DC0/prod"]["node_cards"] == {"esx-prod": {"hardware_amortization": 700}}
    assert monthly(card["DC0/prod"]["rate_card"]) == pytest.approx(600)
    # the site's 60000 / 60 of hardware is all on the other, it was on nobody
    assert "node_cards" not in card["DC1/prod"]
    assert monthly(card["DC1/prod"]["rate_card"]) == pytest.approx(1000 + 600)


def test_a_core_costs_the_same_next_to_a_node_with_its_own_card():
    lab = a_pool("lab", 16, 128, 9000)
    lab = replace(lab, hosts=(*lab.hosts, replace(lab.hosts[0], name="esx-old")))
    prod = a_pool("prod", 48, 384, 1000)
    site = OnPremSite(rate_card=CARD, clusters={"lab": {"nodes": {"esx-old": {"support": 730}}}})
    out = site.spread([lab, prod])
    here, there = (
        allocate(pool.allocation_payload(out.card_for(pool.key, pool.name)))
        for pool in (lab, prod)
    )
    for key in ("vcpu_hour", "ram_gib_hour"):
        assert here["shared_rates"][key] == pytest.approx(there["rates"][key])
    # the node's own 730 a month is on its 16 cores, by the site's weights and not by the
    # ones the lab's part of the site card came out with
    old = here["nodes"]["esx-old"]["rates"]["vcpu_hour"] - here["shared_rates"]["vcpu_hour"]
    assert old == pytest.approx(0.5 / 16)
    assert here["pool_monthly"] + there["pool_monthly"] == pytest.approx(2200 + 730)
    assert sum(here["weights"].values()) == pytest.approx(1)


def test_a_gib_on_a_shared_san_costs_what_the_san_does():
    hosts = {
        f"host-{n}": {
            "name": f"esx-{n}", "hardware.cpuInfo.numCpuCores": 16 * n,
            "hardware.memorySize": 128 * n * 1024**3, "datastore": ["san"], "vm": [f"vm-{n}"],
        }
        for n in (1, 3)
    }
    san = {"san": {"name": "san", "summary.capacity": 2000 * 1024**3,
                   "summary.freeSpace": 1200 * 1024**3}}
    vms = {
        f"vm-{n}": {
            "name": f"vm-{n}", "summary.storage.committed": gib * 1024**3, "datastore": ["san"],
        }
        for n, gib in ((1, 600), (3, 200))
    }
    pools = build_site({}, hosts, san, vms).pools
    got = rates(OnPremSite(rate_card=CARD), *pools)
    # 0.2 of 2200 for 2000 gib, and not over the 4000 the two would count
    assert [rate["storage_gib_month"] for rate in got.values()] == [pytest.approx(0.22)] * 2
    # a card each: twice the money for the same san, whoever pays for which part
    each = OnPremSite(clusters={pool.key: {"rate_card": CARD} for pool in pools})
    paid = [
        rate["storage_gib_month"] * float(pool.capacity()["storage_gib"])
        for pool, rate in zip(pools, rates(each, *pools).values(), strict=True)
    ]
    assert paid == [pytest.approx(440)] * 2
    assert sum(float(p.capacity()["storage_gib"]) for p in pools) == pytest.approx(2000)


def test_cards_that_fit_nothing_are_named():
    site = OnPremSite(
        rate_card=CARD, clusters={"prod": {}, "DC0/dev": {}, "Prod": {}, "DC1/dev": {}}
    )
    assert site.unmatched([a_pool("prod"), a_pool("dev")]) == ["DC1/dev", "Prod"]


# --- the provider ---


class Session:
    instance_uuid = "uuid-1"
    clones_failed = cns_failed = False
    browse_denied = ()

    def __init__(self, owner):
        self._owner = owner

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def site(self, **_kwargs):
        self._owner.reads += 1
        if isinstance(self._owner.found, Exception):
            raise self._owner.found
        # every pass builds its own
        return replace(self._owner.found)

    def history(self, _site, _days):
        return Rebuilt()

    def browse_grants(self):
        return None


def provider(*pools, alias="dc1", remote=None, inventory=VSPHERE, clock=None, **site):
    made = OnPremProvider(
        alias, OnPremSite(inventory=inventory, **(site or {"rate_card": CARD})),
        remote=remote, clock=clock or (lambda: 0.0),
    )
    made.reads = 0
    made.found = SiteInventory(pools=pools)
    made._session = lambda: Session(made)
    return made


def total(site_provider):
    records = OnPremCostCollector(site_provider).collect(Period(start=DAY, end=DAY))
    return sum(float(r.cost.amount) for r in records)


def test_the_cost_pass_adds_up_to_the_site_card():
    vms = [a_vm("vm-1", "esx-prod"), a_vm("vm-2", "esx-prod", running=False)]
    got = provider(a_pool("prod", vms=vms), a_pool("esx-9", 8, 64, 500, kind="host"))
    assert total(got) == pytest.approx(2200 * DAY_SHARE, abs=0.03)


def test_the_waste_pass_prices_at_the_same_shares():
    vms = [a_vm("vm-2", "esx-prod", running=False)]
    got = provider(a_pool("prod", vms=vms), a_pool("dev"))
    [stopped] = [
        rec for rec in OnPremWasteCollector(got).recommendations(Period(start=DAY, end=DAY))
        if rec.kind == "stopped-vm"
    ]
    # half the card, 0.2 of it for 2000 gib of disk, 100 of them the vm's
    assert float(stopped.estimated_savings.amount) == pytest.approx(1100 * 0.2 / 2000 * 100)


def test_the_shares_follow_the_last_pass():
    now = [0.0]
    got = provider(a_pool("prod"), clock=lambda: now[0])
    # nothing read yet, the config as it is
    assert got.site.rate_card.licenses == 350
    got.inventory()
    assert got.site.card_for("DC0/prod", "prod")["rate_card"]["licenses"] == 350
    got.found = SiteInventory(pools=(a_pool("prod"), a_pool("dev")))
    now[0] = 10_000
    got.inventory()
    assert got.site.card_for("DC0/prod", "prod")["rate_card"]["licenses"] == 175


def test_a_cluster_card_that_fits_nothing_is_said_once(caplog):
    got = provider(a_pool("Prod"), rate_card=CARD, clusters={"prod": {"rate_card": CARD}})
    with caplog.at_level(logging.WARNING):
        got.inventory()
        assert got.site and got.site
        got.inventory(refresh=True)
        assert got.site
    assert caplog.text.count("has a card for prod") == 1
    assert "found: DC0/Prod" in caplog.text


def test_a_site_with_no_clusters_says_it_found_nothing(caplog):
    got = provider(rate_card=CARD, clusters={"prod": {"rate_card": CARD}})
    with caplog.at_level(logging.WARNING):
        assert total(got) == 0
    assert "found: nothing" in caplog.text


def test_a_cluster_with_nothing_to_price_it_by_is_said(caplog):
    got = provider(a_pool("prod"), a_pool("dark", disk=0))
    with caplog.at_level(logging.INFO):
        assert got.inventory() and got.site
    assert "DC0/dark has no storage_gib in this pass, the others pay its part" in caplog.text
    # one cluster has nobody to put it on
    caplog.clear()
    alone = provider(a_pool("dark", disk=0))
    with caplog.at_level(logging.INFO):
        assert alone.inventory() and alone.site
    assert "the others pay" not in caplog.text


# --- one pdm, a remote a provider, one card ---


def remotes(clock=None, site=None, **pools):
    made = [
        provider(pool, alias=f"lab/{name}", remote=name, inventory=PDM, clock=clock, **site or {})
        for name, pool in pools.items()
    ]
    for one in made:
        one.beside = tuple(other for other in made if other is not one)
    return made


def test_the_remotes_of_a_pdm_pay_one_card_between_them():
    a, b = remotes(a=a_pool("a", dc=None), b=a_pool("b", 48, 384, 6000, dc=None))
    assert total(a) == pytest.approx(2200 / 4 * DAY_SHARE, abs=0.03)
    assert total(b) == pytest.approx(2200 * 3 / 4 * DAY_SHARE, abs=0.03)
    # pricing the first reads the second, whose own pass then has it
    assert (a.reads, b.reads) == (1, 1)


def test_a_remote_that_is_down_now_keeps_the_part_it_had():
    a, b = remotes(a=a_pool("a", dc=None), b=a_pool("b", dc=None))
    assert total(a) == pytest.approx(1100 * DAY_SHARE, abs=0.03)
    b.found = ConfigError("no route to host")
    a.inventory(refresh=True)
    assert total(a) == pytest.approx(1100 * DAY_SHARE, abs=0.03)


def test_a_remote_never_read_takes_no_part(caplog):
    a, b = remotes(a=a_pool("a", dc=None), b=a_pool("b", dc=None))
    b.found = ConfigError("no route to host")
    with caplog.at_level(logging.WARNING):
        assert total(a) == pytest.approx(2200 * DAY_SHARE, abs=0.03)
    assert "lab/b: not read, takes no part of the site card" in caplog.text
    # asked once a pass, not once a pool or vm
    assert b.reads == 1


def test_a_remote_that_failed_the_first_stays_out_of_the_whole_pass(caplog):
    now = [0.0]
    a, b = remotes(lambda: now[0], a=a_pool("a", dc=None), b=a_pool("b", dc=None))
    up, b.found = b.found, ConfigError("no route to host")
    with caplog.at_level(logging.WARNING):
        assert total(a) == pytest.approx(2200 * DAY_SHARE, abs=0.03)
        # back a second later, but the first was priced as if it were alone
        b.found = up
        with pytest.raises(ConfigError, match="no route to host"):
            total(b)
    assert b.reads == 1
    assert caplog.text.count("takes no part of the site card") == 1
    now[0] = 10_000
    assert total(a) == total(b) == pytest.approx(1100 * DAY_SHARE, abs=0.03)


def test_a_node_card_is_charged_to_one_of_two_remotes_with_the_same_names():
    # two standalone nodes left at their default name
    site = {"rate_card": CARD, "clusters": {"pve": {"nodes": {"esx-pve": {"support": 500}}}}}
    made = remotes(site=site, a=a_pool("pve", dc=None), b=a_pool("pve", dc=None))
    assert [total(one) for one in made] == [
        pytest.approx((1100 + 500) * DAY_SHARE, abs=0.03),
        pytest.approx(1100 * DAY_SHARE, abs=0.03),
    ]


def test_a_card_that_fits_no_remote_is_said_once_for_all_of_them(caplog):
    site = {"rate_card": CARD, "clusters": {"prdo": {"rate_card": {"licenses": 10}}}}
    pools = {name: a_pool(name, dc=None) for name in ("b", "a")}
    with caplog.at_level(logging.WARNING):
        for one in remotes(site=site, **pools):
            total(one)
    assert caplog.text.count("has a card for prdo") == 1
    assert "found: a, b" in caplog.text


def test_a_card_for_a_remote_that_never_came_up_is_no_typo(caplog):
    site = {"rate_card": CARD, "clusters": {"far": {"rate_card": {"licenses": 10}}}}
    made = remotes(site=site, a=a_pool("a", dc=None), b=a_pool("b", dc=None))
    with caplog.at_level(logging.WARNING):
        for one in made:
            one.beside_down = True
            total(one)
    assert "clusters:" not in caplog.text


def test_a_cluster_of_another_remote_is_no_typo(caplog):
    cluster_cards = {"a": {"rate_card": {"licenses": 10}}, "b": {"rate_card": {"licenses": 20}}}
    made = remotes(
        site={"rate_card": CARD, "clusters": cluster_cards},
        a=a_pool("a", dc=None), b=a_pool("b", dc=None),
    )
    with caplog.at_level(logging.WARNING):
        got = [float(card_total(one.inventory() and one.site.card_for(n, n)["rate_card"]))
               for n, one in zip("ab", made, strict=True)]
    assert got == [pytest.approx(925 + 10), pytest.approx(925 + 20)]
    assert "clusters:" not in caplog.text


def test_bootstrap_puts_the_remotes_of_one_pdm_beside_each_other(monkeypatch):
    monkeypatch.setattr(bootstrap, "pdm_remotes", lambda config: ["a", "bad", "b"])

    def authenticate(self):
        if self.remote == "bad":
            raise ConfigError("down")

    monkeypatch.setattr(OnPremProvider, "authenticate", authenticate)
    sites = {
        "lab": OnPremSite(inventory=PDM, rate_card=CARD),
        "dc1": OnPremSite(inventory=VSPHERE, rate_card=CARD),
    }
    up = {
        p.alias: ([o.alias for o in p.beside], p.beside_down)
        for p in bootstrap._onprem_providers(sites)
    }
    # and one of the pdm's is missing
    assert up == {"lab/a": (["lab/b"], True), "lab/b": (["lab/a"], True), "dc1": ([], False)}
