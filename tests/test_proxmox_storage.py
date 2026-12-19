"""proxmox storage awareness: what a thin or zfs disk holds, what every disk on a storage
may grow to, replication copies, and ceph after its copies.

a PVEAuditor token sees no guest volume in a content list, so the node report (`# lvs`,
`# zfs list`) is where a disk's fill comes from. ceph's rbd storage is already reported
after replication; the pool list says how many copies and the raw size behind it
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from clont.finops.base import FinOpsTuning
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.waste import OnPremWasteCollector, _unaccounted_gib
from clont.providers.onprem.inventory import Datastore, storage_capacity
from clont.providers.onprem.provider import OnPremProvider
from clont.providers.onprem.proxmox import ProxmoxInventory
from tests.test_proxmox_inventory import (
    GIB,
    PERIOD,
    SECRET,
    FakeApi,
    site_config,
    storage,
)
from tests.test_proxmox_snapshots import ZFS_APP, zfs_app
from tests.test_proxmox_volumes import (
    PVE_1_LVS,
    PVE_2_LVS,
    PVE_2_ZFS,
    leftover_api,
    report,
)

RAW = 3000 * GIB


def ceph_pool(name="rbd", root=-1, rate=3, size=3):
    return {"pool_name": name, "pool": 2, "type": "replicated", "size": size, "min_size": 2,
            "crush_rule": 0, "bytes_used": 900 * GIB,
            "autoscale_status": {"pool_name": name, "raw_used_rate": rate,
                                 "subtree_capacity": RAW, "crush_root_id": root}}


def storage_api():
    data = zfs_app(leftover_api())
    data["/nodes/pve-2/report"] = report(PVE_2_LVS, [*PVE_2_ZFS, *ZFS_APP])
    data["/nodes/pve-1/ceph/pool"] = [ceph_pool()]
    return data


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi(storage_api())
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    return found


def read(fake, *, browse=False):
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        return session.site(browse=browse)


def guest(site, uid):
    return next(vm for vm in site.vms() if vm.uid == uid)


def gib(value):
    # data% of an lv size lands a few bytes off
    return round(value, 6)


def store(site, uid):
    return next(ds for ds in site.datastores if ds.uid == uid)


def replicate(fake, *, written="2.50G"):
    """zfs-app's tank disk copied to pve-1 by a replication job"""
    fake.data["/cluster/replication"] = [{"id": "300-0", "guest": "300", "target": "pve-1",
                                          "type": "local", "schedule": "*/15"}]
    fake.data["/nodes/pve-1/storage"].append(storage("tank", "zfspool", "images,rootdir", 100, 3))
    fake.data["/nodes/pve-1/storage/tank/content"] = []
    fake.data["/nodes/pve-1/report"] = report(
        PVE_1_LVS, [f"tank/vm-300-disk-0  {written}  96.4G  {written}  -"]
    )


# --- what a disk holds ---------------------------------------------------------------


def test_a_thin_disk_bills_what_it_holds_not_its_size(fake):
    web = guest(read(fake), "qemu/100")
    # vm-100-disk-0: 32g, 40% written. the cloud-init cdrom is no disk
    assert web.disk_gib == 32
    assert gib(web.committed_gib) == Decimal("12.8")


def test_an_inactive_thin_disk_bills_its_size(fake):
    # no data% while inactive: the report can't say, so it is the promise
    tmpl = guest(read(fake), "qemu/102")
    assert tmpl.committed_gib == tmpl.disk_gib == 10


def test_a_sparse_zvol_bills_its_data_without_its_snapshots(fake):
    # used 3g, refer 2g: the 1g its snapshots keep is the snapshot finding's
    app = guest(read(fake), "qemu/300")
    assert app.disk_gib == 8
    assert app.committed_gib == 2


