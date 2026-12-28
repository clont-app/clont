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
from clont.finops.onprem.waste import (
    OnPremWasteCollector,
    _unaccounted_gib,
    site_storage_rate,
)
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
    lv,
    pending,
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
    # up to its promise, and no more than its storage has in use
    app = guest(browsed, "qemu/100")
    assert (app.disk_gib, app.committed_gib, app.guessed_gib) == (32, 20, 20)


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
    # the 1g the source's snapshots hold is known either way, even if replication's own
    # are among them and no snapshot of the guest is priced for it
    assert without - with_copy == Decimal("2.5")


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


def test_a_ceph_storage_missing_from_the_config_is_no_crash(fake):
    # /storage and the node's own list are two reads, one can be a moment behind
    fake.data["/storage"] = [r for r in fake.data["/storage"] if r["storage"] != "ceph"]
    assert store(read(fake), "storage/ceph").capacity_gib == 1000


@pytest.mark.parametrize(("content", "counts"), [
    ("images,rootdir", True),
    ("vm-vol,vm-state", True),
    ("ct-vol", True),
    ("vm-state,iso", True),
    ("iso,vztmpl,backup,import,snippets", False),
])
def test_a_storage_that_takes_any_guest_volume_is_capacity(fake, content, counts):
    # pve 9.2 can narrow `images` and `rootdir` down to the kind of volume
    fake.data["/nodes/pve-1/storage"].append(storage("narrow", "lvmthin", content, 50, 5))
    fake.data["/nodes/pve-1/storage/narrow/content"] = []
    uids = {ds.uid for ds in read(fake).datastores}
    assert ("storage/pve-1/narrow" in uids) is counts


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


def test_an_erasure_coded_storage_says_its_data_pools_copies(fake):
    # pve sizes the storage off `data-pool`, `pool` only holds the metadata at 3 copies
    row = next(r for r in fake.data["/storage"] if r["storage"] == "ceph")
    row |= {"pool": "ec-metadata", "data-pool": "ec-data"}
    fake.data["/nodes/pve-1/ceph/pool"] = [
        ceph_pool("ec-metadata", root=-2), ceph_pool("ec-data", rate=1.5, size=6),
    ]
    ceph = store(read(fake), "storage/ceph")
    assert ceph.copies == Decimal("1.5") and ceph.free_group == "ceph-root/-1"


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


# --- one space under two names -------------------------------------------------------


def add_store(fake, row, config, nodes=("pve-1",)):
    for node in nodes:
        fake.data[f"/nodes/{node}/storage"].append(row)
        fake.data[f"/nodes/{node}/storage/{row['storage']}/content"] = []
    fake.data["/storage"].append({"storage": row["storage"], "type": row["type"], **config})


def nfs(fake):
    add_store(fake, storage("nas-vm", "nfs", "images", 500, 80, shared=1),
              {"server": "nas", "export": "/vol1"}, ("pve-1", "pve-2"))


# a second id for what a first one already is: one for vms, one for containers
SECOND_ID = {
    "ceph pool": (storage("ceph-ct", "rbd", "rootdir", 1000, 300, shared=1),
                  {"pool": "rbd", "krbd": 1}, ("pve-1", "pve-2")),
    "thin pool": (storage("ct-lvm", "lvmthin", "rootdir", 100, 20),
                  {"vgname": "pve", "thinpool": "data"}, ("pve-1",)),
    "nfs export": (storage("nas-ct", "nfs", "rootdir", 500, 80, shared=1),
                   {"server": "NAS", "export": "/vol1/"}, ("pve-1", "pve-2")),
    # the export's other id is on another node only, it is one export all the same
    "nfs export, other node": (storage("nas-ct", "nfs", "rootdir", 500, 80, shared=1),
                               {"server": "nas", "export": "/vol1"}, ("pve-2",)),
    "zfs dataset inside": (storage("tank-ct", "zfspool", "rootdir", 98, 1),
                           {"pool": "tank/ct", "sparse": 1}, ("pve-2",)),
}


