"""a proxmox node that stays down: still in the pool, and its guests' disks aren't waste.

for five minutes the cluster hands out a dead node's last size. after that `/nodes` has a
name and `offline`, `/cluster/resources` a vmid and `unknown` (pmxcfs drops the last
broadcast then). the rrd stays, on every node of the cluster
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from clont.core.models import Period
from clont.finops.base import FinOpsTuning
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.waste import OnPremWasteCollector, _unaccounted_gib
from clont.providers.onprem.inventory import storage_capacity
from clont.providers.onprem.provider import OnPremProvider
from tests.test_proxmox_inventory import (
    GIB,
    NOW,
    PERIOD,
    SECRET,
    FakeApi,
    ProxmoxInventory,
    api,
    node_status,
    read,
    site_config,
    storage,
)
from tests.test_proxmox_volumes import (
    PVE_2_LVS,
    PVE_2_ZFS,
    leftover_api,
    pending,
    report,
)

OLD_03 = {"name": "old-03", "cores": 2, "memory": "2048", "tags": "team-ops",
          "smbios1": "uuid=5c1d4b9f-1111-4222-8333-444455557777",
          "scsi0": "local-lvm:vm-103-disk-0,size=20G", "scsi1": "ceph:vm-103-disk-1,size=200G"}


def node_rrd(days=20, down_for=0.0, step=1800):
    """month slots up to `down_for` days ago, then time alone"""
    rows = []
    for i in range(int(days * 86400 / step), 0, -1):
        when = int(NOW) - i * step
        row = {"time": when}
        if NOW - when > down_for * 86400:
            row.update(cpu=0.1, maxcpu=8, memtotal=32 * GIB, memused=4 * GIB)
        rows.append(row)
    return rows


def guest_rrd(days=20, down_for=0.0, step=1800):
    rows = []
    for i in range(int(days * 86400 / step), 0, -1):
        when = int(NOW) - i * step
        row = {"time": when}
        if NOW - when > down_for * 86400:
            row.update(cpu=0.2, maxcpu=2, mem=GIB, maxmem=2 * GIB, maxdisk=20 * GIB, disk=0)
        rows.append(row)
    return rows


def go_down(fake, down_for=2.0):
    """pve-3 off for days: what the cluster still says of it and its guest"""
    fake.down = {"pve-3"}
    fake.data["/nodes"][2] = {"node": "pve-3", "status": "offline", "type": "node",
                              "id": "node/pve-3"}
    fake.data["/cluster/resources"][-1] = {
        "id": "qemu/103", "type": "qemu", "vmid": 103, "node": "pve-3", "status": "unknown",
        "tags": "team-ops",
    }
    fake.data["/nodes/pve-3/rrddata"] = node_rrd(down_for=down_for)
    fake.data["/nodes/pve-3/qemu/103/rrddata"] = guest_rrd(down_for=down_for)


def come_up(fake):
    fake.down = set()
    fake.data["/nodes"][2] = {"node": "pve-3", "status": "online", "type": "node",
                              "id": "node/pve-3", "maxcpu": 8, "maxmem": 32 * GIB}
    fake.data["/cluster/resources"][-1] = {
        "id": "qemu/103", "type": "qemu", "vmid": 103, "name": "old-03", "node": "pve-3",
        "status": "running", "maxcpu": 2, "maxmem": 2 * GIB, "maxdisk": 20 * GIB,
        "tags": "team-ops",
    }
    fake.data["/nodes/pve-3/status"] = node_status(4, 1, 32)
    fake.data["/nodes/pve-3/storage"] = [
        storage("local-lvm", "lvmthin", "images,rootdir", 100, 20),
        storage("ceph", "rbd", "images", 1000, 300, shared=1),
    ]
    fake.data["/nodes/pve-3/storage/local-lvm/content"] = []
    fake.data["/nodes/pve-3/tasks"] = []
    fake.data["/nodes/pve-3/qemu/103/config"] = dict(OLD_03)
    fake.data["/nodes/pve-3/qemu/103/pending"] = pending(OLD_03)


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi(leftover_api())
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    go_down(found)
    return found


@pytest.fixture
def provider(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    return OnPremProvider("lab", site_config(usage_window_days=0))


def guest(site):
    return next(vm for vm in site.vms() if vm.uid == "qemu/103")


# --- the pool --------------------------------------------------------------------------


def test_a_node_down_for_days_is_still_a_powered_off_host(fake):
    site, _ = read()
    [pool] = site.pools
    assert pool.hosts_powered_off == ("pve-3",)
    # its rrd has threads like /nodes does, an upper bound
    assert (pool.hosts[2].cores, pool.hosts[2].ram_gib) == (8, Decimal(32))
    assert site.orphan_vms == ()
    assert guest(site) in pool.vms and not guest(site).powered_on
    # nothing about its disks was readable
    assert guest(site).incomplete and guest(site).committed_gib == 0


def test_a_node_no_rrd_knows_is_left_out(fake):
    fake.data["/nodes/pve-3/rrddata"] = [{"time": int(NOW) - 1800}]
    site, _ = read()
    assert [h.name for h in site.pools[0].hosts] == ["pve-1", "pve-2"]


def test_a_node_seen_up_keeps_its_cores_and_its_guests_their_names(provider, fake):
    come_up(fake)
    up = provider.inventory(refresh=True)
    assert up.pools[0].hosts[2].cores == 4 and guest(up).name == "old-03"
    go_down(fake)
    down = provider.inventory(refresh=True)
    host = down.pools[0].hosts[2]
    assert (host.cores, host.ram_gib, host.powered_on) == (4, Decimal(32), False)
    vm = guest(down)
    assert (vm.name, vm.powered_on, vm.disk_gib) == ("old-03", False, Decimal(220))
    assert vm.bios_uuid and vm.incomplete and dict(vm.tags) == {"team": "ops"}
    # the size came from memory, no need for the rrd
    assert "/nodes/pve-3/rrddata" not in {r["path"] for r in fake.requests}


def test_a_guest_whose_config_fails_once_keeps_its_disks(provider, fake):
    before = provider.inventory(refresh=True)
    config = fake.data.pop("/nodes/pve-2/qemu/101/config")
    after = provider.inventory(refresh=True)
    db = {s: next(vm for vm in site.vms() if vm.name == "db-01")
          for s, site in (("before", before), ("after", after))}
    assert db["after"].committed_gib == db["before"].committed_gib > 0
    assert db["after"].incomplete and not db["before"].incomplete
    fake.data["/nodes/pve-2/qemu/101/config"] = config
    again = provider.inventory(refresh=True)
    assert not next(vm for vm in again.vms() if vm.name == "db-01").incomplete


def test_a_node_down_keeps_its_own_storages(provider, fake):
    # they are in the card all the same, without them everybody else's gib gets dearer
    come_up(fake)
    up = provider.inventory(refresh=True)
    go_down(fake)
    fake.requests.clear()
    down = provider.inventory(refresh=True)
    own = {ds.uid: ds for ds in down.datastores}["storage/pve-3/local-lvm"]
    assert (own.capacity_gib, own.free_gib, own.mount_hosts) == (100, 80, ("pve-3",))
    assert storage_capacity(down.pools[0].datastores) == storage_capacity(up.pools[0].datastores)
    # a dead node answers after a timeout, so it is asked for nothing
    assert not [r["path"] for r in fake.requests if r["path"].startswith("/nodes/pve-3/")]


def test_a_storage_taken_off_a_live_node_is_gone(provider, fake):
    provider.inventory(refresh=True)
    fake.data["/nodes/pve-1/storage"] = [
        row for row in fake.data["/nodes/pve-1/storage"] if row["storage"] != "local-lvm"
    ]
    site = provider.inventory(refresh=True)
    assert "storage/pve-1/local-lvm" not in {ds.uid for ds in site.datastores}


def test_a_new_guest_on_the_vmid_is_not_the_old_one(provider, fake):
    come_up(fake)
    provider.inventory(refresh=True)
    go_down(fake)
    # the first minutes the cluster still has the name
    fake.data["/cluster/resources"][-1]["name"] = "somebody-else"
    assert guest(provider.inventory(refresh=True)).bios_uuid is None


# --- the past --------------------------------------------------------------------------


def test_the_days_before_it_went_down_are_priced_as_they_were(provider, fake):
    for name in ("pve-1", "pve-2"):
        fake.data[f"/nodes/{name}/rrddata"] = node_rrd()
    today = datetime.now(UTC).date()
    built = provider.history([today - timedelta(days=n) for n in (8, 1)])
    then = built.days[today - timedelta(days=8)]
    assert then.pools[0].hosts_powered_off == ()
    vm = guest(then)
    assert (vm.powered_on, vm.vcpu, vm.ram_gib) == (True, 2, Decimal(2))
    yesterday = built.days[today - timedelta(days=1)]
    assert yesterday.pools[0].hosts_powered_off == ("pve-3",)
    assert not guest(yesterday).powered_on
    assert "old-03" not in built.unread and "qemu/103" not in built.unread


# --- the waste pass --------------------------------------------------------------------


def test_the_disks_of_a_guest_nobody_could_read_are_not_the_gap(fake):
    # 103 has 200 GiB on ceph. it is in the used space and in no claim
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        site = session.site(browse=True)
    gap = _unaccounted_gib(site, tuning, hypervisor="proxmox")
    assert "ceph" in gap.skipped and gap.unread == ("qemu/103",)
    # a storage only live nodes reach still counts
    assert "pve-1/local-lvm" not in gap.skipped
    assert "qemu/103" in gap.skipped_note and "running vm" not in gap.skipped_note


def test_the_gap_counts_every_storage_once_the_node_is_back(fake):
    come_up(fake)
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        site = session.site(browse=True)
    gap = _unaccounted_gib(site, tuning, hypervisor="proxmox")
    assert gap.skipped == () and gap.unread == ()


def test_the_waste_pass_says_the_node_is_off_and_no_guest_is_lost(provider):
    rows = OnPremWasteCollector(
        provider, FinOpsTuning(onprem_min_savings_usd=0, onprem_unaccounted_min_gib=0,
                               onprem_unaccounted_min_pct=0)
    ).recommendations(PERIOD)
    assert "pve-3" in {r.resource.resource_id for r in rows if r.kind == "powered-off-host"}
    assert "orphan-vm" not in {r.kind for r in rows}
    for r in rows:
        assert "vcenter" not in r.summary.lower(), r.summary


@pytest.mark.parametrize("since", ["minutes", "days"])
def test_a_node_that_reboots_makes_no_stopped_vms(provider, fake, since):
    come_up(fake)
    provider.inventory(refresh=True)
    go_down(fake)
    if since == "minutes":
        # what the cluster hands out until it drops the last broadcast
        fake.data["/cluster/resources"][-1] |= {
            "name": "old-03", "maxcpu": 2, "maxmem": 2 * GIB, "maxdisk": 20 * GIB,
        }
    collector = OnPremWasteCollector(provider, FinOpsTuning(onprem_min_savings_usd=0))
    said = {(r.kind, r.resource.resource_id) for r in collector.recommendations(PERIOD)}
    assert ("stopped-vm", "old-03") not in said
    # db-01 is off on a node that is up
    assert ("stopped-vm", "db-01") in said


def test_a_guest_of_a_node_left_out_is_no_orphan_vm(provider, fake):
    # no size anywhere: the node is out of the pool, its guest is on it all the same
    del fake.data["/nodes/pve-3/rrddata"]
    rows = OnPremWasteCollector(
        provider, FinOpsTuning(onprem_min_savings_usd=0)
    ).recommendations(PERIOD)
    assert "orphan-vm" not in {r.kind for r in rows}


def test_its_guest_still_has_a_line_and_its_owner(provider):
    records = OnPremCostCollector(provider).collect(PERIOD)
    [line] = [r for r in records if r.service == "vm" and r.dimensions["moref"] == "qemu/103"
              and r.period.end == PERIOD.end]
    assert line.tags["team"] == "ops"
    # neither running nor stopped, nobody can tell
    assert line.dimensions["state"] == "unknown"


def test_with_browse_off_the_gap_doesn_t_talk_about_vcenter(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    come_up(fake)
    provider = OnPremProvider("lab", site_config(usage_window_days=0, browse=False))
    rows = OnPremWasteCollector(
        provider, FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    ).recommendations(PERIOD)
    gap = next(r for r in rows if r.kind == "unaccounted-storage")
    assert "vcenter" not in gap.summary and "inventory.browse" in gap.summary


# --- what the dead node holds of others ------------------------------------------------

TUNING = {"onprem_unaccounted_min_gib": 0, "onprem_unaccounted_min_pct": 0,
          "onprem_min_savings_usd": 0}


def zfs_node(fake, node, gib, *lines):
    """the node's zfs pool with `gib` in use, and what its report lists there"""
    rows = [r for r in fake.data[f"/nodes/{node}/storage"] if r["storage"] != "tank"]
    if node == "pve-3":
        rows = []
    fake.data[f"/nodes/{node}/storage"] = [
        *rows, storage("tank", "zfspool", "images,rootdir", 1000, gib)
    ]
    fake.data[f"/nodes/{node}/storage/tank/content"] = []
    old = (PVE_2_LVS, PVE_2_ZFS) if node == "pve-2" else ([], [])
    fake.data[f"/nodes/{node}/report"] = report(old[0], [*old[1], *lines])


