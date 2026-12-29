"""The waste pass: one inventory snapshot in, priced findings out.

The rates themselves are already covered by the golden tables, so what is tested here is
what this layer decides: which things count as waste at all, that the money comes off the
operator's own card (and is therefore *not* flagged approximate), and that every
threshold can actually silence a finding.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from clont.core.models import Cloud, Period
from clont.finops.base import FinOpsTuning
from clont.finops.onprem.config import OnPremSite
from clont.finops.onprem.waste import OnPremWasteCollector, site_storage_rate, snapshot_findings
from clont.providers.onprem.inventory import CloneHistory, Datastore, Pool, build_site
from clont.providers.onprem.metrics import Usage

GIB = 1024**3
PERIOD = Period(start=date(2026, 10, 1), end=date(2026, 10, 4))

# one cluster of two identical hosts: 16 cores, 128 gib, one 2000 gib san, $7300 a month
# -> $0.73 per gib-month of storage, and cpu+ram carry 0.8 of the pool between them
CLUSTERS = {
    "vim.ClusterComputeResource:domain-c7": {
        "name": "prod",
        "host": ["vim.HostSystem:host-1", "vim.HostSystem:host-2"],
    }
}

HOSTS = {
    "vim.HostSystem:host-1": {
        "name": "esx-01",
        "hardware.cpuInfo.numCpuCores": 8,
        "hardware.memorySize": 64 * GIB,
        "runtime.powerState": "poweredOn",
        "datastore": ["vim.Datastore:ds-1"],
        "vm": ["vim.VirtualMachine:vm-10", "vim.VirtualMachine:vm-11"],
    },
    # same iron, powered on, nothing on it: the zombie
    "vim.HostSystem:host-2": {
        "name": "esx-02",
        "hardware.cpuInfo.numCpuCores": 8,
        "hardware.memorySize": 64 * GIB,
        "runtime.powerState": "poweredOn",
        "datastore": ["vim.Datastore:ds-1"],
    },
}

DATASTORES = {
    "vim.Datastore:ds-1": {
        "name": "san-01",
        "summary.capacity": 2000 * GIB,
        "summary.freeSpace": 1500 * GIB,  # 500 gib used, and the vms claim 160 of it
        "summary.uncommitted": 0,
    }
}

VMS = {
    "vim.VirtualMachine:vm-10": {
        "name": "app-01",
        "runtime.host": "vim.HostSystem:host-1",
        "runtime.powerState": "poweredOn",
        "config.hardware.numCPU": 4,
        "config.hardware.memoryMB": 8192,
        "summary.storage.committed": 60 * GIB,
        "summary.storage.uncommitted": 0,
    },
    "vim.VirtualMachine:vm-11": {
        "name": "old-01",
        "runtime.host": "vim.HostSystem:host-1",
        "runtime.powerState": "poweredOff",
        "config.hardware.numCPU": 4,
        "config.hardware.memoryMB": 8192,
        "summary.storage.committed": 100 * GIB,
        "summary.storage.uncommitted": 0,
    },
}

CARD = {
    "rate_card": {"hardware_amortization": 7300},
    "weights": {"cpu": 0.5, "ram": 0.3, "storage": 0.2},
}
STORAGE_RATE = 7300 * 0.2 / 2000  # $0.73 per gib-month


class FakeProvider:
    cloud = Cloud.ONPREM
    alias = "dc1"

    def __init__(self, site, inventory):
        # as the real one hands it out once it read the pools
        self.site = site.spread(inventory.pools)
        self._inventory = inventory

    def inventory(self, *, refresh: bool = False):
        return self._inventory


def inventory(clusters=None, hosts=None, datastores=None, vms=None):
    return build_site(
        CLUSTERS if clusters is None else clusters,
        HOSTS if hosts is None else hosts,
        DATASTORES if datastores is None else datastores,
        VMS if vms is None else vms,
    )


def advise(inv=None, tuning=None, site=None):
    provider = FakeProvider(site or OnPremSite(**CARD), inv or inventory())
    recs = OnPremWasteCollector(provider, tuning).recommendations(PERIOD)
    return {rec.kind: rec for rec in recs}, recs


# app-01 is the only running vm: 4 vcpu of a 16-core pool, 8 of 128 gib
VCPU_MONTH = 7300 * 0.5 / 16   # $228.125 a vcpu
RAM_MONTH = 7300 * 0.3 / 128   # $17.109375 a gib


def measured(cpu_pct, ram_pct, inv=None, samples=48):
    """One measured row for app-01, the way the perf pass would hand it over."""
    inv = inv or inventory()
    inv.usage["vim.VirtualMachine:vm-10"] = Usage(
        vcpu=Decimal(4) * Decimal(str(cpu_pct)) / 100,
        ram_gib=Decimal(8) * Decimal(str(ram_pct)) / 100,
        cpu_pct=Decimal(str(cpu_pct)),
        ram_pct=Decimal(str(ram_pct)),
        samples=samples,
    )
    return inv


def test_an_unmeasured_vm_gets_no_idle_or_rightsize_advice():
    # the whole reason these kinds waited for the perf pass: provisioned says nothing here
    _, recs = advise()
    assert {rec.kind for rec in recs} & {"idle-vm", "rightsize-vm"} == set()


def test_an_idle_vm_hands_back_cpu_and_ram_but_keeps_its_disk():
    found, _ = advise(measured(2, 10))
    idle = found["idle-vm"]
    assert idle.resource.resource_id == "app-01"
    assert float(idle.estimated_savings.amount) == pytest.approx(
        4 * VCPU_MONTH + 8 * RAM_MONTH, abs=0.01
    )
    # switching it off does not delete the disk, so that money is not in the figure
    assert "disk stays" in idle.summary
    assert idle.approximate is False


def test_quiet_cpu_at_busy_ram_is_not_idle():
    # a cache: 2% cpu, 85% ram. "switch it off" would be wrong advice
    found, _ = advise(measured(2, 85))
    assert "idle-vm" not in found
    # it is still oversized on cpu, and only on cpu
    assert float(found["rightsize-vm"].estimated_savings.amount) == pytest.approx(
        3 * VCPU_MONTH, abs=0.01
    )


def test_an_oversized_vm_is_sized_to_its_peak_plus_headroom():
    found, _ = advise(measured(40, 50))
    fit = found["rightsize-vm"]
    # p95 1.6 vcpu / 4 gib at a 70% target -> 3 vcpu and 6 gib, both rounded up
    assert float(fit.estimated_savings.amount) == pytest.approx(
        1 * VCPU_MONTH + 2 * RAM_MONTH, abs=0.01
    )
    assert "3 vcpu / 6 GiB" in fit.summary


def test_a_vm_already_near_the_target_yields_nothing():
    # 80% cpu / 90% ram: rounded up with headroom it needs more than it has, so no finding
    found, _ = advise(measured(80, 90))
    assert "rightsize-vm" not in found
    assert "idle-vm" not in found


def test_a_zero_saving_rightsize_is_dropped_even_with_no_floor():
    # free iron: a card that charges nothing for cpu or ram makes every shrink worth $0
    site = OnPremSite(
        rate_card={"hardware_amortization": 7300},
        weights={"cpu": 0.0, "ram": 0.0, "storage": 1.0},
    )
    found, _ = advise(measured(40, 50), FinOpsTuning(onprem_min_savings_usd=0.0), site=site)
    assert "rightsize-vm" not in found


def test_a_vm_is_never_both_idle_and_oversized():
    found, _ = advise(measured(2, 10))
    assert "rightsize-vm" not in found


def test_the_target_decides_how_much_comes_back():
    # at a 100% target the peak is the size: 2 vcpu / 4 gib, so one more vcpu comes back
    tuning = FinOpsTuning(onprem_rightsize_target_pct=100.0)
    found, _ = advise(measured(40, 50), tuning)
    assert float(found["rightsize-vm"].estimated_savings.amount) == pytest.approx(
        2 * VCPU_MONTH + 4 * RAM_MONTH, abs=0.01
    )


def test_an_oversubscribed_pool_hands_back_iron_not_allocations():
    # 60 vcpu on 16 cores is 3.75:1 (the powered-off vm reserves no cpu), so switching the
    # vm off frees 16 cores and not 60. ram sits at half of capacity and is not scaled -
    # that slack is headroom, as it is in every other test in this file
    vms = {
        uid: (
            {**row, "config.hardware.numCPU": 60, "config.hardware.memoryMB": 64 * 1024}
            if uid == "vim.VirtualMachine:vm-10"
            else row
        )
        for uid, row in VMS.items()
    }
    inv = inventory(vms=vms)
    inv.usage["vim.VirtualMachine:vm-10"] = Usage(
        vcpu=Decimal("1.2"),
        ram_gib=Decimal("6.4"),
        cpu_pct=Decimal(2),
        ram_pct=Decimal(10),
        samples=48,
    )
    found, _ = advise(inv)
    assert float(found["idle-vm"].estimated_savings.amount) == pytest.approx(
        60 / 3.75 * VCPU_MONTH + 64 * RAM_MONTH, abs=0.01
    )


def test_the_savings_floor_silences_a_measured_finding_too():
    tuning = FinOpsTuning(onprem_min_savings_usd=10_000.0)
    found, _ = advise(measured(2, 10), tuning)
    assert "idle-vm" not in found


def test_a_stopped_vm_is_billed_for_its_disk_and_nothing_else():
    found, _ = advise()
    stopped = found["stopped-vm"]
    assert stopped.resource.resource_id == "old-01"
    assert float(stopped.estimated_savings.amount) == pytest.approx(100 * STORAGE_RATE, abs=0.01)
    # its ram went back to the pool, so it must not be charged for it
    assert "ram is back in the pool" in stopped.summary


def test_the_operators_own_card_is_not_a_ballpark():
    found, _ = advise()
    assert found["stopped-vm"].approximate is False
    assert found["stopped-vm"].priced_region == "prod"
    # the leftovers have no pool, so they are priced at the site mean and say so
    assert found["unaccounted-storage"].approximate is True
    assert found["unaccounted-storage"].priced_region == "site"


def test_a_running_vm_is_never_a_finding():
    _, recs = advise()
    assert "app-01" not in {rec.resource.resource_id for rec in recs}


def test_a_zombie_host_costs_its_share_of_the_pool():
    found, _ = advise()
    zombie = found["zombie-host"]
    assert zombie.resource.resource_id == "esx-02"
    # half the cores and half the ram of the pool: 7300 * (0.5*0.5 + 0.3*0.5)
    assert float(zombie.estimated_savings.amount) == pytest.approx(7300 * 0.4, abs=0.01)
    # the datastores stay whether the host does or not
    assert "burning power" in zombie.summary


def test_a_host_with_only_a_stopped_vm_is_still_a_zombie():
    # old-01 is powered off, so host-1 carries no load either
    hosts = {
        key: {**props, "vm": ["vim.VirtualMachine:vm-11"]} if key.endswith("host-1") else props
        for key, props in HOSTS.items()
    }
    only_stopped = {"vim.VirtualMachine:vm-11": VMS["vim.VirtualMachine:vm-11"]}
    _, recs = advise(inventory(hosts=hosts, vms=only_stopped))
    zombies = {r.resource.resource_id for r in recs if r.kind == "zombie-host"}
    assert zombies == {"esx-01", "esx-02"}


def test_a_switched_off_host_is_a_different_finding_than_a_zombie():
    hosts = {
        key: ({**props, "runtime.powerState": "poweredOff"} if key.endswith("host-2") else props)
        for key, props in HOSTS.items()
    }
    found, _ = advise(inventory(hosts=hosts))
    assert "zombie-host" not in found
    off = found["powered-off-host"]
    # capacity counts installed iron, so the pool's rates already charge for it
    assert float(off.estimated_savings.amount) == pytest.approx(7300 * 0.4, abs=0.01)
    assert "still in the capex" in off.summary


def test_a_template_is_its_own_kind_so_it_can_be_ignored_wholesale():
    vms = {
        **VMS,
        "vim.VirtualMachine:vm-12": {
            "name": "golden-ubuntu",
            "runtime.host": "vim.HostSystem:host-1",
            "runtime.powerState": "poweredOff",
            "config.template": True,
            "config.hardware.numCPU": 2,
            "config.hardware.memoryMB": 4096,
            "summary.storage.committed": 40 * GIB,
            "summary.storage.uncommitted": 0,
        },
    }
    hosts = {
        key: ({**props, "vm": [*props["vm"], "vim.VirtualMachine:vm-12"]} if "vm" in props else props)
        for key, props in HOSTS.items()
    }
    found, _ = advise(inventory(hosts=hosts, vms=vms))
    assert found["template-disk"].resource.resource_id == "golden-ubuntu"
    assert float(found["template-disk"].estimated_savings.amount) == pytest.approx(
        40 * STORAGE_RATE, abs=0.01
    )


TEMPLATE = "vim.VirtualMachine:vm-12"
TODAY = datetime(2026, 11, 24, tzinfo=UTC)


def _template_summary(clones):
    vms = {
        **VMS,
        TEMPLATE: {
            "name": "golden-ubuntu",
            "runtime.host": "vim.HostSystem:host-1",
            "runtime.powerState": "poweredOff",
            "config.template": True,
            "config.hardware.numCPU": 2,
            "config.hardware.memoryMB": 4096,
            "summary.storage.committed": 40 * GIB,
            "summary.storage.uncommitted": 0,
        },
    }
    hosts = {
        key: ({**props, "vm": [*props["vm"], TEMPLATE]} if "vm" in props else props)
        for key, props in HOSTS.items()
    }
    inv = replace(inventory(hosts=hosts, vms=vms), clones=clones)
    found, _ = advise(inv)
    rec = found["template-disk"]
    # the verdict is a note, never a price change
    assert float(rec.estimated_savings.amount) == pytest.approx(40 * STORAGE_RATE, abs=0.01)
    return rec.summary


def _history(days=30, **kwargs):
    return CloneHistory(since=TODAY - timedelta(days=days), read_at=TODAY, **kwargs)


def test_a_template_with_no_clone_in_the_history_is_never_cloned():
    summary = _template_summary(_history())
    assert summary.endswith(". never cloned in the last 30 days of event history")


def test_a_cloned_template_names_its_last_clone():
    clones = _history(last_cloned={TEMPLATE: datetime(2026, 11, 20, 13, 5, tzinfo=UTC)})
    summary = _template_summary(clones)
    assert summary.endswith(". last cloned 2026-11-20") and "never" not in summary


def test_a_template_younger_than_the_history_gets_no_verdict():
    plain = _template_summary(None)
    assert "cloned" not in plain
    assert _template_summary(_history(too_young=frozenset({TEMPLATE}))) == plain
    # a week of history is too little to call anything never used
    assert _template_summary(_history(days=3)) == plain


def test_no_history_leaves_the_template_finding_as_it_was():
    # a host agent or a failed read: `clones` stays none, the summary is today's
    assert _template_summary(None) == (
        "golden-ubuntu is a template, still occupying 40 GiB. its ram is back in the "
        "pool, its disk is not"
    )


def test_the_clone_note_is_only_ever_on_templates():
    found, _ = advise(replace(inventory(), clones=_history()))
    assert "cloned" not in found["stopped-vm"].summary


def test_storage_no_vm_accounts_for_is_sized_not_listed():
    found, _ = advise()
    # 500 gib used on the san, 160 gib claimed by the two vms
    gap = found["unaccounted-storage"]
    assert float(gap.estimated_savings.amount) == pytest.approx(340 * STORAGE_RATE, abs=0.01)
    assert "cannot browse a datastore" in gap.summary


def test_the_unaccounted_gap_needs_both_thresholds():
    # the gap is 340 gib and 68% of the used space, so either threshold can silence it
    assert "unaccounted-storage" not in advise(tuning=FinOpsTuning(onprem_unaccounted_min_gib=400))[0]
    assert "unaccounted-storage" not in advise(tuning=FinOpsTuning(onprem_unaccounted_min_pct=80))[0]


def test_a_deduping_array_holds_less_than_the_vms_claim_and_that_is_not_a_finding():
    datastores = {
        "vim.Datastore:ds-1": {**DATASTORES["vim.Datastore:ds-1"], "summary.freeSpace": 1950 * GIB}
    }
    assert "unaccounted-storage" not in advise(inventory(datastores=datastores))[0]


def test_a_dead_arrays_space_is_not_also_counted_as_unaccounted():
    datastores = {
        **DATASTORES,
        "vim.Datastore:ds-2": {
            "name": "old-array",
            "summary.capacity": 500 * GIB,
            "summary.freeSpace": 100 * GIB,  # 400 gib still written on an array nobody mounts
            "summary.uncommitted": 0,
        },
    }
    found, _ = advise(inventory(datastores=datastores))
    # the whole 500 gib already comes back as `unmounted-datastore`, so the 400 written on
    # it must not be offered a second time as leftovers — the gap is the live san's 340
    assert float(found["unaccounted-storage"].estimated_savings.amount) == pytest.approx(
        340 * STORAGE_RATE, abs=0.01
    )


# two clusters, each with its own copy of a name vcenter does not keep unique
TWO_CLUSTERS = {
    **CLUSTERS,
    "vim.ClusterComputeResource:domain-c8": {"name": "dev", "host": ["vim.HostSystem:host-3"]},
}
TWO_CLUSTER_HOSTS = {
    **HOSTS,
    "vim.HostSystem:host-3": {
        "name": "esx-03",
        "hardware.cpuInfo.numCpuCores": 8,
        "hardware.memorySize": 64 * GIB,
        "runtime.powerState": "poweredOn",
        "datastore": ["vim.Datastore:ds-1"],
        "vm": ["vim.VirtualMachine:vm-21"],
    },
}


def test_each_cluster_keeps_its_own_same_named_vm():
    # vcenter holds two `old-01`, one per cluster. deduping on the shown name called them
    # one thing and dropped the second cluster's $73 out of the report
    vms = {
        **VMS,
        "vim.VirtualMachine:vm-21": {
            **VMS["vim.VirtualMachine:vm-11"],
            "runtime.host": "vim.HostSystem:host-3",
        },
    }
    _, recs = advise(inventory(clusters=TWO_CLUSTERS, hosts=TWO_CLUSTER_HOSTS, vms=vms))
    stopped = [rec for rec in recs if rec.kind == "stopped-vm"]
    assert sorted(rec.resource.region for rec in stopped) == ["dev", "prod"]
    assert all(rec.resource.resource_id == "old-01" for rec in stopped)


def test_two_arrays_with_the_same_name_are_two_risks():
    # `LocalDS_0` is the default name in every datacenter, and these are different disks
    datastores = {
        "vim.Datastore:ds-1": {
            **DATASTORES["vim.Datastore:ds-1"],
            "name": "LocalDS_0",
            "summary.uncommitted": 3000 * GIB,
        },
        "vim.Datastore:ds-9": {
            **DATASTORES["vim.Datastore:ds-1"],
            "name": "LocalDS_0",
            "summary.uncommitted": 3000 * GIB,
        },
    }
    hosts = {
        **TWO_CLUSTER_HOSTS,
        "vim.HostSystem:host-3": {
            **TWO_CLUSTER_HOSTS["vim.HostSystem:host-3"],
            "datastore": ["vim.Datastore:ds-9"],
            "vm": [],
        },
    }
    _, recs = advise(inventory(clusters=TWO_CLUSTERS, hosts=hosts, datastores=datastores))
    thin = [rec for rec in recs if rec.kind == "thin-overcommit"]
    assert sorted(rec.resource.region for rec in thin) == ["dev", "prod"]


def test_a_shared_datastore_is_counted_once_across_pools():
    # two clusters mounting the same san: a per-pool subtraction would count it twice and
    # invent a second 500 gib of used space
    clusters = {
        **CLUSTERS,
        "vim.ClusterComputeResource:domain-c8": {"name": "dev", "host": ["vim.HostSystem:host-3"]},
    }
    hosts = {
        **HOSTS,
        "vim.HostSystem:host-3": {
            "name": "esx-03",
            "hardware.cpuInfo.numCpuCores": 8,
            "hardware.memorySize": 64 * GIB,
            "runtime.powerState": "poweredOn",
            "datastore": ["vim.Datastore:ds-1"],
        },
    }
    inv = inventory(clusters=clusters, hosts=hosts)
    gap = advise(inv)[0]["unaccounted-storage"]
    # the gap is still 340 gib, counted off the site's flat list, and the one site card
    # pays for the 2000 gib once
    assert float(gap.estimated_savings.amount) == pytest.approx(340 * STORAGE_RATE, abs=0.01)
    # a card each and both pay for the same 2000 gib, so the site mean is twice a single
    # pool's rate — the array is in two pools' capacity and only exists once
    each = OnPremSite(
        weights=CARD["weights"],
        clusters={name: {"rate_card": CARD["rate_card"]} for name in ("prod", "dev")},
    )
    gap = advise(inv, site=each)[0]["unaccounted-storage"]
    assert float(gap.estimated_savings.amount) == pytest.approx(340 * STORAGE_RATE * 2, abs=0.01)


def test_a_shared_arrays_thin_risk_is_reported_once():
    clusters = {
        **CLUSTERS,
        "vim.ClusterComputeResource:domain-c8": {"name": "dev", "host": ["vim.HostSystem:host-3"]},
    }
    hosts = {
        **HOSTS,
        "vim.HostSystem:host-3": {
            "name": "esx-03",
            "hardware.cpuInfo.numCpuCores": 8,
            "hardware.memorySize": 64 * GIB,
            "runtime.powerState": "poweredOn",
            "datastore": ["vim.Datastore:ds-1"],
        },
    }
    datastores = {
        "vim.Datastore:ds-1": {
            **DATASTORES["vim.Datastore:ds-1"],
            "summary.uncommitted": 3000 * GIB,
        }
    }
    _, recs = advise(inventory(clusters=clusters, hosts=hosts, datastores=datastores))
    # one array, one risk: two clusters mount it and neither can fix it twice
    thin = [rec for rec in recs if rec.kind == "thin-overcommit"]
    assert [rec.resource.resource_id for rec in thin] == ["san-01"]


def test_thin_overcommit_is_a_risk_and_prices_at_zero():
    datastores = {
        "vim.Datastore:ds-1": {
            **DATASTORES["vim.Datastore:ds-1"],
            "summary.uncommitted": 3000 * GIB,  # 3500 promised on 2000
        }
    }
    found, _ = advise(inventory(datastores=datastores))
    thin = found["thin-overcommit"]
    assert thin.estimated_savings.amount == Decimal("0.00")
    assert "1.75x" in thin.summary
    # under the ratio it is normal practice, not a finding
    assert "thin-overcommit" not in advise(
        inventory(datastores=datastores), FinOpsTuning(onprem_thin_overcommit_ratio=2.0)
    )[0]


def test_an_unmounted_datastore_and_an_orphan_vm_land_at_the_site():
    datastores = {
        **DATASTORES,
        "vim.Datastore:ds-2": {
            "name": "old-array",
            "summary.capacity": 500 * GIB,
            "summary.freeSpace": 500 * GIB,
            "summary.uncommitted": 0,
        },
    }
    vms = {
        **VMS,
        "vim.VirtualMachine:vm-99": {
            "name": "lost-01",
            "runtime.powerState": "poweredOff",
            "config.hardware.numCPU": 2,
            "config.hardware.memoryMB": 4096,
            "summary.storage.committed": 80 * GIB,
            "summary.storage.uncommitted": 0,
        },
    }
    found, _ = advise(inventory(datastores=datastores, vms=vms))
    # the site rate is capacity-weighted, and the unmounted array is in no pool's capacity
    assert float(found["unmounted-datastore"].estimated_savings.amount) == pytest.approx(
        500 * STORAGE_RATE, abs=0.01
    )
    assert found["orphan-vm"].resource.resource_id == "lost-01"
    assert found["orphan-vm"].resource.region == "site"
    text = found["unmounted-datastore"].summary
    assert "old-array is likely unused" in text and "before unmounting" in text


def test_the_savings_floor_silences_the_small_stuff():
    found, _ = advise(tuning=FinOpsTuning(onprem_min_savings_usd=10_000))
    # every priced finding is gone, the risk that has no price stays
    assert set(found) == set()


def test_a_pool_nobody_could_price_is_skipped_not_fatal():
    broken = {
        "vim.Datastore:ds-1": {**DATASTORES["vim.Datastore:ds-1"], "summary.capacity": 1 * GIB}
    }
    # one gib of storage still prices; what cannot price is a pool with no datastore at all
    hosts = {key: {**props, "datastore": []} for key, props in HOSTS.items()}
    found, recs = advise(inventory(hosts=hosts, datastores=broken))
    assert recs == []
    assert found == {}


def test_the_site_rate_is_weighted_by_capacity_not_averaged_over_pools():
    small = (_pool("ds-a", 100), _priced(100, 10))
    large = (_pool("ds-b", 900), _priced(900, 1))
    # 1000 gib and 1900 dollars of storage money
    assert site_storage_rate([small, large]) == Decimal("1.9")
    assert site_storage_rate([]) is None


def test_the_site_rate_divides_by_each_array_once():
    san = _pool("ds-shared", 1000)
    priced = _priced(1000, 1)
    # the same san in two pools: $2000 of storage money buys 1000 gib, not 2000
    assert site_storage_rate([(san, priced), (san, priced)]) == Decimal("2")


def _priced(gib: float, rate: float) -> dict:
    return {"capacity": {"storage_gib": gib}, "rates": {"storage_gib_month": rate}}


def _pool(ds_uid: str, gib: int) -> Pool:
    store = Datastore(
        uid=ds_uid, name=ds_uid, capacity_gib=Decimal(gib), free_gib=Decimal(0),
        provisioned_gib=Decimal(gib),
    )
    return Pool(name="p", kind="cluster", datacenter=None, hosts=(), datastores=(store,), vms=())


NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


def _snapped(name="before-upgrade", age=timedelta(days=10), created=None, delta_gib=20, **extra):
    """app-01 with one snapshot holding a `delta_gib` delta, created `age` ago."""
    when = created or datetime.now(UTC) - age
    return {
        **VMS["vim.VirtualMachine:vm-10"],
        "snapshot": {
            "rootSnapshotList": [
                {"snapshot": "vim.vm.Snapshot:snapshot-1", "name": name, "createTime": when}
            ]
        },
        "layoutEx.file": [
            {"key": 1, "type": "diskDescriptor", "size": 0},
            {"key": 2, "type": "diskExtent", "size": 40 * GIB},
            {"key": 3, "type": "diskDescriptor", "size": 0},
            {"key": 4, "type": "diskExtent", "size": delta_gib * GIB},
        ],
        "layoutEx.snapshot": [
            {
                "key": "vim.vm.Snapshot:snapshot-1",
                "disk": [{"key": 2000, "chain": [{"fileKey": [1, 2]}]}],
            }
        ],
        "layoutEx.disk": [
            {"key": 2000, "chain": [{"fileKey": [1, 2]}, {"fileKey": [3, 4]}]}
        ],
        **extra,
    }


def _with(vm_props):
    return inventory(vms={**VMS, "vim.VirtualMachine:vm-10": vm_props})


def test_an_old_snapshot_is_priced_on_its_delta_at_the_pool_rate():
    found, _ = advise(_with(_snapped()))
    snap = found["old-vm-snapshot"]
    assert snap.resource.resource_id == "app-01"
    assert snap.resource.region == "prod"
    assert float(snap.estimated_savings.amount) == pytest.approx(20 * STORAGE_RATE, abs=0.01)
    assert snap.approximate is True
    assert "'before-upgrade' 10 days" in snap.summary
    assert "~20 GiB" in snap.summary
    # the chain breaks if someone removes the deltas by hand
    assert "snapshot manager" in snap.summary
    assert "never remove the delta files" in snap.summary
    assert "likely no longer needed" in snap.summary and "delete" not in snap.summary


def test_a_young_snapshot_is_no_finding():
    found, _ = advise(_with(_snapped(age=timedelta(days=1))))
    assert "old-vm-snapshot" not in found


def test_the_snapshot_age_threshold_is_strictly_older_than():
    vm = build_site({}, {}, {}, {"vm-1": _snapped(created=NOW - timedelta(days=3))}).vms()[0]
    tuning = FinOpsTuning()
    assert snapshot_findings([vm], "prod", Decimal(1), tuning, NOW) == []
    later = NOW + timedelta(seconds=1)
    [finding] = snapshot_findings([vm], "prod", Decimal(1), tuning, later)
    assert finding.kind == "old-vm-snapshot"
    assert finding.monthly == Decimal(20)


def test_the_snapshot_age_threshold_is_configurable():
    vm = build_site({}, {}, {}, {"vm-1": _snapped(created=NOW - timedelta(days=10))}).vms()[0]
    assert snapshot_findings([vm], "p", Decimal(1), FinOpsTuning(onprem_snapshot_max_days=30), NOW) == []
    # 0 is the seeded-run setting: every snapshot is old
    young = build_site({}, {}, {}, {"vm-1": _snapped(created=NOW - timedelta(hours=2))}).vms()[0]
    [finding] = snapshot_findings(
        [young], "p", Decimal(1), FinOpsTuning(onprem_snapshot_max_days=0), NOW
    )
    assert "2 hours" in finding.summary


def test_a_backup_leftover_says_which_tool_left_it():
    found, _ = advise(_with(_snapped(name="VEEAM BACKUP TEMPORARY SNAPSHOT")))
    assert "left behind by veeam" in found["old-vm-snapshot"].summary
    found, _ = advise(_with(_snapped(name="_VCB-BACKUP_")))
    assert "left behind by vcb" in found["old-vm-snapshot"].summary
    found, _ = advise(_with(_snapped(name="before-upgrade")))
    assert "left behind" not in found["old-vm-snapshot"].summary


def test_a_snapshot_of_unknown_size_is_still_reported_as_a_risk():
    props = {k: v for k, v in _snapped().items() if not k.startswith("layoutEx")}
    found, _ = advise(_with(props), tuning=FinOpsTuning(onprem_min_savings_usd=10_000))
    snap = found["old-vm-snapshot"]
    assert snap.estimated_savings.amount == Decimal("0.00")
    assert "unknown size" in snap.summary


def test_consolidation_needed_is_a_risk_at_zero():
    found, _ = advise(_with({**VMS["vim.VirtualMachine:vm-10"], "runtime.consolidationNeeded": True}))
    risk = found["consolidation-needed"]
    assert risk.estimated_savings.amount == Decimal("0.00")
    assert risk.resource.resource_id == "app-01"
    assert "consolidate" in risk.summary
    assert "consolidation-needed" not in advise()[0]


def _stopped_snapped(**extra):
    return {**_snapped(**extra), "runtime.powerState": "poweredOff"}


@pytest.mark.parametrize("template", [False, True])
def test_a_stopped_vms_old_snapshot_is_not_priced_twice(template):
    props = _stopped_snapped(**({"config.template": True} if template else {}))
    _, recs = advise(_with(props))
    app = {r.kind: r for r in recs if r.resource.resource_id == "app-01"}
    disk = app["template-disk" if template else "stopped-vm"]
    snap = app["old-vm-snapshot"]
    # the committed 60 gib already holds the 20 gib delta
    assert float(disk.estimated_savings.amount) == pytest.approx(60 * STORAGE_RATE, abs=0.01)
    assert snap.estimated_savings.amount == Decimal("0.00")
    assert f"already priced in the {disk.kind} finding" in snap.summary
    total = sum(float(r.estimated_savings.amount) for r in app.values())
    assert total == pytest.approx(60 * STORAGE_RATE, abs=0.01)


def test_a_running_vms_old_snapshot_keeps_its_money():
    found, _ = advise(_with(_snapped()))
    assert float(found["old-vm-snapshot"].estimated_savings.amount) > 0


def test_an_orphan_vms_snapshot_is_not_priced_twice():
    vms = {**VMS, "vim.VirtualMachine:vm-99": {**_snapped(), "name": "lost-01"}}
    vms["vim.VirtualMachine:vm-99"].pop("runtime.host")
    found, _ = advise(inventory(vms=vms))
    assert found["old-vm-snapshot"].estimated_savings.amount == Decimal("0.00")
    assert float(found["orphan-vm"].estimated_savings.amount) > 0


def test_an_orphan_vms_snapshot_lands_at_the_site():
    vms = {**VMS, "vim.VirtualMachine:vm-99": {**_snapped(), "name": "lost-01"}}
    vms["vim.VirtualMachine:vm-99"].pop("runtime.host")
    _, recs = advise(inventory(vms=vms))
    snaps = [rec for rec in recs if rec.kind == "old-vm-snapshot"]
    assert [(rec.resource.resource_id, rec.resource.region) for rec in snaps] == [
        ("lost-01", "site")
    ]