@pytest.mark.parametrize("what", SECOND_ID)
def test_a_second_id_on_the_same_space_adds_none(fake, what):
    nfs(fake)
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    before = read(fake, browse=True)
    row, config, nodes = SECOND_ID[what]
    add_store(fake, row, config, nodes)
    after = read(fake, browse=True)
    assert len(after.datastores) == len(before.datastores) + 1
    assert after.pools[0].capacity() == before.pools[0].capacity()
    # and what is on it is not space nobody accounts for, twice
    gap = _unaccounted_gib(after, tuning, hypervisor="proxmox")
    assert gap.raw == _unaccounted_gib(before, tuning, hypervisor="proxmox").raw


def test_two_datasets_of_one_zpool_count_its_free_space_once(fake):
    before = read(fake).pools[0].capacity()["storage_gib"]
    # each says its own used plus the pool's 60g free
    add_store(fake, storage("fast-vm", "zfspool", "images", 70, 10), {"pool": "fast/vm"})
    add_store(fake, storage("fast-ct", "zfspool", "rootdir", 90, 30), {"pool": "fast/ct"})
    assert read(fake).pools[0].capacity()["storage_gib"] == before + 10 + 30 + 60


def test_the_same_pool_name_on_two_nodes_is_two_pools(fake):
    before = read(fake).pools[0].capacity()["storage_gib"]
    add_store(fake, storage("fast", "zfspool", "images", 70, 10), {"pool": "fast"},
              ("pve-1", "pve-2"))
    assert read(fake).pools[0].capacity()["storage_gib"] == before + 140


def test_a_thin_pool_with_two_ids_promises_the_disks_of_both(fake, monkeypatch):
    row, config, nodes = SECOND_ID["thin pool"]
    add_store(fake, row, config, nodes)
    fake.data["/nodes/pve-1/qemu/100/config"]["scsi1"] = "ct-lvm:vm-100-disk-5,size=200G"
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    provider = OnPremProvider("lab", site_config(usage_window_days=0))
    rows = OnPremWasteCollector(provider, FinOpsTuning()).recommendations(PERIOD)
    thin = [r for r in rows if r.kind == "thin-overcommit"]
    # once, with web-01's 32g and the template's 10g on the one and 200g on the other
    assert len(thin) == 1 and "242 GiB promised on 100 GiB" in thin[0].summary


def test_a_thin_pool_is_not_used_space_of_its_volume_group(fake):
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    before = read(fake, browse=True)
    gap = _unaccounted_gib(before, tuning, hypervisor="proxmox")
    # vg `pve` is 150g: the 100g thin pool, 10g of the system's own, 40g free
    add_store(fake, storage("thick", "lvm", "images", 150, 110), {"vgname": "pve"})
    after = read(fake, browse=True)
    assert after.pools[0].capacity()["storage_gib"] == (
        before.pools[0].capacity()["storage_gib"] + 50)
    thick = store(after, "storage/pve-1/thick")
    assert (thick.capacity_gib, thick.free_gib, thick.provisioned_gib) == (50, 40, 10)
    assert _unaccounted_gib(after, tuning, hypervisor="proxmox").raw == gap.raw + 10


def test_a_down_nodes_storages_are_not_trimmed_twice(fake):
    add_store(fake, storage("thick", "lvm", "images", 150, 110), {"vgname": "pve"})
    seen: dict = {}

    def one_pass():
        with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET, seen=seen) as session:
            return store(session.site(), "storage/pve-1/thick").capacity_gib

    assert one_pass() == 50
    fake.data["/nodes"][0]["status"] = "offline"
    fake.down.add("pve-1")
    assert [one_pass(), one_pass()] == [50, 50]