def with_copy(fake, what="replica", *, status="stopped"):
    """pve-3 is up with a zfs pool and no guest of its own. on the pool: the replica of
    db-01's disk, or a volume a csi driver made"""
    come_up(fake)
    rows = fake.data["/cluster/resources"]
    rows[:] = [r for r in rows if r["vmid"] != 103]
    next(r for r in rows if r["vmid"] == 101)["status"] = status
    fake.data["/access/permissions"]["/vms/9999"] = {"VM.Audit": 1, "Datastore.Audit": 1}
    fake.data["/nodes/pve-3/rrddata"] = node_rrd()
    config = fake.data["/nodes/pve-2/qemu/101/config"]
    config["scsi5"] = "tank:vm-101-disk-9,size=500G"
    fake.data["/nodes/pve-2/qemu/101/pending"] = pending(config)
    zfs_node(fake, "pve-2", 503, "tank/vm-101-disk-9  500G  497G  500G  -")
    name = "vm-9999-pvc-0b9a4f3e-7c0b-4d0e-9d7a-5a1f0c2e8b11"
    if what == "replica":
        fake.data["/cluster/replication"] = [
            {"id": "101-0", "guest": 101, "target": "pve-3", "type": "local"}
        ]
        name = "vm-101-disk-9"
    zfs_node(fake, "pve-3", 500, f"tank/{name}  500G  500G  500G  -")


