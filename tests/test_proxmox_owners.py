"""owner allocation on proxmox: flat tags + pools -> owner dimensions, routing, showback"""

from __future__ import annotations

from decimal import Decimal

import pytest

from clont.channels.routing import event_owner
from clont.core.models import Cloud
from clont.events.models import Event, EventSeverity
from clont.finops.base import FinOpsTuning
from clont.finops.onprem.costs import OnPremCostCollector, record_tags
from clont.finops.onprem.waste import OnPremWasteCollector
from clont.finops.showback import UNATTRIBUTED, showback
from clont.providers.onprem.inventory import (
    DEFAULT_TAG_KEYS,
    Pool,
    Vm,
    owner_tags,
    split_tag,
    vm_place,
)
from clont.providers.onprem.provider import OnPremProvider
from tests.test_proxmox_inventory import (
    PERIOD,
    SECRET,
    FakeApi,
    ProxmoxInventory,
    api,
    site_config,
)


def tagged_api():
    """the canned cluster, with tags and pools as pve 9 sends them on /cluster/resources:
    one `;`-joined string, absent when a guest has none, `pool` only on pool members"""
    data = api()
    rows = {row["vmid"]: row for row in data["/cluster/resources"]}
    rows[100] |= {"tags": "owner-alice;env-prod;web", "pool": "payments"}
    rows[101] |= {"tags": "team-data;cost-center-42"}
    rows[200] |= {"pool": "infra"}
    # 102 (template) and 103 (offline node) carry nothing
    return data


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi(tagged_api())
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    return found


@pytest.fixture
def provider(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    return OnPremProvider("lab", site_config(usage_window_days=7))


def vms(provider) -> dict[str, Vm]:
    return {vm.name: vm for vm in provider.inventory().vms()}


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("owner-alice", ("owner", "alice")),
        ("team_web", ("team", "web")),
        ("env.prod", ("env", "prod")),
        ("app+billing", ("app", "billing")),
        # longest key first: not cost=center-42
        ("cost-center-42", ("cost-center", "42")),
        # the key is matched case-blind, the value keeps its case
        ("Owner-Alice", ("owner", "Alice")),
        # no known key: kept whole, never a made-up key
        ("web", ("web", "")),
        ("backup-daily", ("backup-daily", "")),
        # a key with nothing after it is a plain tag
        ("team-", ("team-", "")),
        ("team", ("team", "")),
    ],
)
def test_split_tag(tag, expected):
    assert split_tag(tag, DEFAULT_TAG_KEYS) == expected


def test_owner_tags_takes_every_separator_pve_has_used():
    # the api joins with `;`, older configs and the gui accept `,` and spaces too
    raw = "owner-alice; env-prod,web  team-x"
    assert owner_tags(raw, DEFAULT_TAG_KEYS) == (
        ("env", "prod"), ("owner", "alice"), ("team", "x"), ("web", ""),
    )


def test_owner_tags_adds_the_pool_and_drops_duplicates():
    assert owner_tags("env-prod;env-prod", DEFAULT_TAG_KEYS, "payments") == (
        ("env", "prod"), ("pool", "payments"),
    )
    assert owner_tags(None, DEFAULT_TAG_KEYS) == ()


def test_a_key_list_from_yaml_is_trimmed():
    assert split_tag("owner-alice", [" Owner ", ""]) == ("owner", "alice")


def test_pool_membership_beats_a_pool_tag():
    # an operator who lists `pool` as a key and also tags `pool-old`: the real pool wins,
    # or showback and routing would each pick one of two values
    keys = (*DEFAULT_TAG_KEYS, "pool")
    assert owner_tags("pool-old;env-prod", keys, "payments") == (
        ("env", "prod"), ("pool", "payments"),
    )
    # no membership: the tag is all there is, so it stays
    assert owner_tags("pool-old", keys) == (("pool", "old"),)


def test_the_collector_reads_tags_and_pools_off_the_resource_row(provider, fake):
    found = vms(provider)
    assert found["web-01"].tags == (
        ("env", "prod"), ("owner", "alice"), ("pool", "payments"), ("web", ""),
    )
    assert found["web-01"].pool == "payments"
    assert found["db-01"].tags == (("cost-center", "42"), ("team", "data"))
    assert found["dns-01"].tags == (("pool", "infra"),)
    # proxmox reads tags, so an untagged guest is () and counts as unattributed, not None
    assert found["tmpl-debian"].tags == ()
    # the offline node's guest is listed by the cluster, its tags come with the row
    assert found["old-03"].tags == ()
    # no extra call: tags and pools ride on the one /cluster/resources read
    assert not any("/pools" in r["path"] for r in fake.requests)


