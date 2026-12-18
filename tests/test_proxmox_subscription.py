"""proxmox subscriptions off `/nodes/<n>/subscription`: level, sockets and due date,
priced at the eur list, flagged when a cluster mixes levels, lapses or is due. the
replies are shaped like pve 9's own handler (PVE::API2::Subscription), which gives the
key to a token with Sys.Audit: clont reads it and keeps none of it"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from clont.finops.onprem.config import SubscriptionConfig
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.waste import OnPremWasteCollector
from clont.providers.onprem.provider import OnPremProvider
from clont.providers.onprem.proxmox import ProxmoxInventory, _subscription
from tests.test_proxmox_inventory import (
    PERIOD,
    POOL_MONTHLY,
    SECRET,
    FakeApi,
    node_status,
    read,
    site_config,
)

URL = "https://www.proxmox.com/en/proxmox-virtual-environment/pricing"
KEY_1S = "pve1s-0a1b2c3d4e"
KEY_2S = "pve2s-5f6a7b8c9d"
KEY_2C = "pve2c-1234567890"
KEYS = (KEY_1S, KEY_2S, KEY_2C)
TODAY = date.today()


def active(key, level, due_days=200, sockets=1):
    """what pve answers a token with Sys.Audit for an active key"""
    return {
        "status": "active",
        "checktime": 1797600000,
        "key": key,
        "level": level,
        "nextduedate": (TODAY + timedelta(days=due_days)).isoformat(),
        "productname": f"Proxmox VE {level} Subscription {key[3]} CPUs/year",
        "regdate": "2026-03-01 00:00:00",
        "serverid": "0F1E2D3C4B5A69788796A5B4C3D2E1F0",
        "sockets": sockets,
        "url": URL,
    }


NOTFOUND = {
    "status": "notfound",
    "message": "There is no subscription key",
    "url": URL,
    "serverid": "0F1E2D3C4B5A69788796A5B4C3D2E1F0",
}


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi()
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    return found


def subs(fake, one, two):
    fake.data["/nodes/pve-1/subscription"] = one
    fake.data["/nodes/pve-2/subscription"] = two


def provider(monkeypatch, **subscription):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    site = site_config()
    if subscription:
        site = site.model_copy(update={"subscription": SubscriptionConfig(**subscription)})
    return OnPremProvider("lab", site)


def pool_dims(prov):
    records = OnPremCostCollector(prov).collect(PERIOD)
    return next(r.dimensions for r in records if r.service == "headroom")


def findings(prov):
    recs = OnPremWasteCollector(prov).recommendations(PERIOD)
    return {(r.kind, r.resource.resource_id): r for r in recs if r.kind.startswith("subscription")}


def hosts(fake):
    site, _ = read()
    return {h.name: h for h in site.pools[0].hosts}


def test_an_active_key_reads_as_its_level_sockets_and_due_date(fake):
    subs(fake, active(KEY_1S, "s"), active(KEY_2C, "c", due_days=40))
    got = hosts(fake)
    one = got["pve-1"].subscription
    assert (one.status, one.level, one.sockets) == ("active", "standard", 1)
    assert one.next_due == TODAY + timedelta(days=200)
    assert got["pve-1"].sockets == 1
    two = got["pve-2"].subscription
    assert (two.level, two.sockets) == ("community", 2)
    # offline: nothing read, not "no subscription"
    assert got["pve-3"].subscription is None


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (NOTFOUND, ("notfound", None, None, None)),
        # pve leaves `level` out when its own check failed; the key alone says what it is
        ({**active(KEY_2S, "s"), "level": None}, ("active", "standard", 2, None)),
        (
            {**active(KEY_1S, "s"), "status": "invalid", "level": None,
             "message": "wrong number of sockets (1 < 2)"},
            ("invalid", None, 1, "wrong number of sockets (1 < 2)"),
        ),
        ({**active(KEY_1S, "s"), "status": "expired"}, ("expired", None, 1, None)),
        # a token without Sys.Audit on the node: status and message only
        ({"status": "active", "message": None, "url": URL}, ("active", None, None, None)),
        ({"status": "New", "key": KEY_1S}, ("new", None, 1, None)),
        ("not a dict", None),
    ],
)
def test_what_the_node_says_is_read_and_nothing_more(raw, want):
    sub = _subscription(raw)
    if want is None:
        assert sub is None
        return
    assert (sub.status, sub.level, sub.sockets, sub.message) == want


def test_an_expired_reason_is_kept_only_when_it_explains_a_lapse():
    sub = _subscription({**NOTFOUND})
    assert sub.message is None


def test_the_key_is_read_and_never_kept(fake, monkeypatch, caplog):
    subs(fake, active(KEY_1S, "s"), active(KEY_2C, "c", due_days=5))
    prov = provider(monkeypatch, eur_rate="1.1")
    with caplog.at_level(logging.DEBUG):
        site = prov.inventory()
        dims = pool_dims(prov)
        found = findings(prov)
    kept = repr(site) + repr(dims) + repr(found) + caplog.text
    for key in KEYS:
        assert key not in kept
        assert key[6:] not in kept
    assert "0F1E2D3C4B5A69788796A5B4C3D2E1F0" not in kept


def test_the_subscription_read_is_one_get_per_online_node(fake):
    subs(fake, NOTFOUND, NOTFOUND)
    _, s = read()
    asked = [(m, p) for m, p in s.calls if p.endswith("/subscription")]
    assert asked == [("GET", "/nodes/pve-1/subscription"), ("GET", "/nodes/pve-2/subscription")]


def test_the_pool_record_says_level_sockets_list_price_and_due(fake, monkeypatch):
    subs(fake, active(KEY_1S, "s", due_days=300), active(KEY_2S, "s", due_days=90))
    dims = pool_dims(provider(monkeypatch))
    assert dims["subscription"] == "standard=2"
    assert dims["subscription_sockets"] == "3"
    # 1 + 2 sockets at 550
    assert Decimal(dims["subscription_list_eur_year"]) == Decimal(1650)
    assert dims["subscription_next_due"] == (TODAY + timedelta(days=90)).isoformat()
    # no exchange rate given: reported, priced nowhere
    assert "licenses_from" not in dims
    assert Decimal(dims["pool_monthly"]) == POOL_MONTHLY


def test_with_an_exchange_rate_it_becomes_the_licenses_line(fake, monkeypatch):
    subs(fake, active(KEY_1S, "s"), active(KEY_2S, "s"))
    dims = pool_dims(provider(monkeypatch, eur_rate="1.2"))
    assert dims["licenses_from"] == "subscription"
    # 1650 eur a year, 1.2 to the card's currency, a twelfth of it a month
    assert Decimal(dims["pool_monthly"]) == POOL_MONTHLY + Decimal(165)


def test_the_operators_own_licenses_line_wins(fake, monkeypatch):
    subs(fake, active(KEY_1S, "s"), active(KEY_2S, "s"))
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    site = site_config().model_copy(
        update={
            "subscription": SubscriptionConfig(eur_rate=Decimal("1.2")),
            "rate_card": site_config().rate_card.model_copy(update={"licenses": Decimal(50)}),
        }
    )
    dims = pool_dims(OnPremProvider("lab", site))
    assert dims["licenses_from"] == "card"
    assert Decimal(dims["pool_monthly"]) == POOL_MONTHLY + 50


def test_the_waste_pass_prices_on_the_same_card(fake, monkeypatch):
    # rightsize savings follow the rates, and the rates follow the card
    subs(fake, active(KEY_1S, "s"), active(KEY_2S, "s"))
    plain = OnPremWasteCollector(provider(monkeypatch)).recommendations(PERIOD)
    priced = OnPremWasteCollector(provider(monkeypatch, eur_rate="1.2")).recommendations(PERIOD)
    fit = {r.resource.resource_id: r for r in plain if r.kind == "rightsize-vm"}
    more = {r.resource.resource_id: r for r in priced if r.kind == "rightsize-vm"}
    assert fit and set(fit) == set(more)
    for name, rec in fit.items():
        ratio = float(more[name].estimated_savings.amount / rec.estimated_savings.amount)
        assert ratio == pytest.approx((POOL_MONTHLY + 165) / POOL_MONTHLY, rel=0.01)


def test_two_levels_in_one_cluster_are_flagged_with_what_aligning_costs(fake, monkeypatch):
    subs(fake, active(KEY_1S, "s"), active(KEY_2C, "c"))
    found = findings(provider(monkeypatch))
    mixed = found[("subscription-mixed", "lab-pve")]
    assert "standard on pve-1; community on pve-2" in mixed.summary
    # two sockets from 120 to 550
    assert "pve-2 at standard is €860 more a year at list" in mixed.summary
    assert mixed.estimated_savings.amount == 0


def test_a_node_with_none_in_a_licensed_cluster_is_mixed_too(fake, monkeypatch):
    subs(fake, active(KEY_1S, "s"), NOTFOUND)
    mixed = findings(provider(monkeypatch))[("subscription-mixed", "lab-pve")]
    assert "none (notfound) on pve-2" in mixed.summary
    # pve-2 has one socket and no key to say otherwise
    assert "€550 more a year" in mixed.summary


def test_no_subscription_anywhere_is_no_finding(fake, monkeypatch):
    subs(fake, NOTFOUND, NOTFOUND)
    prov = provider(monkeypatch)
    assert findings(prov) == {}
    assert pool_dims(prov)["subscription"] == "notfound=2"
    assert Decimal(pool_dims(prov)["subscription_list_eur_year"]) == 0


def test_an_unreadable_level_is_not_a_mixed_cluster(fake, monkeypatch):
    subs(fake, active(KEY_1S, "s"), {"status": "active", "url": URL})
    assert ("subscription-mixed", "lab-pve") not in findings(provider(monkeypatch))


def test_one_node_is_never_mixed(fake, monkeypatch):
    fake.data["/nodes/pve-2/status"] = None
    subs(fake, active(KEY_1S, "s"), NOTFOUND)
    fake.data.pop("/nodes/pve-2/subscription")
    assert ("subscription-mixed", "lab-pve") not in findings(provider(monkeypatch))


def test_a_due_date_inside_the_window_is_flagged(fake, monkeypatch):
    subs(fake, active(KEY_1S, "s", due_days=10), active(KEY_2S, "s", due_days=60))
    found = findings(provider(monkeypatch))
    due = found[("subscription-renewal", "pve-1")]
    assert f"due {(TODAY + timedelta(days=10)).isoformat()}, in 10 days" in due.summary
    assert "€550 a year at list for 1 socket(s)" in due.summary
    assert ("subscription-renewal", "pve-2") not in found
    wider = findings(provider(monkeypatch, renew_days=90))
    assert ("subscription-renewal", "pve-2") in wider
    assert "€1,100 a year" in wider[("subscription-renewal", "pve-2")].summary


def test_a_lapsed_node_is_flagged_with_pves_reason(fake, monkeypatch):
    invalid = {**active(KEY_1S, "s"), "status": "invalid", "level": None,
               "message": "wrong number of sockets (1 < 2)"}
    expired = {**active(KEY_2S, "s"), "status": "expired", "level": None}
    subs(fake, invalid, expired)
    found = findings(provider(monkeypatch))
    one = found[("subscription-lapsed", "pve-1")]
    assert "is invalid (wrong number of sockets (1 < 2))" in one.summary
    assert "pve-2's subscription is expired:" in found[("subscription-lapsed", "pve-2")].summary
    # nothing active, so nothing to be mixed against
    assert ("subscription-mixed", "lab-pve") not in found


def test_no_subscription_finding_says_delete_or_buy(fake, monkeypatch):
    subs(fake, active(KEY_1S, "p", due_days=3), NOTFOUND)
    for rec in findings(provider(monkeypatch)).values():
        text = rec.summary.lower()
        assert "delete" not in text and "buy" not in text


@pytest.mark.parametrize("bad", [{"eur_rate": 0}, {"standard": -1}, {"renew_days": -1},
                                 {"gold": 900}])
def test_the_config_refuses_nonsense(bad):
    with pytest.raises(ValidationError):
        SubscriptionConfig(**bad)


def test_the_defaults_are_the_2026_list():
    prices = SubscriptionConfig()
    assert [prices.price(lvl) for lvl in ("community", "basic", "standard", "premium")] == [
        120, 370, 550, 1100,
    ]
    assert prices.eur_rate is None


def test_a_two_socket_host_without_a_readable_key_counts_two(fake, monkeypatch):
    fake.data["/nodes/pve-1/status"] = node_status(8, 2, 64)
    subs(fake, {**active(KEY_1S, "s"), "key": None}, NOTFOUND)
    dims = pool_dims(provider(monkeypatch))
    assert dims["subscription_sockets"] == "2"
    assert Decimal(dims["subscription_list_eur_year"]) == 1100
