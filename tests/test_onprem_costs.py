"""The emission layer: pools and cards in, `CostRecord`s out.

The arithmetic is already covered by the golden tables (rates, card merge), so what is
tested here is only what the collector itself decides: the day share, one record per vm,
the headroom line that makes a site's total equal what the operator actually pays, and
what happens to a pool that cannot be priced.
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

import pytest

from clont.core.errors import ConfigError
from clont.core.models import Cloud, Period
from clont.finops.guests import GuestStorage
from clont.finops.onprem.config import InventoryConfig, OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.providers.onprem.inventory import build_site
from clont.providers.onprem.metrics import Usage
from clont.providers.onprem.provider import PASS_TTL_SECONDS, OnPremProvider

GIB = 1024**3
DAY = date(2026, 10, 4)
PERIOD = Period(start=date(2026, 10, 1), end=DAY)
DAY_SHARE = 24 / 730

DATACENTERS = {"vim.Datacenter:datacenter-2": {"name": "DC0"}}
ANCESTRY = {"vim.Folder:group-h4": {"name": "host", "parent": "vim.Datacenter:datacenter-2"}}

CLUSTERS = {
    "vim.ClusterComputeResource:domain-c7": {
        "name": "prod",
        "parent": "vim.Folder:group-h4",
        "host": ["vim.HostSystem:host-1"],
    }
}

HOSTS = {
    "vim.HostSystem:host-1": {
        "name": "esx-01",
        "parent": "vim.ClusterComputeResource:domain-c7",
        "hardware.cpuInfo.numCpuCores": 8,
        "hardware.cpuInfo.numCpuThreads": 16,
        "hardware.memorySize": 64 * GIB,
        "runtime.powerState": "poweredOn",
        "datastore": ["vim.Datastore:ds-1"],
        "vm": ["vim.VirtualMachine:vm-10", "vim.VirtualMachine:vm-11"],
    }
}

DATASTORES = {
    "vim.Datastore:ds-1": {
        "name": "local-01",
        "summary.capacity": 1000 * GIB,
        "summary.freeSpace": 500 * GIB,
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
        "summary.storage.uncommitted": 40 * GIB,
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

# 7300/month over 8 cores, 64 gib and 1000 gib: $0.625/vcpu-hour, $0.046875/gib-hour, $1.46/gib-month
CARD = {"rate_card": {"hardware_amortization": 7300}, "weights": {"cpu": 0.5, "ram": 0.3, "storage": 0.2}}
POOL_MONTHLY = 7300


class FakeProvider:
    """An `OnPremProvider` with the vcenter cut out: a pass is handed in, not fetched."""

    cloud = Cloud.ONPREM
    alias = "dc1"

    def __init__(self, site, inventory):
        # as the real one hands it out once it read the pools
        self.site = site.spread(inventory.pools)
        self._inventory = inventory
        self.passes = 0

    def inventory(self, *, refresh: bool = False):
        self.passes += 1
        return self._inventory


def site_inventory(clusters=None, hosts=None, datastores=None, vms=None):
    return build_site(
        CLUSTERS if clusters is None else clusters,
        HOSTS if hosts is None else hosts,
        DATASTORES if datastores is None else datastores,
        VMS if vms is None else vms,
        ANCESTRY,
        DATACENTERS,
    )


def collect(site_config, inventory=None):
    provider = FakeProvider(site_config, inventory or site_inventory())
    return OnPremCostCollector(provider).collect(PERIOD)


@pytest.fixture
def site_config():
    return OnPremSite(**CARD, clusters={"prod": {}})


def by_service(records):
    out: dict[str, list] = {}
    for record in records:
        out.setdefault(record.service, []).append(record)
    return out


def test_one_record_per_vm_plus_headroom(site_config):
    records = by_service(collect(site_config))
    assert {r.resource.resource_id for r in records["vm"]} == {"app-01", "old-01"}
    assert len(records["headroom"]) == 1
    assert all(r.alias == "dc1" and r.cloud == "onprem" for r in records["vm"])
    # stamped on one day, the day the detectors key on
    assert all(r.period == Period(start=DAY, end=DAY) for r in records["vm"])


def test_the_site_total_is_what_the_operator_pays(site_config):
    records = collect(site_config)
    total = sum(float(r.cost.amount) for r in records)
    # the pool costs the same whether it is full or empty, so the vms plus the headroom
    # line have to add back up to it
    assert total == pytest.approx(POOL_MONTHLY * DAY_SHARE)


def test_a_day_is_24_of_730_hours(site_config):
    records = by_service(collect(site_config))
    app = next(r for r in records["vm"] if r.resource.resource_id == "app-01")
    # 4 vcpu + 8 gib while it runs, plus the 60 gib it has written — not the 100 it may
    # grow into, which is nowhere on the operator's invoice
    monthly = 4 * 730 * 0.625 + 8 * 730 * 0.046875 + 60 * 1.46
    assert float(app.cost.amount) == pytest.approx(monthly * DAY_SHARE, abs=0.01)
    assert app.dimensions["disk_gib"] == "60"
    assert app.dimensions["disk_promised_gib"] == "100"
    # cents: the division runs to 28 digits and those end up in a slack message
    assert app.cost.amount == app.cost.amount.quantize(Decimal("0.01"))


def test_a_thin_promise_is_a_risk_and_never_spend(site_config):
    # every disk 2x thin, cpu and ram untouched: the pool must still bill its own card
    thin = {
        key: props | {"summary.storage.uncommitted": props["summary.storage.committed"]}
        for key, props in VMS.items()
    }
    records = collect(site_config, site_inventory(vms=thin))
    assert sum(float(r.cost.amount) for r in records) == pytest.approx(POOL_MONTHLY * DAY_SHARE)
    dims = by_service(records)["headroom"][0].dimensions
    # occupied is what is billed, promised is the number a capacity talk needs
    assert float(dims["overcommit_storage"]) == pytest.approx(160 / 1000)
    assert float(dims["overcommit_storage_promised"]) == pytest.approx(320 / 1000)


def test_two_vms_with_one_name_still_both_get_a_line(site_config):
    # vcenter allows it (different folders), and keying by name would lose a vm's spend
    twins = {
        key: props | {"name": "web-01"} for key, props in VMS.items()
    }
    records = by_service(collect(site_config, site_inventory(vms=twins)))
    assert len(records["vm"]) == 2
    assert {r.resource.resource_id for r in records["vm"]} == {
        "web-01 (vim.VirtualMachine:vm-10)",
        "web-01 (vim.VirtualMachine:vm-11)",
    }
    assert {r.dimensions["moref"] for r in records["vm"]} == set(twins)


def test_a_stopped_vm_is_charged_for_its_disk_only(site_config):
    records = by_service(collect(site_config))
    old = next(r for r in records["vm"] if r.resource.resource_id == "old-01")
    assert old.dimensions["state"] == "stopped"
    assert float(old.cost.amount) == pytest.approx(100 * 1.46 * DAY_SHARE, abs=0.01)


def test_dimensions_carry_the_cluster_and_the_host(site_config):
    records = by_service(collect(site_config))
    app = next(r for r in records["vm"] if r.resource.resource_id == "app-01")
    assert app.dimensions["cluster"] == "DC0/prod"
    assert app.dimensions["host"] == "esx-01"
    assert app.dimensions["vcpu"] == "4"
    assert app.resource.region == "DC0/prod"


def test_the_headroom_record_defends_its_own_numbers(site_config):
    headroom = by_service(collect(site_config))["headroom"][0]
    dims = headroom.dimensions
    assert dims["rate_vcpu_hour"] == "0.625"
    assert dims["rate_storage_gib_month"] == "1.46"
    # the weights are arguable, so they travel next to the rates they produced
    assert dims["weights"] == "cpu=0.5,ram=0.3,storage=0.2"
    assert dims["capacity_vcpu"] == "8"
    assert dims["hosts"] == "1"
    assert dims["vms"] == "2"
    assert float(dims["allocated_ratio"]) < 1


def test_an_overcommitted_pool_has_no_headroom_to_bill(site_config):
    # 2x the iron asked for on every axis: 16 vcpu of 8 cores, 128 of 64 gib, 2000 of 1000
    greedy = {
        f"vim.VirtualMachine:vm-{n}": {
            "name": f"fat-0{n}",
            "runtime.host": "vim.HostSystem:host-1",
            "runtime.powerState": "poweredOn",
            "config.hardware.numCPU": 8,
            "config.hardware.memoryMB": 64 * 1024,
            "summary.storage.committed": 1000 * GIB,
            "summary.storage.uncommitted": 0,
        }
        for n in (20, 21)
    }
    hosts = {"vim.HostSystem:host-1": HOSTS["vim.HostSystem:host-1"] | {"vm": list(greedy)}}
    records = by_service(collect(site_config, site_inventory(hosts=hosts, vms=greedy)))

    headroom = records["headroom"][0]
    assert headroom.cost.amount == Decimal(0)
    assert float(headroom.dimensions["allocated_ratio"]) == pytest.approx(2.0)
    # the money is clamped, the figure is not: -7300 is the overshoot, in the record
    assert float(headroom.dimensions["headroom_monthly"]) == pytest.approx(-POOL_MONTHLY)
    # and the vms are still charged in full - overcommit is reported, never clamped
    charged = sum(float(r.cost.amount) for r in records["vm"])
    assert charged == pytest.approx(2 * POOL_MONTHLY * DAY_SHARE)


def test_a_qualified_cluster_name_wins(site_config):
    # two datacenters may each hold a "prod", so DC0/prod is how they are told apart
    both = OnPremSite(
        **CARD,
        clusters={"prod": {"rate_card": {"hardware_amortization": 100}}, "DC0/prod": {}},
    )
    headroom = by_service(collect(both))["headroom"][0]
    assert headroom.dimensions["pool_monthly"] == "7300"


def test_a_cluster_nobody_priced_gets_the_site_card():
    records = by_service(collect(OnPremSite(**CARD)))
    assert records["headroom"][0].dimensions["pool_monthly"] == "7300"


def test_an_unpriceable_pool_is_skipped_not_fatal(site_config):
    # a second cluster whose host mounts no datastore: storage capacity 0, no rates
    hosts = HOSTS | {
        "vim.HostSystem:host-2": {
            "name": "esx-02",
            "hardware.cpuInfo.numCpuCores": 8,
            "hardware.memorySize": 64 * GIB,
            "runtime.powerState": "poweredOn",
        }
    }
    records = collect(site_config, site_inventory(hosts=hosts))
    assert {r.dimensions["cluster"] for r in records} == {"DC0/prod"}


def test_no_pool_priced_at_all_raises(site_config):
    hosts = {
        "vim.HostSystem:host-2": {
            "name": "esx-02",
            "hardware.cpuInfo.numCpuCores": 8,
            "hardware.memorySize": 64 * GIB,
            "runtime.powerState": "poweredOn",
        }
    }
    with pytest.raises(ConfigError, match="no pool could be priced"):
        collect(site_config, site_inventory(clusters={}, hosts=hosts, vms={}))


def test_recommendations_stay_with_the_waste_collector(site_config):
    provider = FakeProvider(site_config, site_inventory())
    assert OnPremCostCollector(provider).recommendations(PERIOD) == []


# the measured half: the perf pass splits a record, it never changes it

MEASURED = Usage(
    vcpu=Decimal(1),       # 25% of 4
    ram_gib=Decimal(4),    # 50% of 8
    cpu_pct=Decimal(25),
    ram_pct=Decimal(50),
    samples=48,
)


def measured_inventory():
    inv = site_inventory()
    inv.usage["vim.VirtualMachine:vm-10"] = MEASURED
    return inv


def test_a_measured_vm_is_still_billed_what_it_reserved(site_config):
    plain = by_service(collect(site_config))
    split = by_service(collect(site_config, measured_inventory()))
    # the invoice does not shrink because a vm ran quietly, so neither does the record
    assert [r.cost.amount for r in plain["vm"]] == [r.cost.amount for r in split["vm"]]
    assert plain["headroom"][0].cost.amount == split["headroom"][0].cost.amount


def test_the_used_and_wasted_split_rides_along_as_dimensions(site_config):
    records = by_service(collect(site_config, measured_inventory()))
    app = next(r for r in records["vm"] if r.resource.resource_id == "app-01")
    assert app.dimensions["measured"] == "yes"
    assert app.dimensions["used_vcpu"] == "1"
    assert app.dimensions["cpu_pct"] == "25"
    assert app.dimensions["samples"] == "48"
    # 1 vcpu + 4 gib + the same 60 gib of disk, against 4 vcpu + 8 gib + 60 gib
    assert float(app.dimensions["used_monthly"]) == pytest.approx(680.725, abs=0.01)
    assert float(app.dimensions["waste_monthly"]) == pytest.approx(1505.625, abs=0.01)


def test_a_vm_with_no_history_says_so_instead_of_claiming_zero(site_config):
    records = by_service(collect(site_config, measured_inventory()))
    old = next(r for r in records["vm"] if r.resource.resource_id == "old-01")
    assert old.dimensions["measured"] == "no"
    # a 0 here would read as a perfectly idle vm to every detector downstream
    assert not [key for key in old.dimensions if key.startswith("used_")]


def test_the_pool_line_says_how_much_of_it_was_measured(site_config):
    dims = by_service(collect(site_config, measured_inventory()))["headroom"][0].dimensions
    # "40% wasted" off one measured vm out of two is a lie with a number on it
    assert dims["measured_vms"] == "1"
    assert dims["vms"] == "2"
    assert float(dims["total_used_monthly"]) < float(dims["total_provisioned_monthly"])


# the provider: everything that does not need a vcenter on the other end

INVENTORY = {"endpoint": "vc1.dc1", "username": "clont-ro", "password": "s3cret"}


class FakeSession:
    def __init__(self, site, counter, windows, grants=None, denied=()):
        self._site = site
        self._counter = counter
        self._windows = windows
        self.instance_uuid = "uuid-1"
        self._grants = grants
        self._denied = list(denied)
        self.browse_denied: list[str] = []
        self.grant_checks = 0
        self.skipped: frozenset[str] = frozenset()
        self.clones_failed = False
        self.clones_asked: bool | None = None
        self.cns_failed = False
        self.cns_asked: bool | None = None
        self.held: list[str] | None = None

    def write_grants(self):
        return self.held

    def browse_grants(self):
        self.grant_checks += 1
        return self._grants

    def __enter__(self):
        self._counter.append(1)
        return self

    def __exit__(self, *_exc):
        return None

    def site(
        self,
        *,
        usage_window_days=0,
        browse=False,
        browse_skip=frozenset(),
        clones=False,
        cns=False,
        devices=False,
        layout_lag_minutes=None,
    ):
        self._windows.append(usage_window_days)
        self.layout_lag = layout_lag_minutes
        self.devices = devices
        self.clones_asked = clones
        self.cns_asked = cns
        self.cns_failed = cns and getattr(self, "fail_cns", False)
        self.clones_failed = clones and getattr(self, "fail_clones", False)
        self.browsed = browse
        self.skipped = browse_skip
        if browse:
            self.browse_denied = [name for name in self._denied if name not in browse_skip]
        return self._site


def provider_with(
    session_site, clock_value=None, inventory=None, grants=None, denied=(), **site_kwargs
):
    logins: list[int] = []
    windows: list[int] = []
    now = [0.0] if clock_value is None else clock_value
    site = OnPremSite(inventory=inventory or INVENTORY, **(site_kwargs or CARD))
    provider = OnPremProvider("dc1", site, clock=lambda: now[0])
    sessions: list[FakeSession] = []

    def session():
        sessions.append(FakeSession(session_site, logins, windows, grants, denied))
        return sessions[-1]

    provider._session = session
    provider.windows = windows
    provider.sessions = sessions
    return provider, logins, now


def test_a_pass_is_reused_inside_the_ttl():
    provider, logins, now = provider_with(site_inventory())
    provider.inventory()
    provider.inventory()
    assert len(logins) == 1
    # vcenter expires an idle session, so the result is cached and the login is not
    now[0] = 10_000
    provider.inventory()
    assert len(logins) == 2


def test_refresh_ignores_the_cache():
    provider, logins, _ = provider_with(site_inventory())
    provider.inventory()
    provider.inventory(refresh=True)
    assert len(logins) == 2


def test_regions_are_the_pools():
    provider, _, _ = provider_with(site_inventory())
    assert provider.regions() == ["DC0/prod"]


def test_authenticate_records_the_vcenter_id():
    provider, _, _ = provider_with(site_inventory())
    provider.authenticate()
    assert provider.account_id == "uuid-1"


def test_tls_turned_off_is_said_once_not_on_every_login(caplog):
    inventory = INVENTORY | {"verify_ssl": False}
    provider, logins, now = provider_with(site_inventory(), inventory=inventory)
    with caplog.at_level(logging.WARNING):
        provider.authenticate()
        provider.inventory()
        now[0] += PASS_TTL_SECONDS + 1
        provider.inventory()
    assert len(logins) == 3
    assert [m for m in caplog.messages if "tls" in m] == [
        "vsphere tls verification is off for vc1.dc1"
    ]


def test_a_login_that_could_write_is_named_once(caplog):
    provider, _, _ = provider_with(site_inventory())
    with caplog.at_level(logging.WARNING):
        provider.authenticate()
        assert caplog.messages == []
        real = provider._session

        def strong():
            session = real()
            session.held = ["Datastore.FileManagement", "Host.Config.Maintenance", "c", "d"]
            return session

        provider._session = strong
        provider.authenticate()
        provider.inventory()
    assert caplog.messages == [
        "dc1: clont-ro holds more than clont needs: Datastore.FileManagement, "
        "Host.Config.Maintenance, c and 1 more. clont only reads, the Read-Only role is enough"
    ]


def test_preflight_names_a_login_that_sees_nothing():
    provider, _, _ = provider_with(site_inventory(clusters={}, hosts={}, datastores={}, vms={}))
    assert provider.preflight() == ["clont-ro: no cluster or host is visible"]


def test_preflight_is_quiet_when_the_role_is_right():
    provider, _, _ = provider_with(site_inventory())
    assert provider.preflight() == []


def test_the_perf_window_rides_on_the_same_pass():
    provider, logins, _ = provider_with(site_inventory())
    provider.inventory()
    # one login for the inventory and the counters both: the perf read is the expensive
    # half, and paying for it in a second pass would walk the whole vcenter twice
    assert len(logins) == 1
    assert provider.windows == [14]


def test_a_zero_window_reads_no_counters_at_all():
    provider, _, _ = provider_with(site_inventory(), inventory=INVENTORY | {"usage_window_days": 0})
    provider.inventory()
    assert provider.windows == [0]


def test_the_window_cannot_outrun_what_vcenter_keeps():
    # 2-hour rollups live 30 days by default, so a longer ask would silently read short
    with pytest.raises(ValueError, match="usage_window_days"):
        InventoryConfig(endpoint="vc1", username="ro", password="x", usage_window_days=60)


def test_every_attached_guest_is_asked_what_it_holds():
    provider, _, _ = provider_with(site_inventory())
    provider.attach_guest("lab", lambda: GuestStorage(source="lab", detached_gib=Decimal(10)))
    provider.attach_guest("ci", lambda: GuestStorage(source="ci", detached_gib=Decimal(5)))
    assert [held.source for held in provider.guest_storage()] == ["lab", "ci"]


def test_a_guest_that_cannot_be_read_is_dropped_not_raised():
    # one unreachable cluster must not cost the site its whole recommendation pass
    provider, _, _ = provider_with(site_inventory())
    provider.attach_guest("down", lambda: 1 / 0)
    provider.attach_guest("lab", lambda: GuestStorage(source="lab"))
    assert [held.source for held in provider.guest_storage()] == ["lab"]


def test_a_peer_site_is_read_and_a_failed_one_is_none():
    provider, _, _ = provider_with(site_inventory())
    other = site_inventory()
    provider.attach_peer("dc2", lambda: other)
    provider.attach_peer("dc3", lambda: 1 / 0)
    assert provider.peer_sites() == [("dc2", other), ("dc3", None)]


def test_the_cost_pass_never_reads_device_lists():
    from clont.providers.onprem.vsphere import GC_VM_PATHS, VM_PATHS

    assert "config.hardware.device" not in VM_PATHS
    assert "config.hardware.device" in GC_VM_PATHS
    provider, _, _ = provider_with(site_inventory())
    provider.inventory()
    assert provider.sessions[-1].devices is False


def test_the_gc_pass_hands_the_layout_lag_to_the_session():
    provider, _, _ = provider_with(site_inventory())
    provider.browsed_inventory(layout_lag_minutes=10.0)
    assert provider.sessions[-1].layout_lag == 10.0


def test_the_gc_and_peer_passes_read_device_lists():
    provider, _, _ = provider_with(site_inventory())
    provider.browsed_inventory()
    assert provider.sessions[-1].devices is True
    # a fresh browsed pass serves the peer, no second login
    count = len(provider.sessions)
    provider.peer_inventory()
    assert len(provider.sessions) == count
    other, _, _ = provider_with(site_inventory())
    other.peer_inventory()
    assert other.sessions[-1].devices is True and other.sessions[-1].browsed is False


def test_a_site_with_no_inventory_block_is_an_unreadable_peer():
    from clont.agent.bootstrap import _onprem_providers

    sites = {"dc1": OnPremSite(inventory=INVENTORY, **CARD), "dc9": OnPremSite(**CARD)}
    original = OnPremProvider.authenticate
    OnPremProvider.authenticate = lambda self: None
    try:
        [provider] = _onprem_providers(sites)
    finally:
        OnPremProvider.authenticate = original
    assert provider.peer_sites() == [("dc9", None)]


def test_bootstrap_links_every_site_to_the_others_and_the_ones_that_failed():
    from clont.agent.bootstrap import _link_peers

    a, _, _ = provider_with(site_inventory())
    b, _, _ = provider_with(site_inventory())
    b.alias = "dc2"
    _link_peers([a, b], ["dc3"])
    assert [alias for alias, _ in a.peer_sites()] == ["dc2", "dc3"]
    assert [inv is None for _, inv in b.peer_sites()] == [False, True]


def test_a_site_with_no_inventory_block_is_not_a_provider():
    with pytest.raises(ConfigError, match="no inventory block"):
        OnPremProvider("dc1", OnPremSite(**CARD))


def test_exactly_one_password_source():
    with pytest.raises(ValueError, match="exactly one"):
        InventoryConfig(endpoint="vc1", username="ro")
    with pytest.raises(ValueError, match="exactly one"):
        InventoryConfig(endpoint="vc1", username="ro", password="x", password_env="VC_PW")


def test_the_password_env_is_read_at_use_time(monkeypatch):
    config = InventoryConfig(endpoint="vc1", username="ro", password_env="VC_PW")
    monkeypatch.delenv("VC_PW", raising=False)
    with pytest.raises(ConfigError, match="VC_PW"):
        config.secret()
    monkeypatch.setenv("VC_PW", "later")
    assert config.secret() == "later"


def test_only_the_waste_pass_asks_for_the_browse():
    provider, logins, now = provider_with(site_inventory())
    provider.inventory()
    assert [s.browsed for s in provider.sessions] == [False]
    # the cached plain pass has no file list, so the waste pass logs in for one
    provider.browsed_inventory()
    assert [s.browsed for s in provider.sessions] == [False, True]
    # and that one is cached for both
    provider.browsed_inventory()
    provider.inventory()
    assert len(logins) == 2
    now[0] += PASS_TTL_SECONDS + 1
    provider.browsed_inventory()
    assert len(logins) == 3


def test_a_failed_clone_read_is_not_asked_again_this_run(monkeypatch):
    monkeypatch.setattr(FakeSession, "fail_clones", True, raising=False)
    provider, _, now = provider_with(site_inventory())
    provider.inventory()
    now[0] += PASS_TTL_SECONDS + 1
    provider.browsed_inventory()
    provider.inventory(refresh=True)
    # it warned once inside the first session, the next ones don't ask
    assert [s.clones_asked for s in provider.sessions] == [True, False, False]


def test_cns_is_read_only_with_a_cluster_attached_and_not_again_after_a_fault(monkeypatch):
    from clont.finops.guests import GuestStorage

    monkeypatch.setattr(FakeSession, "fail_cns", True, raising=False)
    provider, _, now = provider_with(site_inventory())
    provider.browsed_inventory()
    # no kubernetes cluster, nothing to judge a cns volume against
    assert [s.cns_asked for s in provider.sessions] == [False]
    provider.attach_guest("lab", lambda: GuestStorage(source="lab"))
    now[0] += PASS_TTL_SECONDS + 1
    provider.browsed_inventory()
    now[0] += PASS_TTL_SECONDS + 1
    provider.browsed_inventory()
    # the hourly pass never asks, and a fault is not asked again this run
    provider.inventory(refresh=True)
    assert [s.cns_asked for s in provider.sessions] == [False, True, False, False]


def test_browse_false_never_starts_a_browse():
    provider, _, _ = provider_with(site_inventory(), inventory=INVENTORY | {"browse": False})
    provider.browsed_inventory()
    assert [s.browsed for s in provider.sessions] == [False]


def test_a_failed_browse_is_a_warning_not_a_failed_pass(monkeypatch, caplog):
    from clont.providers.onprem import vsphere

    class _Vim:
        def __getattr__(self, name):
            return name

    def boom():
        raise RuntimeError("view gone")

    session = vsphere.VsphereInventory("vc.lab", "ro", "x")
    monkeypatch.setattr(session, "_require_vim", lambda: _Vim())
    monkeypatch.setattr(session, "properties", lambda *_a: {})
    monkeypatch.setattr(session, "browse", boom)
    site = session.site(browse=True)
    assert site.files == {}
    assert any("browse failed, gc skipped" in r.getMessage() for r in caplog.records)


def _ds_names(site):
    return [ds.name for ds in site.datastores]


def test_preflight_checks_the_browse_grant_once_and_names_it(caplog):
    site = site_inventory()
    names = _ds_names(site)
    grants = {name: False for name in names}
    provider, logins, now = provider_with(site, grants=grants)
    missing = provider.preflight()
    listed = ", ".join(sorted(names))
    assert missing == [f"clont-ro: Datastore.Browse (optional, datastore gc) on {listed}"]
    # a role with no grant anywhere turns browse off for the run, the passes never ask
    for _ in range(3):
        now[0] += PASS_TTL_SECONDS + 1
        provider.browsed_inventory()
    assert [s.browsed for s in provider.sessions] == [False, False, False, False]
    assert sum(s.grant_checks for s in provider.sessions) == 1
    warned = [r for r in caplog.records if "Datastore.Browse" in r.getMessage()]
    assert len(warned) == 1 and "gc is off for this run" in warned[0].getMessage()
    assert len(logins) == 4


def test_without_preflight_the_first_browsed_pass_checks(caplog):
    site = site_inventory()
    grants = {name: False for name in _ds_names(site)}
    provider, _, now = provider_with(site, grants=grants)
    provider.browsed_inventory()
    now[0] += PASS_TTL_SECONDS + 1
    provider.browsed_inventory()
    assert [s.grant_checks for s in provider.sessions] == [1, 0]
    assert not any(s.browsed for s in provider.sessions)
    assert len([r for r in caplog.records if "Datastore.Browse" in r.getMessage()]) == 1


def test_a_partial_grant_skips_only_the_denied_datastores():
    site = site_inventory()
    names = _ds_names(site)
    assert names, "the fixture site needs a datastore"
    grants = {name: True for name in names} | {"other-ds": False}
    provider, _, _ = provider_with(site, grants=grants)
    provider.browsed_inventory()
    session = provider.sessions[-1]
    assert session.browsed is True and session.skipped == frozenset({"other-ds"})


def test_a_denial_inside_the_task_is_skipped_on_the_next_pass():
    site = site_inventory()
    names = _ds_names(site)
    # the host can't say up front, the task refuses every datastore
    provider, _, now = provider_with(site, grants=None, denied=names)
    provider.browsed_inventory()
    assert provider.sessions[-1].browsed is True
    now[0] += PASS_TTL_SECONDS + 1
    provider.browsed_inventory()
    # every datastore refused, so browse is off and nothing is asked again
    assert provider.sessions[-1].browsed is False


def test_preflight_is_quiet_about_browse_when_granted_or_turned_off():
    site = site_inventory()
    granted = {name: True for name in _ds_names(site)}
    provider, _, _ = provider_with(site, grants=granted)
    assert provider.preflight() == []
    denied = {name: False for name in _ds_names(site)}
    provider, _, _ = provider_with(site, grants=denied, inventory=INVENTORY | {"browse": False})
    assert provider.preflight() == []
    assert provider.sessions[-1].grant_checks == 0


def test_only_a_vcenter_gc_pass_reads_per_datastore_usage():
    # a host agent's uncommitted total counts loose thin files, the sum would call them hidden vms
    from clont.providers.onprem.vsphere import GC_VM_PATHS, VCENTER_GC_VM_PATHS, VM_PATHS

    assert "storage.perDatastoreUsage" not in VM_PATHS
    assert "storage.perDatastoreUsage" not in GC_VM_PATHS
    assert set(GC_VM_PATHS) < set(VCENTER_GC_VM_PATHS)
    assert "storage.perDatastoreUsage" in VCENTER_GC_VM_PATHS