def test_two_ids_on_one_space_leave_the_gap_together(fake):
    row, config, nodes = SECOND_ID["thin pool"]
    add_store(fake, row, config, nodes)
    # db-01 on pve-2 can't be read, so ceph is out, and with it web-01's own local-lvm
    del fake.data["/nodes/pve-2/qemu/101/config"]
    fake.data["/nodes/pve-1/qemu/100/config"]["scsi1"] = "ceph:vm-100-disk-1,size=8G"
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    # ct-lvm is that thin pool too, with nobody left to claim what's on it
    assert _unaccounted_gib(read(fake, browse=True), tuning, hypervisor="proxmox") is None


def test_the_site_rate_divides_by_the_space_there_is(fake):
    # two ceph pools on one root both report the same 700g free
    add_store(fake, storage("ceph-b", "rbd", "images", 750, 50, shared=1), {"pool": "b"},
              ("pve-1", "pve-2"))
    fake.data["/nodes/pve-1/ceph/pool"].append(ceph_pool("b"))
    pool = read(fake).pools[0]
    gib = pool.capacity()["storage_gib"]
    priced = {"capacity": {"storage_gib": str(gib)}, "rates": {"storage_gib_month": "0.10"}}
    assert site_storage_rate([(pool, priced)]) == Decimal("0.10")


def test_every_call_is_still_a_read(fake):
    replicate(fake)
    read(fake, browse=True)
    assert {r["method"] for r in fake.requests} == {"GET"}


def capacity(fake):
    return read(fake).pools[0].capacity()["storage_gib"]


def test_one_san_group_with_an_id_per_node_is_one_space(fake):
    before = capacity(fake)
    for sid, node in (("san-a", "pve-1"), ("san-b", "pve-2")):
        add_store(fake, storage(sid, "lvm", "images", 1000, 150, shared=1),
                  {"vgname": "san", "shared": 1, "nodes": node}, (node,))
    assert capacity(fake) == before + 1000


@pytest.mark.parametrize(("size", "lun"), [(3000, {}), (1000, {"base": "lun-b:0.0.0.scsi-3600b"})])
def test_two_arrays_with_a_group_of_one_name_are_two(fake, size, lun):
    before = capacity(fake)
    for sid, node, gib in (("san-a", "pve-1", 1000), ("san-b", "pve-2", size)):
        base = {"base": "lun-a:0.0.0.scsi-3600a"} if lun and sid == "san-a" else lun
        add_store(fake, storage(sid, "lvm", "images", gib, 150, shared=1),
                  {"vgname": "vmdata", "shared": 1, "nodes": node, **base}, (node,))
    assert capacity(fake) == before + 1000 + size


def test_a_disk_made_between_two_reads_doesn_t_make_it_two_groups(fake):
    before = capacity(fake)
    for sid, node, used in (("san-a", "pve-1", 150), ("san-b", "pve-2", 182)):
        add_store(fake, storage(sid, "lvm", "images", 1000, used, shared=1),
                  {"vgname": "san", "shared": 1, "nodes": node}, (node,))
    assert capacity(fake) == before + 1000


@pytest.mark.parametrize(("kind", "one", "two"), [
    ("rbd", {"pool": "fast", "namespace": "a"}, {"pool": "fast", "namespace": "b"}),
    ("rbd", {"pool": "a", "data-pool": "ec"}, {"pool": "b", "data-pool": "ec"}),
    ("cifs", {"server": "nas", "share": "vm", "subdir": "/a"},
     {"server": "nas", "share": "vm", "subdir": "/b"}),
])
def test_two_ids_that_only_share_the_space_have_disks_of_their_own(fake, kind, one, two):
    for sid, where in (("s-a", one), ("s-b", two)):
        add_store(fake, storage(sid, kind, "images", 3000, 900, shared=1), where,
                  ("pve-1", "pve-2"))
    config = fake.data["/nodes/pve-2/qemu/101/config"]
    before = guest(read(fake), "qemu/101").committed_gib
    config |= {"scsi4": "s-a:vm-101-disk-0,size=100G", "scsi5": "s-b:vm-101-disk-0,size=300G"}
    assert guest(read(fake), "qemu/101").committed_gib == before + 400