def test_a_reserved_zvol_bills_what_it_reserves(fake):
    tank = next(r for r in fake.data["/storage"] if r["storage"] == "tank")
    tank.pop("sparse")
    fake.data["/nodes/pve-2/report"] = report(
        PVE_2_LVS, [*PVE_2_ZFS, "tank/vm-300-disk-0  8.25G  96.4G  2.00G  -"]
    )
    app = guest(read(fake), "qemu/300")
    # used counts the reservation: the whole disk, never more than its size
    assert app.committed_gib == 8


def test_ceph_has_no_report_and_bills_the_promise(fake):
    db = guest(read(fake), "qemu/101")
    assert db.committed_gib == db.disk_gib


def test_the_bill_shows_the_fill_next_to_the_promise(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    provider = OnPremProvider("lab", site_config(usage_window_days=0))
    rows = OnPremCostCollector(provider, FinOpsTuning()).collect(PERIOD)
    web = next(r for r in rows if r.resource and r.resource.resource_id == "web-01")
    assert web.dimensions["disk_gib"] == "12.8"
    assert web.dimensions["disk_promised_gib"] == "32"


# --- the report, read sparingly ------------------------------------------------------


def reports(fake):
    return sorted(r["path"] for r in fake.requests if r["path"].endswith("/report"))


def test_a_pass_that_only_bills_reuses_a_recent_report(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    provider = OnPremProvider("lab", site_config(usage_window_days=0))
    provider.inventory(refresh=True)
    provider.inventory(refresh=True)
    assert reports(fake) == ["/nodes/pve-1/report", "/nodes/pve-2/report"]
    # the waste pass judges leftovers on it, so it reads its own
    provider.browsed_inventory()
    assert reports(fake) == ["/nodes/pve-1/report"] * 2 + ["/nodes/pve-2/report"] * 2


def test_a_report_that_fails_bills_off_the_last_one_but_judges_nothing(fake):
    memo: dict = {}
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET, reports=memo) as session:
        session.site()
    del fake.data["/nodes/pve-1/report"]
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET, reports=memo) as session:
        billed = session.site()
    assert gib(guest(billed, "qemu/100").committed_gib) == Decimal("12.8")
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET, reports=memo) as session:
        browsed = session.site(browse=True)
    assert "storage/pve-1/local-lvm" in browsed.volumes.unlisted
    assert guest(browsed, "qemu/100").committed_gib == 32


# --- replication ---------------------------------------------------------------------


def test_a_replica_copy_is_its_guests_space(fake):
    replicate(fake)
    app = guest(read(fake), "qemu/300")
    # 2g on its own node, 2.5g on the target (the job's last snapshot rides along)
    assert app.committed_gib == Decimal("4.5")
    assert app.disk_gib == 16
    assert app.replicas == ("pve-1",)
    assert "storage/pve-1/tank" in app.datastores


def test_a_job_that_never_ran_adds_nothing(fake):
    replicate(fake)
    fake.data["/nodes/pve-1/report"] = report(PVE_1_LVS)
    app = guest(read(fake), "qemu/300")
    assert app.committed_gib == 2 and app.replicas == ()


def test_the_bill_names_the_replica_nodes(fake, monkeypatch):
    replicate(fake)
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    provider = OnPremProvider("lab", site_config(usage_window_days=0))
    rows = OnPremCostCollector(provider, FinOpsTuning()).collect(PERIOD)
    app = next(r for r in rows if r.resource and r.resource.resource_id == "zfs-app")
    assert app.dimensions["replicated_to"] == "pve-1"
    assert app.dimensions["disk_gib"] == "4.5"


def test_a_replica_is_no_storage_gap(fake):
    replicate(fake)
    site = read(fake, browse=True)
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    with_copy = _unaccounted_gib(site, tuning).raw
    fake.data["/cluster/replication"] = []
    without = _unaccounted_gib(read(fake, browse=True), tuning).raw
    # the 2.5g copy is claimed. replication keeps zfs snapshots of its own, so the 1g of
    # snapshot space on the source zvol is no longer zfs-app's to claim
    assert without - with_copy == Decimal("2.5") - 1


# --- what a storage promises ---------------------------------------------------------