def pull_the_plug(fake):
    fake.down = {"pve-3"}
    fake.data["/nodes"][2] = {"node": "pve-3", "status": "offline", "type": "node",
                              "id": "node/pve-3"}


def gap_of(provider):
    provider._browsed = None
    rows = OnPremWasteCollector(provider, FinOpsTuning(**TUNING)).recommendations(PERIOD)
    return next(r for r in rows if r.kind == "unaccounted-storage")


@pytest.mark.parametrize("what", ["replica", "csi"])
def test_the_gap_stays_the_same_when_the_node_with_the_copy_dies(provider, fake, what):
    with_copy(fake, what)
    up = gap_of(provider)
    pull_the_plug(fake)
    down = gap_of(provider)
    assert down.estimated_savings.amount == up.estimated_savings.amount
    # its report can't be read any more, so what is on it isn't measured
    assert "pve-3/tank left out" in down.summary and "as last seen" in down.summary
    assert "pve-3/tank" not in up.summary


def test_the_gap_stays_the_same_when_ha_moves_the_guest(provider, fake):
    with_copy(fake)
    # old-03 runs on pve-3 off its zfs pool, pve-2 has the replica
    config = {"name": "old-03", "cores": 2, "memory": "2048",
              "scsi0": "tank:vm-103-disk-0,size=400G"}
    row = {"id": "qemu/103", "type": "qemu", "vmid": 103, "name": "old-03", "node": "pve-3",
           "status": "running", "maxcpu": 2, "maxmem": 2 * GIB, "maxdisk": 400 * GIB}
    fake.data["/cluster/resources"].append(row)
    fake.data["/nodes/pve-3/qemu/103/config"] = config
    fake.data["/nodes/pve-3/qemu/103/pending"] = pending(config)
    zfs_node(fake, "pve-3", 400, "tank/vm-103-disk-0  400G  600G  400G  -")
    zfs_node(fake, "pve-2", 403, "tank/vm-103-disk-0  400G  597G  400G  -")
    del fake.data["/nodes/pve-2/qemu/101/config"]["scsi5"]
    fake.data["/cluster/replication"] = [
        {"id": "103-0", "guest": 103, "target": "pve-2", "type": "local"}
    ]
    up = gap_of(provider)
    pull_the_plug(fake)
    row["node"] = "pve-2"
    for tail in ("config", "pending"):
        fake.data[f"/nodes/pve-2/qemu/103/{tail}"] = fake.data.pop(f"/nodes/pve-3/qemu/103/{tail}")
    fake.data["/cluster/replication"][0]["target"] = "pve-3"
    assert gap_of(provider).estimated_savings.amount == up.estimated_savings.amount


