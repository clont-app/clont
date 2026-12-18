"""the lxc cpu rule: a container that sets no core limit may use every core of its node,
which is what pve reports as its cpus. it holds none of them, so it is billed on its p95
cores when measured and on ram and disk only before that, and says which"""

from __future__ import annotations

from decimal import Decimal

import pytest

from clont.finops.base import FinOpsTuning
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.rates import allocate
from clont.finops.onprem.waste import OnPremWasteCollector, usage_findings
from clont.providers.onprem.provider import OnPremProvider
from clont.providers.onprem.proxmox import ProxmoxInventory, _guest_cpu
from tests.test_proxmox_inventory import (
    GIB,
    PERIOD,
    POOL_MONTHLY,
    SECRET,
    FakeApi,
    read,
    rrd,
    site_config,
)

CT = "lxc/200"
CT_CONFIG = "/nodes/pve-2/lxc/200/config"
CT_RRD = "/nodes/pve-2/lxc/200/rrddata"
NODE_CPUS = 8  # pve-2's, what pve reports as an unlimited container's cpus


def no_limit(fake, *, cpu=None, mem=128 * 1024**2, cpulimit=None):
    """dns-01 with its `cores` line gone. cpu: the rrd fraction of its cpus, measured"""
    config = dict(fake.data[CT_CONFIG])
    config.pop("cores")
    if cpulimit is not None:
        config["cpulimit"] = cpulimit
    fake.data[CT_CONFIG] = config
    row = next(r for r in fake.data["/cluster/resources"] if r["id"] == CT)
    row["maxcpu"] = float(cpulimit) if cpulimit else NODE_CPUS
    if cpu is not None:
        fake.data[CT_RRD] = rrd(56, cpu, mem, 512 * 1024**2)


def ct(site):
    return next(vm for vm in site.vms() if vm.uid == CT)


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi()
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    return found