def test_a_disk_on_a_disabled_id_is_billed_off_the_other_one(fake):
    before = {vm.uid: vm.committed_gib for vm in read(fake).vms()}
    assert before["qemu/100"] > 0
    for node in ("pve-1", "pve-2"):
        rows = fake.data[f"/nodes/{node}/storage"]
        old = next(r for r in rows if r["storage"] == "local-lvm")
        rows.append({**old, "storage": "vmdata"})
        old.update(active=0, enabled=0)
        fake.data[f"/nodes/{node}/storage/vmdata/content"] = []
    row = next(r for r in fake.data["/storage"] if r["storage"] == "local-lvm")
    fake.data["/storage"].append({**row, "storage": "vmdata"})
    row["disable"] = 1
    assert {vm.uid: vm.committed_gib for vm in read(fake).vms()} == before


def test_a_disk_listed_again_under_a_second_id_is_billed_once(fake):
    # `qm rescan` does that on ceph, where the two ids have two paths
    row, config, nodes = SECOND_ID["ceph pool"]
    add_store(fake, row, config, nodes)
    only_disk(fake, "ceph:vm-101-disk-1,size=40G")
    once = guest(read(fake), "qemu/101").committed_gib
    fake.data["/nodes/pve-2/qemu/101/config"]["unused0"] = "ceph-ct:vm-101-disk-1,size=40G"
    assert guest(read(fake), "qemu/101").committed_gib == once == 40


def test_the_same_pool_name_on_another_ceph_is_another_pool(fake):
    before = capacity(fake)
    add_store(fake, storage("far", "rbd", "images", 500, 100, shared=1),
              {"pool": "rbd", "monhost": "10.9.0.1"}, ("pve-1", "pve-2"))
    assert capacity(fake) == before + 500


@pytest.mark.parametrize("config", ["read", "refused", "without the storages"])
def test_a_group_not_known_to_hold_the_thin_pool_is_not_trimmed(fake, config):
    add_store(fake, storage("san", "lvm", "images", 1000, 600, shared=1),
              {"vgname": "san", "shared": 1}, ("pve-1", "pve-2"))
    if config == "refused":
        del fake.data["/storage"]
    elif config == "without the storages":
        fake.data["/storage"] = [
            r for r in fake.data["/storage"] if r["storage"] not in ("san", "local-lvm")
        ]
    san = store(read(fake), "storage/san")
    assert (san.capacity_gib, san.free_gib) == (1000, 400)


def test_a_thin_pool_with_two_ids_comes_off_its_group_once(fake):
    row, config, nodes = SECOND_ID["thin pool"]
    add_store(fake, row, config, nodes)
    add_store(fake, storage("thick", "lvm", "images", 150, 110), {"vgname": "pve"})
    thick = store(read(fake), "storage/pve-1/thick")
    assert (thick.capacity_gib, thick.free_gib) == (50, 40)


def test_two_datasets_of_one_pool_may_have_a_disk_of_the_same_name(fake):
    # `tank` and `tank/vms` share the space, not the volumes
    add_store(fake, storage("vms", "zfspool", "images", 98, 30),
              {"pool": "tank/vms", "sparse": 1}, ("pve-2",))
    fake.data["/nodes/pve-2/report"] = report(PVE_2_LVS, [
        *PVE_2_ZFS, *ZFS_APP,
        "tank/vm-101-disk-8      60.0G  700G  10.0G  -",
        "tank/vms/vm-101-disk-8  30.0G  700G  10.0G  -",
    ])
    config = fake.data["/nodes/pve-2/qemu/101/config"]
    config |= {"scsi4": "tank:vm-101-disk-8,size=40G", "scsi5": "vms:vm-101-disk-8,size=40G"}
    fake.data["/nodes/pve-2/qemu/101/pending"] = pending(config)
    assert guest(read(fake, browse=True), "qemu/101").snapshot_seen_gib == 50 + 20


# --- disks that aren't on the pool's storage -------------------------------------------