@pytest.mark.parametrize("holds", ["replica", "ceph", None])
def test_a_node_with_no_guest_but_a_job_is_no_idle_host(provider, fake, holds):
    with_copy(fake, status="running")
    if holds != "replica":
        fake.data["/cluster/replication"] = []
    fake.data["/cluster/ceph/metadata"] = {"osd": [
        {"id": 2, "hostname": "pve-3" if holds == "ceph" else "pve-1"},
    ]}
    rows = OnPremWasteCollector(provider, FinOpsTuning(**TUNING)).recommendations(PERIOD)
    idle = [r for r in rows if r.kind == "zombie-host"]
    assert [r.resource.resource_id for r in idle] == ([] if holds else ["pve-3"])
    for r in idle:
        # a node may be there for quorum, clont can't tell
        assert "quorum" in r.summary and "for nothing" not in r.summary


# --- a storage nobody answered for -----------------------------------------------------


@pytest.mark.parametrize("why", ["inactive", "list refused"])
def test_a_storage_that_doesn_t_answer_once_keeps_its_place_in_the_card(provider, fake, why):
    before = provider.inventory(refresh=True)
    kept = {n: list(fake.data[f"/nodes/{n}/storage"]) for n in ("pve-1", "pve-2")}
    for name, rows in kept.items():
        if why == "inactive":
            fake.data[f"/nodes/{name}/storage"] = [
                {**r, "active": 0} if r["storage"] == "ceph" else r for r in rows
            ]
        else:
            del fake.data[f"/nodes/{name}/storage"]
    after = provider.inventory(refresh=True)
    assert storage_capacity(after.datastores) == storage_capacity(before.datastores)
    ceph = next(ds for ds in after.datastores if ds.uid == "storage/ceph")
    assert ceph.stale and ceph.capacity_gib == 1000
    # taken out of the cluster on purpose it goes
    for name, rows in kept.items():
        fake.data[f"/nodes/{name}/storage"] = [r for r in rows if r["storage"] != "ceph"]
    gone = provider.inventory(refresh=True)
    assert "storage/ceph" not in {ds.uid for ds in gone.datastores}