@pytest.fixture
def provider(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    return OnPremProvider("lab", site_config(usage_window_days=7))


def record(provider, name="dns-01"):
    records = OnPremCostCollector(provider).collect(PERIOD)
    return next(r for r in records if r.resource and r.resource.resource_id == name)


@pytest.mark.parametrize(
    ("config", "row", "want"),
    [
        ({"cores": 2}, {"maxcpu": 2}, (2, None, False)),
        ({"cores": 2, "cpulimit": "0.5"}, {"maxcpu": 2}, (2, None, False)),
        ({"cpulimit": "1.5"}, {"maxcpu": 1.5}, (2, Decimal("1.5"), False)),
        # pve's maxcpu is 0.5 here, which an int would read as no cpu at all
        ({"cpulimit": "0.5"}, {"maxcpu": 0.5}, (1, Decimal("0.5"), False)),
        ({"cpulimit": "0"}, {"maxcpu": 8}, (8, None, True)),
        ({"memory": 512}, {"maxcpu": 8}, (8, None, True)),
        ({"cpulimit": "lots"}, {"maxcpu": 8}, (8, None, True)),
        # no config read: the cluster's number, as before
        ({}, {"maxcpu": 8}, (8, None, False)),
    ],
)
def test_guest_cpu_reads_cores_then_cpulimit_then_nothing(config, row, want):
    assert _guest_cpu("lxc", config, row) == want


def test_a_qemu_vm_is_always_its_vcpu():
    assert _guest_cpu("qemu", {"cores": 2, "sockets": 2}, {"maxcpu": 4}) == (4, None, False)


def test_an_lxc_with_cores_is_billed_as_before(fake):
    site, _ = read()
    vm = ct(site)
    assert (vm.vcpu, vm.cpu_limit, vm.cpu_unbounded) == (1, None, False)
    assert vm.provisioned()["vcpu"] == Decimal(1)
    assert vm.cpu_rule(measured=False) is None


def test_no_limit_and_no_history_bills_ram_and_disk_only(fake, provider):
    no_limit(fake)
    site, _ = read()
    vm = ct(site)
    assert vm.cpu_unbounded and vm.vcpu == NODE_CPUS and not vm.incomplete
    assert vm.provisioned()["vcpu"] == 0

    rec = record(provider)
    assert rec.dimensions["cpu_rule"] == "ram+disk"
    assert rec.dimensions["billed_vcpu"] == "0"
    # what pve says it may use stays on the record
    assert rec.dimensions["vcpu"] == str(NODE_CPUS)
    assert rec.dimensions["measured"] == "no"


def test_the_cost_is_ram_and_disk_at_the_pool_rates(fake, provider):
    no_limit(fake)
    rec = record(provider)
    pool = provider.inventory().pools[0]
    result = allocate(pool.allocation_payload(provider.site.card_for(pool.key, pool.name)))
    rates, hours = result["rates"], result["hours_per_month"]
    vm = ct(provider.inventory())
    monthly = (
        float(vm.ram_gib) * rates["ram_gib_hour"] * hours
        + float(vm.committed_gib) * rates["storage_gib_month"]
    )
    assert result["vms"][CT]["provisioned"] == pytest.approx(monthly)
    assert float(rec.cost.amount) == pytest.approx(monthly * 24 / hours, abs=0.01)


def test_before_the_rule_it_was_priced_on_the_whole_node(fake, provider):
    # the bug this fixes, pinned: 8 cores for a dns container
    no_limit(fake)
    unlimited = ct(provider.inventory())
    as_before = Decimal(unlimited.vcpu)
    assert as_before == NODE_CPUS and unlimited.billed_vcpu() == 0


def test_no_limit_measured_bills_its_p95_cores(fake, provider):
    # 5% of the node's 8 cores, every slot
    no_limit(fake, cpu=0.05)
    site = provider.inventory()
    row = site.usage[CT]
    assert row.vcpu == Decimal("0.4")
    vm = ct(site)
    assert vm.provisioned(row.vcpu)["vcpu"] == Decimal("0.4")

    rec = record(provider)
    assert rec.dimensions["cpu_rule"] == "p95"
    assert rec.dimensions["billed_vcpu"] == "0.4"
    # billed on what it used, so no cpu waste: only ram it reserved and didn't touch
    pool = site.pools[0]
    result = allocate(
        pool.allocation_payload(provider.site.card_for(pool.key, pool.name), site.usage)
    )
    rates, hours = result["rates"], result["hours_per_month"]
    ram_waste = float(vm.ram_gib - row.ram_gib) * rates["ram_gib_hour"] * hours
    assert result["vms"][CT]["waste"] == pytest.approx(ram_waste)


def test_the_overcommit_counts_what_it_holds_not_the_node(fake, provider):
    site = provider.inventory()
    pool = site.pools[0]
    card = provider.site.card_for(pool.key, pool.name)
    with_cores = allocate(pool.allocation_payload(card))["overcommit"]["vcpu"]
    no_limit(fake)
    provider._last = None
    site = provider.inventory()
    pool = site.pools[0]
    without = allocate(pool.allocation_payload(card))["overcommit"]["vcpu"]
    # the one core it had is gone, and the node's eight never came
    capacity = float(pool.capacity()["vcpu"])
    assert with_cores - without == pytest.approx(1 / capacity)


def test_a_cpulimit_is_billed_as_its_fraction(fake, provider):
    # pve measures the container against its cpulimit: half of 1.5 cores
    no_limit(fake, cpu=0.5, cpulimit="1.5")
    site = provider.inventory()
    vm = ct(site)
    assert (vm.vcpu, vm.cpu_limit, vm.cpu_unbounded) == (2, Decimal("1.5"), False)
    assert site.usage[CT].vcpu == Decimal("0.75")
    rec = record(provider)
    assert rec.dimensions["cpu_rule"] == "cpulimit"
    assert rec.dimensions["billed_vcpu"] == "1.5"


def findings(fake, provider, **tuning):
    site = provider.inventory()
    pool = site.pools[0]
    priced = allocate(
        pool.allocation_payload(provider.site.card_for(pool.key, pool.name), site.usage)
    )
    found = usage_findings(pool, priced, site.usage, FinOpsTuning(**tuning))
    return {f.resource_id: f for f in found}, priced


def test_idle_on_a_node_wide_share_is_judged_per_core(fake, provider):
    # 0.04 cores and a quarter of its ram: idle by a 1-vcpu vm's yardstick
    no_limit(fake, cpu=0.005, mem=64 * 1024**2)
    found, priced = findings(fake, provider, onprem_min_savings_usd=0)
    idle = found["dns-01"]
    assert idle.kind == "idle-vm"
    assert "0.04 cores (no core limit)" in idle.summary
    assert "the 0.04 cores it is billed for" in idle.summary
    # the saving is what it is billed, not eight cores
    hours = priced["hours_per_month"]
    rates = priced["rates"]
    vm = ct(provider.inventory())
    held = 0.04 * rates["vcpu_hour"] * hours + float(vm.ram_gib) * rates["ram_gib_hour"] * hours
    assert float(idle.monthly) == pytest.approx(held, rel=0.01)


def test_half_a_core_of_a_big_node_is_not_idle(fake, provider):
    # 0.5 cores is 6% of the node's 8, and under 1% of a 64-core one: still busy
    no_limit(fake, cpu=0.0625, mem=64 * 1024**2)
    found, _ = findings(fake, provider, onprem_min_savings_usd=0, idle_cpu_pct=10.0)
    assert "dns-01" not in found
    # the same use on 8 cores it holds is 6% of them, which is idle
    fake.data[CT_CONFIG]["cores"] = NODE_CPUS
    provider._last = None
    found, _ = findings(fake, provider, onprem_min_savings_usd=0, idle_cpu_pct=10.0)
    assert found["dns-01"].kind == "idle-vm"


def test_rightsize_moves_only_its_ram(fake, provider):
    # busy cpu, an eighth of its 512 MiB ram: the ram is what it holds for nothing.
    # whole GiB is the floor, so give it 4 GiB to shrink from
    row = next(r for r in fake.data["/cluster/resources"] if r["id"] == CT)
    row["maxmem"] = 4 * GIB
    no_limit(fake, cpu=0.25, mem=512 * 1024**2)
    fake.data[CT_RRD] = rrd(56, 0.25, 512 * 1024**2, 4 * GIB)
    found, priced = findings(fake, provider, onprem_min_savings_usd=0)
    fit = found["dns-01"]
    assert fit.kind == "rightsize-vm"
    assert "on 4 GiB (no core limit)" in fit.summary
    assert "— 1 GiB (no core limit) leaves" in fit.summary
    rates, hours = priced["rates"], priced["hours_per_month"]
    assert float(fit.monthly) == pytest.approx(3 * rates["ram_gib_hour"] * hours)


def test_no_rightsize_when_only_its_cpu_could_move(fake, provider):
    no_limit(fake, cpu=0.01, mem=480 * 1024**2)
    found, _ = findings(fake, provider, onprem_min_savings_usd=0, idle_cpu_pct=0.0)
    assert "dns-01" not in found


def test_a_cpulimit_container_can_be_shrunk_to_whole_cores(fake, provider):
    # 0.15 of 1.5 cores used, 80% target: one core is enough
    no_limit(fake, cpu=0.1, mem=480 * 1024**2, cpulimit="1.5")
    found, priced = findings(fake, provider, onprem_min_savings_usd=0, idle_cpu_pct=0.0)
    fit = found["dns-01"]
    assert "on 1.5 vcpu /" in fit.summary
    assert "— 1 vcpu" in fit.summary
    rates, hours = priced["rates"], priced["hours_per_month"]
    assert float(fit.monthly) == pytest.approx(0.5 * rates["vcpu_hour"] * hours)


def test_the_waste_pass_runs_with_an_unlimited_container(fake, provider):
    no_limit(fake, cpu=0.05)
    kinds = {rec.kind for rec in OnPremWasteCollector(provider).recommendations(PERIOD)}
    assert "rightsize-vm" in kinds


def test_vms_on_whole_vcpu_carry_no_cpu_rule(fake, provider):
    records = OnPremCostCollector(provider).collect(PERIOD)
    for rec in records:
        if rec.service == "vm":
            assert "cpu_rule" not in rec.dimensions, rec.resource.resource_id
    assert sum(float(r.cost.amount) for r in records) == pytest.approx(
        POOL_MONTHLY * 24 / 730, abs=0.05
    )


def test_the_cost_pass_logs_the_rule(fake, provider, caplog):
    no_limit(fake)
    with caplog.at_level("INFO"):
        OnPremCostCollector(provider).collect(PERIOD)
    assert "1 lxc with no core limit" in caplog.text
    assert "on ram and disk only until measured: dns-01" in caplog.text