def test_every_disk_on_a_storage_is_promised(fake):
    lvm = store(read(fake), "storage/pve-1/local-lvm")
    # 20g used; web-01's 32g and the template's 10g are what the configs promise
    assert lvm.provisioned_gib == 42


def test_thin_overcommit_now_fires_on_proxmox(fake, monkeypatch):
    config = fake.data["/nodes/pve-1/qemu/100/config"]
    config["scsi1"] = "local-lvm:vm-100-disk-5,size=200G"
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    provider = OnPremProvider("lab", site_config(usage_window_days=0))
    rows = OnPremWasteCollector(provider, FinOpsTuning()).recommendations(PERIOD)
    thin = [r for r in rows if r.kind == "thin-overcommit"]
    assert [r.resource.resource_id for r in thin] == ["pve-1/local-lvm"]
    assert "2.42x: 242 GiB promised on 100 GiB" in thin[0].summary


def test_an_unwritten_promise_counts_on_top_of_what_is_used(fake):
    # 30g used, zfs-app's 8g zvol holds 2g of it: 6g more can still land
    fake.data["/nodes/pve-2/storage"][-1] = storage("tank", "zfspool", "images,rootdir", 100, 30)
    tank = store(read(fake), "storage/pve-2/tank")
    assert tank.provisioned_gib == 36


# --- ceph ----------------------------------------------------------------------------


def test_ceph_says_its_copies_and_raw_size(fake):
    ceph = store(read(fake), "storage/ceph")
    assert ceph.copies == 3 and ceph.raw_gib == 3000
    # pve reports rbd after replication already: capacity stays as it said
    assert ceph.capacity_gib == 1000


def test_an_external_ceph_is_not_asked(fake):
    row = next(r for r in fake.data["/storage"] if r["storage"] == "ceph")
    row["monhost"] = "10.0.0.1 10.0.0.2"
    ceph = store(read(fake), "storage/ceph")
    assert ceph.copies is None
    assert not [r for r in fake.requests if r["path"].endswith("/ceph/pool")]


def test_no_ceph_pool_list_leaves_it_as_it_was(fake):
    del fake.data["/nodes/pve-1/ceph/pool"]
    ceph = store(read(fake), "storage/ceph")
    assert ceph.copies is None and ceph.capacity_gib == 1000


def test_two_pools_on_one_root_count_their_free_space_once():
    def ds(uid, cap, free, group):
        return Datastore(uid=uid, name=uid, capacity_gib=Decimal(cap), free_gib=Decimal(free),
                         provisioned_gib=Decimal(cap - free), free_group=group)

    # both say used + the same 700g max avail
    pools = [ds("a", 1000, 700, "ceph-root/-1"), ds("b", 750, 700, "ceph-root/-1"),
             ds("c", 100, 50, None)]
    assert storage_capacity(pools) == 1000 + 50 + 100


def test_the_overcommit_finding_says_ceph_is_after_its_copies(fake, monkeypatch):
    fake.data["/nodes/pve-2/qemu/101/config"]["virtio1"] = "ceph:vm-101-disk-7,size=2000G"
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    provider = OnPremProvider("lab", site_config(usage_window_days=0))
    rows = OnPremWasteCollector(provider, FinOpsTuning()).recommendations(PERIOD)
    ceph = next(r for r in rows if r.kind == "thin-overcommit" and r.resource.resource_id == "ceph")
    assert "on 1,000 GiB usable (3 copies of 3,000 GiB raw)" in ceph.summary


def test_the_pool_record_carries_the_copies(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    provider = OnPremProvider("lab", site_config(usage_window_days=0))
    rows = OnPremCostCollector(provider, FinOpsTuning()).collect(PERIOD)
    pool = next(r for r in rows if r.service == "headroom")
    assert pool.dimensions["storage_copies"] == "ceph=3"
    assert pool.dimensions["storage_raw_gib"] == "ceph=3000"


def test_every_call_is_still_a_read(fake):
    replicate(fake)
    read(fake, browse=True)
    assert {r["method"] for r in fake.requests} == {"GET"}