def test_a_storage_never_read_is_said_and_not_kept_in_the_days(provider, fake, caplog):
    del fake.data["/nodes/pve-2/storage"]
    site = provider.inventory(refresh=True)
    assert site.unread == ("pve-2",)
    assert "priced without it" in caplog.text
    fake.data["/nodes/pve-2/storage"] = api()["/nodes/pve-2/storage"]
    assert provider.inventory(refresh=True).unread == ()


# --- the days before, read again ---------------------------------------------------------


def test_a_guest_of_a_dead_node_ran_on_the_days_before(provider, fake):
    # clont started after the node died, the rrd is all there is of those days
    for name in ("pve-1", "pve-2"):
        fake.data[f"/nodes/{name}/rrddata"] = node_rrd()
    today = datetime.now(UTC).date()
    period = Period(start=today - timedelta(days=5), end=today)
    states = {
        r.period.end: r.dimensions["state"]
        for r in OnPremCostCollector(provider).collect(period)
        if r.service == "vm" and r.dimensions["moref"] == "qemu/103"
    }
    assert states[today - timedelta(days=4)] == "running" and states[today] == "unknown"


def test_the_past_is_read_again_after_a_few_hours(fake, monkeypatch):
    # yesterday's last hours reach the rrd after midnight
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    now = [0.0]
    provider = OnPremProvider("lab", site_config(usage_window_days=0), clock=lambda: now[0])
    yesterday = datetime.now(UTC).date() - timedelta(days=1)

    def reads(hours):
        now[0] = hours * 3600.0
        fake.requests.clear()
        provider.history([yesterday])
        return "/nodes/pve-1/rrddata" in {r["path"] for r in fake.requests}

    assert [reads(0), reads(5), reads(7), reads(8)] == [True, False, True, False]