def test_custom_tag_keys(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    custom = OnPremProvider("lab", site_config(tag_keys=["web"]))
    found = vms(custom)
    # owner is no longer a key, web is (and a bare `web` stays a plain tag)
    assert ("owner-alice", "") in found["web-01"].tags
    assert ("web", "") in found["web-01"].tags


def test_the_pool_goes_before_the_cluster_in_place():
    pool = Pool("lab-pve", "cluster", None, (), (), ())
    vm = Vm("qemu/1", "a", "pve-1", True, False, 1, Decimal(1), Decimal(1), Decimal(1),
            pool="payments")
    assert vm_place(vm, pool) == ("pool/payments", "lab-pve")
    plain = Vm("qemu/2", "b", "pve-1", True, False, 1, Decimal(1), Decimal(1), Decimal(1))
    assert vm_place(plain, pool) == ("lab-pve",)


def _owner(resource) -> str | None:
    event = Event(
        key="k", severity=EventSeverity.WARN, domain="finops", cloud=Cloud.ONPREM,
        title="t", message="m", resource=resource,
    )
    return event_owner(event, ["team", "owner"])


def test_cost_records_carry_the_tags_and_route_by_owner(provider):
    records = {
        r.resource.resource_id: r
        for r in OnPremCostCollector(provider).collect(PERIOD)
        if r.service == "vm"
    }
    web = records["web-01"]
    assert web.tags == {"owner": "alice", "env": "prod", "pool": "payments"}
    assert _owner(web.resource) == "alice"
    # no owner tag: routing falls back to the pool, the tenant
    assert _owner(records["dns-01"].resource) == "infra"
    # nothing at all: the cluster, as before
    assert _owner(records["tmpl-debian"].resource) == "lab-pve"
    assert records["tmpl-debian"].tags == {}


def test_showback_splits_spend_by_owner_and_names_the_untagged_share(provider):
    records = OnPremCostCollector(provider).collect(PERIOD)
    vm_total = sum(r.cost.amount for r in records if r.service == "vm")
    [report] = showback(records, ("owner",))
    lines = {line.value: line.amount for line in report.lines}
    assert set(lines) == {"alice", UNATTRIBUTED}
    # headroom is idle iron, not a resource, so it carries no tags and is not in here
    assert report.total == vm_total.quantize(Decimal("0.01"))
    web = next(r for r in records if r.resource and r.resource.resource_id == "web-01")
    assert lines["alice"] == web.cost.amount.quantize(Decimal("0.01"))
    assert report.unattributed == report.total - lines["alice"]


def test_a_required_tag_keeps_the_operators_spelling(provider):
    tuning = FinOpsTuning(required_tags=("Owner", "pool"))
    records = OnPremCostCollector(provider, tuning).collect(PERIOD)
    web = next(r for r in records if r.resource and r.resource.resource_id == "web-01")
    assert web.tags["Owner"] == "alice"
    reports = {r.key: r for r in showback(records, tuning.required_tags)}
    assert {line.value for line in reports["Owner"].lines} == {"alice", UNATTRIBUTED}
    assert {line.value for line in reports["pool"].lines} == {"payments", "infra", UNATTRIBUTED}


def test_a_collector_that_reads_no_tags_stays_out_of_showback():
    # vsphere vms are tags=None until that collector reads them: skipped, not untagged
    assert record_tags(None, ("owner",)) is None
    assert record_tags((), ("owner",)) == {}
    # a plain tag has no value, so it is not an owner dimension
    assert record_tags((("web", ""), ("owner", "a")), ()) == {"owner": "a"}


def test_findings_carry_the_tags_of_their_vm(provider):
    recs = OnPremWasteCollector(provider).recommendations(PERIOD)
    stopped = [r for r in recs if r.kind == "stopped-vm" and r.resource.resource_id == "db-01"]
    assert stopped, [(r.kind, r.resource.resource_id) for r in recs]
    assert dict(stopped[0].resource.tags)["team"] == "data"
    assert _owner(stopped[0].resource) == "data"