def only_disk(fake, disk, maxdisk=0):
    config = {"name": "db-01", "cores": 4, "memory": "8192", "scsi0": disk}
    fake.data["/nodes/pve-2/qemu/101/config"] = config
    fake.data["/nodes/pve-2/qemu/101/pending"] = pending(config)
    row = next(r for r in fake.data["/cluster/resources"] if r["vmid"] == 101)
    row["maxdisk"] = maxdisk or row["maxdisk"]


def test_a_disk_handed_through_is_not_billed_as_storage(fake):
    # pve writes the size of the metal into the config and into `maxdisk`
    only_disk(fake, "/dev/disk/by-id/ata-WDC_WD40EFRX,size=3907018584K", 3907018584 * 1024)
    db = guest(read(fake), "qemu/101")
    assert db.committed_gib == 0 and db.datastores == ()


def test_a_raw_lun_is_not_billed_as_storage(fake):
    # a lun's storage says total 0, it is no capacity of the pool either
    empty = {**storage("san-lun", "iscsi", "images", 1, 0, shared=1), "total": 0, "avail": 0}
    add_store(fake, empty, {"portal": "nas", "target": "iqn.x", "shared": 1}, ("pve-1", "pve-2"))
    only_disk(fake, "san-lun:0.0.1.scsi-36001405aaa,size=2T")
    assert guest(read(fake), "qemu/101").committed_gib == 0


# --- what a guest that is off gives back -------------------------------------------------


def findings(fake, monkeypatch, kind):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    provider = OnPremProvider("lab", site_config(usage_window_days=0))
    rows = OnPremWasteCollector(
        provider, FinOpsTuning(onprem_min_savings_usd=0)
    ).recommendations(PERIOD)
    return {r.resource.resource_id: r for r in rows if r.kind == kind}


@pytest.mark.parametrize(("where", "used"), [("local-lvm", 50), ("ceph", 300)])
def test_a_disk_of_unknown_fill_gives_back_what_its_storage_holds_at_most(
    fake, monkeypatch, where, used
):
    # an lv pve switched off prints no data%, a ceph image has no report at all
    only_disk(fake, f"{where}:vm-101-disk-0,size=1000G")
    if where == "local-lvm":
        fake.data["/nodes/pve-2/report"] = report(
            [lv("vm-101-disk-0", 1000), *PVE_2_LVS], [*PVE_2_ZFS, *ZFS_APP]
        )
    row = findings(fake, monkeypatch, "stopped-vm")["db-01"]
    assert f"up to {used} GiB" in row.summary and "may give back less" in row.summary
    assert row.approximate and row.estimated_savings.amount > 0


def test_a_disk_of_known_fill_gives_back_what_it_holds(fake, monkeypatch):
    only_disk(fake, "local-lvm:vm-101-disk-0,size=1000G")
    fake.data["/nodes/pve-2/report"] = report(
        [lv("vm-101-disk-0", 1000, attr="Vwi-a-tz--", data="2.00"), *PVE_2_LVS],
        [*PVE_2_ZFS, *ZFS_APP],
    )
    row = findings(fake, monkeypatch, "stopped-vm")["db-01"]
    assert "20 GiB" in row.summary and "up to" not in row.summary


def test_a_template_linked_clones_live_on_is_no_finding(fake, monkeypatch):
    assert "tmpl-debian" in findings(fake, monkeypatch, "template-disk")
    config = {"name": "node-0", "cores": 1, "memory": "1024",
              "scsi0": "local-lvm:base-102-disk-0/vm-500-disk-0,size=10G"}
    fake.data["/cluster/resources"].append(
        {"id": "qemu/500", "type": "qemu", "vmid": 500, "name": "node-0", "node": "pve-1",
         "status": "running", "maxcpu": 1, "maxmem": GIB, "maxdisk": 10 * GIB, "template": 0}
    )
    fake.data["/nodes/pve-1/qemu/500/config"] = config
    fake.data["/nodes/pve-1/qemu/500/pending"] = pending(config)
    assert "tmpl-debian" not in findings(fake, monkeypatch, "template-disk")