def test_a_past_priced_without_a_storage_is_not_kept(provider, fake):
    for name in ("pve-1", "pve-2"):
        fake.data[f"/nodes/{name}/rrddata"] = node_rrd()
    day = datetime.now(UTC).date() - timedelta(days=1)

    def priced():
        provider.inventory(refresh=True)
        return storage_capacity(provider.history([day]).days[day].datastores)

    rows = fake.data.pop("/nodes/pve-2/storage")
    short = priced()
    fake.data["/nodes/pve-2/storage"] = rows
    assert priced() == short + 200 + 100


def test_a_storage_taken_out_of_the_config_goes_though_its_node_is_down(provider, fake):
    come_up(fake)
    fake.data["/nodes/pve-3/storage"] = [storage("das", "lvmthin", "images", 5000, 1000)]
    fake.data["/nodes/pve-3/storage/das/content"] = []
    fake.data["/storage"].append(
        {"storage": "das", "type": "lvmthin", "vgname": "das", "thinpool": "data"}
    )

    def stores():
        return {ds.uid for ds in provider.inventory(refresh=True).datastores}

    assert "storage/pve-3/das" in stores()
    pull_the_plug(fake)
    assert "storage/pve-3/das" in stores()
    fake.data["/storage"].pop()
    assert "storage/pve-3/das" not in stores()


def test_a_dead_nas_doesn_t_read_every_rrd_again_each_pass(provider, fake):
    # enabled, never active, and nobody has seen it with a size
    for name in ("pve-1", "pve-2"):
        dead = {**storage("nas", "nfs", "images", 1, 0, shared=1), "active": 0, "total": 0}
        fake.data[f"/nodes/{name}/storage"].append(dead)
    day = datetime.now(UTC).date() - timedelta(days=1)
    provider.history([day])
    fake.requests.clear()
    provider.inventory(refresh=True)
    provider.history([day])
    assert "/nodes/pve-1/rrddata" not in {r["path"] for r in fake.requests}


def test_an_rrd_that_stops_answering_leaves_the_past_as_it_was(fake, monkeypatch):
    # a guest that wasn't asked about would read as one that was off
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    now = [0.0]
    provider = OnPremProvider("lab", site_config(usage_window_days=0), clock=lambda: now[0])
    days = [datetime.now(UTC).date() - timedelta(days=1)]
    built = provider.history(days)
    assert built is not None

    def slow(self, request):
        if "/rrddata" in request.full_url:
            raise TimeoutError("timed out")
        return fake(self, request)

    monkeypatch.setattr(ProxmoxInventory, "_fetch", slow)
    now[0] = 7 * 3600.0
    assert provider.history(days) is built
    fresh = OnPremProvider("lab", site_config(usage_window_days=0))
    assert fresh.history(days) is None


# --- a guest that isn't read once ---------------------------------------------------------


def test_a_shared_disk_stays_with_its_payer_when_that_one_s_node_is_down(provider, fake):
    for node, path in (("pve-1", "qemu/100"), ("pve-2", "qemu/101")):
        fake.data[f"/nodes/{node}/{path}/config"]["scsi5"] = "ceph:vm-100-disk-5,shared=1,size=100G"
    for row in fake.data["/cluster/resources"]:
        if row["vmid"] == 101:
            row["status"] = "running"

    def billed():
        site = provider.inventory(refresh=True)
        return {vm.uid: vm.committed_gib for vm in site.vms() if vm.uid in ("qemu/100", "qemu/101")}

    up = billed()
    assert up["qemu/100"] >= 100 > up["qemu/101"]
    del fake.data["/nodes/pve-1/qemu/100/config"]
    assert billed() == up
    # and again, the pass before didn't read it either
    assert billed() == up


def test_a_template_keeps_its_clone_when_that_one_isn_t_read_once(provider, fake):
    clone = {"name": "node-0", "cores": 1, "memory": "1024",
             "scsi0": "ceph:base-102-disk-0/vm-500-disk-0,size=10G"}
    fake.data["/cluster/resources"].append(
        {"id": "qemu/500", "type": "qemu", "vmid": 500, "name": "node-0", "node": "pve-1",
         "status": "running", "maxcpu": 1, "maxmem": GIB, "maxdisk": 10 * GIB, "template": 0}
    )
    fake.data["/nodes/pve-1/qemu/500/config"] = clone

    def clones():
        site = provider.inventory(refresh=True)
        return next(vm.linked_clones for vm in site.vms() if vm.uid == "qemu/102")

    assert clones() == 1
    del fake.data["/nodes/pve-1/qemu/500/config"]
    assert clones() == 1


# --- a node whose api hangs --------------------------------------------------------------


@pytest.mark.parametrize("window", [0, 7])
def test_a_node_that_never_answers_is_not_asked_for_every_guest(fake, monkeypatch, caplog, window):
    # `online` for the cluster, and every read of it takes the whole timeout
    for vmid in range(1000, 1040):
        fake.data["/cluster/resources"].append(
            {"id": f"qemu/{vmid}", "type": "qemu", "vmid": vmid, "name": f"vm-{vmid}",
             "node": "pve-2", "status": "running", "maxcpu": 1, "maxmem": GIB,
             "maxdisk": 10 * GIB, "template": 0}
        )
    asked = []

    def hang(self, request):
        path = request.full_url.partition("/api2/json")[2].partition("?")[0]
        if path.startswith("/nodes/pve-2/"):
            asked.append(path)
            raise TimeoutError("timed out")
        return fake(self, request)

    monkeypatch.setattr(ProxmoxInventory, "_fetch", hang)
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        site = session.site(browse=True, usage_window_days=window)
    rrd = [p for p in asked if p.endswith("/rrddata")]
    # three in a row, then once more whether it is there at all
    assert (len(asked) - len(rrd), len(rrd)) == (4, 5 if window else 0)
    assert "not asked again" in caplog.text
    # the others are read as ever
    assert not next(vm for vm in site.vms() if vm.name == "web-01").incomplete


def test_slow_storages_don_t_silence_their_node(fake, monkeypatch, caplog):
    # three dead exports on pve-1, each list takes the whole timeout
    for sid in ("nas-a", "nas-b", "nas-c"):
        fake.data["/nodes/pve-1/storage"].append(storage(sid, "nfs", "images", 100, 10, shared=1))

    def slow(self, request):
        if "/storage/nas-" in request.full_url:
            raise TimeoutError("timed out")
        return fake(self, request)

    monkeypatch.setattr(ProxmoxInventory, "_fetch", slow)
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        site = session.site(browse=True)
    assert "not asked again" not in caplog.text
    assert not next(vm for vm in site.vms() if vm.name == "web-01").incomplete


def many_guests(fake, path_hangs, monkeypatch):
    """40 more guests on pve-2, and the reads that take the whole timeout"""
    for vmid in range(1000, 1040):
        fake.data["/cluster/resources"].append(
            {"id": f"qemu/{vmid}", "type": "qemu", "vmid": vmid, "name": f"vm-{vmid}",
             "node": "pve-2", "status": "running", "maxcpu": 1, "maxmem": GIB,
             "maxdisk": 10 * GIB, "template": 0}
        )
    waited = []

    def slow(self, request):
        path = request.full_url.partition("/api2/json")[2].partition("?")[0]
        if path_hangs(path):
            waited.append(path)
            raise TimeoutError("timed out")
        return fake(self, request)

    monkeypatch.setattr(ProxmoxInventory, "_fetch", slow)
    return waited


def test_a_node_that_only_says_it_is_there_is_left_alone_too(fake, monkeypatch):
    waited = many_guests(
        fake, lambda p: p.startswith("/nodes/pve-2/") and not p.endswith("/status"), monkeypatch
    )
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        session.site(browse=True)
    # three, one second chance, and three
    assert len(waited) == 6


def test_a_few_guests_with_no_rrd_answer_don_t_silence_the_rest(fake, monkeypatch):
    slow = tuple(f"/{vmid}/rrddata" for vmid in (1000, 1001, 1002))
    fake.data["/nodes/pve-2/rrddata"] = node_rrd()
    fake.data["/nodes/pve-2/qemu/1039/rrddata"] = guest_rrd()
    many_guests(fake, lambda p: p.endswith(slow), monkeypatch)
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        assert "qemu/1039" in session.site(usage_window_days=7).usage
