"""proxmox leftover volumes: unused disks, orphan and stray volumes, and what stays live.

the fake token is PVEAuditor, the only role clont asks for: content lists hide every
guest volume, so lvm and zfs are read off the node report and ceph isn't judged
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from clont.finops.base import FinOpsTuning
from clont.finops.onprem import volumes
from clont.finops.onprem.waste import OnPremWasteCollector, _unaccounted_gib
from clont.providers.onprem.provider import OnPremProvider
from clont.providers.onprem.proxmox import _report_volumes
from tests.test_proxmox_inventory import (
    GIB,
    NOW,
    PERIOD,
    SECRET,
    FakeApi,
    ProxmoxInventory,
    api,
    site_config,
    storage,
)

OLD = int(NOW) - 30 * 86400
LVS_HEAD = (
    "  LV                VG   Attr       LSize    Pool Origin          Data%  Meta%  Move Log "
    "Cpy%Sync Convert"
)
ZFS_HEAD = "NAME                     USED  AVAIL  REFER  MOUNTPOINT"
# what every report has around the two sections clont reads
PREAMBLE = "==== general system info ====\n\n# hostname\npve-1\n\n# pveversion --verbose\n" \
    "proxmox-ve: 9.1.0 (running kernel: 6.17.2-1-pve)\n\n==== info about volumes ====\n"
TAIL = "\n# pvesm status\nName Type Status Total Used Available %\n"


def lv(name, gib, *, origin="", data="", vg="pve", attr="Vwi---tz--", pool="data"):
    # an inactive thin volume prints no data%, an active one does
    return f"  {name:<17} {vg:<4} {attr} {gib:>7.2f}g {pool} {origin:<15} {data}".rstrip()


def report(lvs, zfs=()):
    lines = [PREAMBLE, "# lvs", LVS_HEAD,
             "  data              pve  twi-aotz--  100.00g                      6.28   1.60",
             "  root              pve  -wi-ao----  <17.31g",
             "  osd-block-e0ff    ceph-e188 -wi-ao---- <100.00g",
             *lvs, "", "# zfs list", ZFS_HEAD, *zfs, TAIL]
    return "\n".join(lines)


def pending(config):
    # what /pending answers when nothing is pending: every key with its current value
    return [{"key": k, "value": v} for k, v in config.items()]


PVE_1_LVS = [
    lv("vm-100-disk-0", 32, attr="Vwi-aotz--", data="40.00"),  # web-01, running
    lv("base-102-disk-0", 10, attr="Vri---tz-k"),               # the template's base
    lv("vm-150-disk-0", 20),                                    # orphan: no guest 150
    lv("vm-100-disk-1", 6),                                     # only a snapshot names it
    lv("vm-100-state-before-upgrade", 4),                       # a snapshot's saved ram
    lv("vm-100-cloudinit", 0.004),                              # cloud-init drive, a cdrom
]
PVE_2_LVS = [
    lv("vm-200-disk-0", 8, attr="Vwi-aotz--", data="25.00"),    # dns-01, running
    lv("vm-200-disk-1", 5),                                     # unused0 of dns-01
    lv("vm-100-disk-0", 32),                                    # web-01 runs on pve-1
    lv("vm-101-disk-2", 16, attr="Vwi-a-tz--", data="50.00"),   # stray: db-01 names it nowhere
    lv("vm-101-disk-3", 8),                                     # added, pending a reboot
    # a thin snapshot of dns-01's disk: the guest's snapshot, no volume of its own
    lv("snap_vm-200-disk-0_pre", 8, attr="Vri---tz-k", origin="vm-200-disk-0"),
]
PVE_2_ZFS = [
    "tank                     3.1G  96.4G    96K  /tank",
    "tank/subvol-170-disk-0   3.0G  5.00G   3.0G  /tank/subvol-170-disk-0",  # orphan ct disk
]
GUEST_PATHS = ("/vms", "/vms/150", "/vms/152", "/vms/160", "/vms/170", "/vms/191", "/vms/400")


def leftover_api():
    data = api()
    # PVEAuditor: the content lists hide every guest volume
    for path in list(data):
        if path.endswith("/content"):
            data[path] = []
    data["/nodes/pve-2/storage"].append(storage("tank", "zfspool", "images,rootdir", 100, 4))
    data["/nodes/pve-2/storage/tank/content"] = []
    data["/storage"] = [
        {"storage": "local", "type": "dir", "path": "/var/lib/vz", "content": "iso"},
        {"storage": "local-lvm", "type": "lvmthin", "vgname": "pve", "thinpool": "data"},
        {"storage": "tank", "type": "zfspool", "pool": "tank", "sparse": 1},
        {"storage": "ceph", "type": "rbd", "pool": "rbd", "shared": 1},
    ]
    data["/nodes/pve-1/report"] = report(PVE_1_LVS)
    data["/nodes/pve-2/report"] = report(PVE_2_LVS, PVE_2_ZFS)
    data["/nodes/pve-1/qemu/100/config"]["ide0"] = "local-lvm:vm-100-cloudinit,media=cdrom"
    data["/nodes/pve-2/lxc/200/config"]["unused0"] = "local-lvm:vm-200-disk-1"
    for path in ("/nodes/pve-1/qemu/100", "/nodes/pve-2/qemu/101", "/nodes/pve-1/qemu/102",
                 "/nodes/pve-2/lxc/200"):
        data[f"{path}/pending"] = pending(data[f"{path}/config"])
    data["/nodes/pve-2/qemu/101/pending"].append(
        {"key": "scsi2", "pending": "local-lvm:vm-101-disk-3,size=8G"}
    )
    base = data["/nodes/pve-1/qemu/100/config"]
    data["/nodes/pve-1/qemu/100/snapshot/base/config"] = {
        **base, "scsi1": "local-lvm:vm-100-disk-1,size=6G", "snaptime": OLD,
    }
    data["/nodes/pve-1/qemu/100/snapshot/before-upgrade/config"] = {
        **base, "vmstate": "local-lvm:vm-100-state-before-upgrade,size=4G", "snaptime": OLD,
    }
    data["/nodes/pve-1/tasks"] = []
    data["/nodes/pve-2/tasks"] = []
    data["/cluster/replication"] = []
    # PVEAuditor on /, the fake answers every path the same
    data["/access/permissions"] = {
        path: {"VM.Audit": 1, "Datastore.Audit": 1, "Sys.Audit": 1} for path in GUEST_PATHS
    }
    return data


def add_lv(fake, node, line):
    path = f"/nodes/{node}/report"
    fake.data[path] = fake.data[path].replace("\n\n# zfs list", f"\n{line}\n\n# zfs list")


def add_zfs(fake, line, node="pve-2"):
    fake.data[f"/nodes/{node}/report"] = report(PVE_2_LVS, [*PVE_2_ZFS, line])


def drop_lv(fake, node, name):
    path = f"/nodes/{node}/report"
    fake.data[path] = "\n".join(
        line for line in fake.data[path].splitlines() if not line.lstrip().startswith(name + " ")
    )


def may_change_ceph(fake):
    """a token that holds Datastore.Allocate on ceph anyway: its content list is whole"""
    fake.data["/access/permissions"]["/storage/ceph"] = {"Datastore.Allocate": 1}
    fake.data["/nodes/pve-1/storage/ceph/content"] = [
        vol("ceph:vm-101-disk-0", 101, 64),
        vol("ceph:vm-101-disk-1", 101, 1),
        vol("ceph:vm-101-disk-9", 101, 16, ctime=None),  # stray: db-01 names it nowhere
        vol("ceph:vm-103-disk-0", 103, 20, ctime=None),  # 103 sits on the offline node
    ]


def vol(volid, vmid, gib, ctime=OLD, content="images"):
    out = {"volid": volid, "format": "raw", "size": gib * GIB, "vmid": str(vmid),
           "content": content}
    if ctime is not None:
        out["ctime"] = ctime
    return out


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi(leftover_api())
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    return found


def browse(fake):
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        return session.site(browse=True)


def verdict(fake, *, days=30, seen=None, **tuning):
    """two passes `days` apart, as the daemon makes them: the node report keeps no create
    time, so the age is how long nothing pointed at a volume"""
    site = browse(fake)
    now = datetime.now(UTC)
    memory = {} if seen is None else seen
    volumes.judge(site, FinOpsTuning(**tuning), now - timedelta(days=days), memory)
    return volumes.judge(site, FinOpsTuning(**tuning), now, memory), site


def kinds(found):
    return {(row.kind, row.volid, row.datastore.name) for row in found.leftovers}


# --- the node report -----------------------------------------------------------------

# lab-pve's own report, pve 9.3, cut to the two sections and trimmed of trailing blanks
LAB_PVE_1 = """# lvs
  LV                                             VG                                        Attr       LSize    Pool Origin Data%  Meta%  Move Log Cpy%Sync Convert
  osd-block-e0ff0138-9238-493b-a4c2-113deac94b21 ceph-e18867a5-5a0c-46ba-bb17-0cee5e2404c9 -wi-ao---- <100.00g
  data                                           pve                                       twi-aotz--   10.43g             6.28   1.60
  root                                           pve                                       -wi-ao----  <17.31g
  swap                                           pve                                       -wi-ao----   <4.88g
  vm-100-disk-0                                  pve                                       Vwi-aotz--    8.00g data        0.00
  vm-190-disk-0                                  pve                                       Vwi-a-tz--    1.00g data        0.00
  vm-200-disk-0                                  pve                                       Vwi-aotz--    4.00g data        16.38

# zfs list
NAME   USED  AVAIL  REFER  MOUNTPOINT
tank   420K  96.4G    96K  /tank
"""
LAB_PVE_2 = """# lvs
  LV                                             VG                                        Attr       LSize    Pool Origin        Data%  Meta%  Move Log Cpy%Sync Convert
  osd-block-8db26026-2e34-4d6c-8789-8b2c47df9e86 ceph-326201a0-ec0d-43fe-8d25-93895668743a -wi-ao---- <100.00g
  data                                           pve                                       twi-aotz--   10.43g                    0.00   1.58
  root                                           pve                                       -wi-ao----  <17.31g
  snap_vm-101-disk-0_before-upgrade              pve                                       Vri---tz-k   16.00g data vm-101-disk-0
  swap                                           pve                                       -wi-ao----   <4.88g
  vm-101-disk-0                                  pve                                       Vwi---tz--   16.00g data

# zfs list
NAME                     USED  AVAIL  REFER  MOUNTPOINT
tank                     572K  96.4G    96K  /tank
tank/subvol-187-disk-1    96K  1024M    96K  /tank/subvol-187-disk-1
tank/vm-187-disk-0        56K  96.4G    56K  -
"""
THIN = {"type": "lvmthin", "vgname": "pve", "thinpool": "data"}


def test_the_lab_report_names_every_thin_volume_with_what_it_holds():
    assert _report_volumes(LAB_PVE_1, THIN) == [
        ("vm-100-disk-0", 0, True), ("vm-190-disk-0", 0, True),
        ("vm-200-disk-0", int(4 * GIB * 0.1638), True),
    ]
    # a thin snapshot is the guest's, an inactive volume prints no data%: its size, and
    # that it is only what it may hold
    assert _report_volumes(LAB_PVE_2, THIN) == [("vm-101-disk-0", 16 * GIB, False)]


def test_the_lab_report_names_zfs_children_of_the_pool_only():
    assert _report_volumes(LAB_PVE_2, {"type": "zfspool", "pool": "tank"}) == [
        ("subvol-187-disk-1", 96 * 1024, True), ("vm-187-disk-0", 56 * 1024, True),
    ]
    assert _report_volumes(LAB_PVE_1, {"type": "zfspool", "pool": "tank"}) == []
    # a pool under a parent dataset
    nested = "# zfs list\nNAME USED AVAIL REFER MOUNTPOINT\nrpool/data/vm-5-disk-0 2G 9G 2G -\n"
    assert _report_volumes(nested, {"type": "zfspool", "pool": "rpool/data"}) == [
        ("vm-5-disk-0", 2 * GIB, True),
    ]


def test_a_linked_clone_prints_its_base_as_origin():
    line = "  vm-181-disk-0 pve Vwi-a-tz-- 4.00g data base-180-disk-0 25.00"
    assert _report_volumes(f"# lvs\n{LVS_HEAD}\n{line}\n", THIN) == [
        ("vm-181-disk-0", GIB, True),
    ]


def test_thick_lvm_takes_plain_volumes_of_its_group():
    text = f"""# lvs
{LVS_HEAD}
  vm-300-disk-0 san -wi-a----- 50.00g
  vm-301-disk-0.qcow2 san -wi------- <8.01g
  data san twi-aotz-- 10.00g
  vm-302-disk-0 san Vwi-a-tz-- 1.00g data
  vm-303-disk-0 other -wi-a----- 1.00g
"""
    assert [name for name, *_ in _report_volumes(text, {"type": "lvm", "vgname": "san"})] == [
        "vm-300-disk-0", "vm-301-disk-0.qcow2",
    ]


def test_a_report_without_the_section_reads_as_unknown_not_empty():
    assert _report_volumes("# pvesm status\n", THIN) is None
    assert _report_volumes(LAB_PVE_1, {"type": "rbd", "pool": "rbd"}) is None


# --- what the pass finds -------------------------------------------------------------


def test_the_cost_pass_reads_no_pointers(fake):
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        site = session.site()
    assert site.volumes is None
    assert not [r for r in fake.requests if r["path"].endswith(("/pending", "/tasks"))]
    # the report it does read, for what thin disks hold: once a node
    reports = [r["path"] for r in fake.requests if r["path"].endswith("/report")]
    assert sorted(reports) == ["/nodes/pve-1/report", "/nodes/pve-2/report"]


def test_every_call_is_a_read(fake):
    verdict(fake)
    methods = {(r["method"], r["path"]) for r in fake.requests if r["method"] != "GET"}
    assert methods <= {("POST", "/access/ticket")}


def test_orphan_and_stray_volumes_are_found(fake):
    found, _ = verdict(fake)
    assert kinds(found) == {
        (volumes.ORPHAN_VOLUME, "local-lvm:vm-150-disk-0", "pve-1/local-lvm"),
        (volumes.STRAY_VOLUME, "local-lvm:vm-101-disk-2", "pve-2/local-lvm"),
        # the same volid on another node's local storage is another volume
        (volumes.STRAY_VOLUME, "local-lvm:vm-100-disk-0", "pve-2/local-lvm"),
        (volumes.ORPHAN_VOLUME, "tank:subvol-170-disk-0", "pve-2/tank"),
    }
    stray = next(r for r in found.leftovers if r.volid == "local-lvm:vm-101-disk-2")
    assert stray.vm.name == "db-01" and stray.vmid == "101" and stray.doubts == ()
    # an active thin volume holds its data%, an inactive one counts its size
    assert stray.size_gib == 8
    orphan = next(r for r in found.leftovers if r.volid == "local-lvm:vm-150-disk-0")
    assert orphan.vm is None and orphan.size_gib == 20 and orphan.seen
    assert next(r for r in found.leftovers if r.datastore.name == "pve-2/tank").size_gib == 3


def test_what_a_guest_points_at_from_anywhere_stays_live(fake):
    found, _ = verdict(fake)
    flagged = {(row.volid, row.datastore.name) for row in found.leftovers}
    # snapshot-only disk, saved ram, cloud-init, a pending disk, a template's base
    for volid in ("local-lvm:vm-100-disk-1", "local-lvm:vm-100-state-before-upgrade",
                  "local-lvm:vm-100-cloudinit", "local-lvm:base-102-disk-0"):
        assert (volid, "pve-1/local-lvm") not in flagged, volid
    assert ("local-lvm:vm-101-disk-3", "pve-2/local-lvm") not in flagged
    # a thin snapshot is no volume
    assert not [v for v in browse(fake).volumes.volumes if "snap_" in v.volid]


def test_ceph_is_not_judged_and_the_reason_asks_for_nothing(fake):
    found, site = verdict(fake)
    assert "ceph" in found.skipped
    why = found.skipped["ceph"]
    assert "read-only" in why
    for grant in ("VM.Config.Disk", "Datastore.Allocate", "grant", "needs"):
        assert grant not in why
    assert {uid for uid in site.volumes.listed} == {
        "storage/pve-1/local-lvm", "storage/pve-2/local-lvm", "storage/pve-2/tank",
    }


def test_unused_disks_are_read_off_the_config_and_sized_off_the_report(fake):
    found, _ = verdict(fake)
    [row] = found.unused
    assert (row.vm.name, row.slot, row.volid, row.size_gib) == (
        "dns-01", "unused0", "local-lvm:vm-200-disk-1", 5,
    )


def test_an_unused_disk_on_ceph_shows_with_no_size(fake):
    fake.data["/nodes/pve-2/qemu/101/config"]["unused1"] = "ceph:vm-101-disk-9"
    fake.data["/nodes/pve-2/qemu/101/pending"] = pending(fake.data["/nodes/pve-2/qemu/101/config"])
    found, _ = verdict(fake)
    row = next(r for r in found.unused if r.slot == "unused1")
    assert row.size_gib is None


def test_an_unused_disk_a_snapshot_names_says_which(fake):
    # pve keeps such a disk as unusedN and refuses to free it: "volume is still in use
    # (snapshot?)". seen live on lab-pve
    fake.data["/nodes/pve-1/qemu/100/config"]["unused0"] = "local-lvm:vm-100-disk-1"
    found, _ = verdict(fake)
    held = {row.vm.name: row.snapshots for row in found.unused}
    assert held == {"web-01": ("base",), "dns-01": ()}


def test_the_unused_disk_finding_names_the_snapshot_holding_it(provider, fake):
    fake.data["/nodes/pve-1/qemu/100/config"]["unused0"] = "local-lvm:vm-100-disk-1"
    found = {r.resource.resource_id: r for r in recs(provider)
             if r.kind == volumes.UNUSED_DISK}
    held = found["web-01:unused0"].summary
    assert "snapshot base still holds it" in held and "hardware tab" not in held
    assert "hardware tab" in found["dns-01:unused0"].summary


def test_a_locked_or_busy_guest_gets_no_verdict(fake):
    fake.data["/nodes/pve-2/qemu/101/config"]["lock"] = "migrate"
    fake.data["/nodes/pve-1/tasks"] = [{"upid": "UPID:pve-1:x:qmrestore:150:root@pam:",
                                        "type": "qmrestore", "id": "150"}]
    found, _ = verdict(fake)
    assert {row.volid for row in found.leftovers} == {
        "local-lvm:vm-100-disk-0", "tank:subvol-170-disk-0",
    }


def test_a_replica_on_the_target_node_is_live(fake):
    fake.data["/cluster/replication"] = [{"id": "100-0", "guest": 100, "target": "pve-2",
                                         "type": "local", "jobnum": 0}]
    found, _ = verdict(fake)
    assert "local-lvm:vm-100-disk-0" not in {row.volid for row in found.leftovers}


def test_a_linked_clone_holds_its_base(fake):
    fake.data["/nodes/pve-2/lxc/200/config"]["rootfs"] = (
        "local-lvm:base-102-disk-0/vm-200-disk-0,size=8G"
    )
    fake.data["/nodes/pve-2/lxc/200/pending"] = pending(fake.data["/nodes/pve-2/lxc/200/config"])
    add_lv(fake, "pve-2", lv("base-102-disk-0", 10, attr="Vri---tz-k"))
    found, _ = verdict(fake)
    flagged = {(row.volid, row.datastore.name) for row in found.leftovers}
    assert ("local-lvm:base-102-disk-0", "pve-2/local-lvm") not in flagged


def test_a_report_missing_a_disk_the_guests_name_judges_nothing_on_it(fake):
    drop_lv(fake, "pve-2", "vm-200-disk-0")
    found, _ = verdict(fake)
    assert "missing 1 disk(s)" in found.skipped["pve-2/local-lvm"]
    assert "VM.Config.Disk" not in found.skipped["pve-2/local-lvm"]
    assert all(row.datastore.name != "pve-2/local-lvm" for row in found.leftovers)
    assert {row.datastore.name for row in found.leftovers} == {"pve-1/local-lvm", "pve-2/tank"}


def test_a_refused_report_judges_that_node_s_storages_only(fake):
    fake.deny.add("/nodes/pve-2/report")
    found, _ = verdict(fake)
    assert "node report of pve-2" in found.skipped["pve-2/local-lvm"]
    assert "pve-2/tank" in found.skipped
    assert {row.datastore.name for row in found.leftovers} == {"pve-1/local-lvm"}
    # asked once for both of its storages
    assert len([r for r in fake.requests if r["path"] == "/nodes/pve-2/report"]) == 1


def test_an_unreadable_storage_config_judges_no_report_storage(fake):
    fake.deny.add("/storage")
    found, _ = verdict(fake)
    assert found.leftovers == ()
    assert set(found.skipped) == {"pve-1/local-lvm", "pve-2/local-lvm", "pve-2/tank", "ceph"}


@pytest.mark.parametrize("path", ["/cluster/replication", "/nodes/pve-1/tasks"])
def test_an_unreadable_task_or_replication_list_judges_nothing(fake, path):
    fake.deny.add(path)
    found, _ = verdict(fake)
    assert found.leftovers == ()
    assert set(found.skipped) == {"pve-1/local-lvm", "pve-2/local-lvm", "pve-2/tank", "ceph"}
    assert "didn't come back" in found.skipped["pve-2/tank"]


def test_a_token_that_sees_no_guest_of_a_vmid_calls_nothing_an_orphan(fake):
    # a role on /vms replaces the auditor's from / rather than adding to it: a token
    # with VM.Audit on /vms but none on /vms/150 would read every disk of 150 as nobody's
    fake.data["/access/permissions"] = {"/vms": {"VM.Audit": 1}, "/vms/150": {"Sys.Audit": 1}}
    found, _ = verdict(fake)
    assert volumes.ORPHAN_VOLUME not in {row.kind for row in found.leftovers}
    asked = [r["query"] for r in fake.requests if r["path"] == "/access/permissions"]
    assert {"path": "/vms/150"} in asked and {"path": "/vms/170"} in asked


def test_a_token_that_sees_guests_only_through_a_pool_judges_nothing(fake):
    # no VM.Audit on /vms: a guest outside its pools is hidden, and so is what it uses
    fake.data["/access/permissions"] = {"/vms": {"Datastore.Audit": 1}}
    found, _ = verdict(fake)
    assert found.leftovers == ()
    assert len(found.skipped) == 4
    assert found.skipped["pve-1/local-lvm"] == "the token may not see every guest"
    # unused disks are read off configs it can see, they still show
    assert [row.slot for row in found.unused] == ["unused0"]


def test_a_token_that_may_change_ceph_gets_its_whole_list(fake):
    # never asked for, but a token that has it reads more: still only reads
    may_change_ceph(fake)
    found, _ = verdict(fake)
    assert "ceph" not in found.skipped
    stray = next(r for r in found.leftovers if r.volid == "ceph:vm-101-disk-9")
    assert stray.doubts == (volumes.SHARED_DOUBT,) and stray.kind == volumes.STRAY_VOLUME
    # 103's node is offline, its config unread: blind
    assert "ceph:vm-103-disk-0" not in {r.volid for r in found.leftovers}


def test_a_listed_create_time_beats_first_sight(fake):
    # a token that may list lvm volumes knows when they were made: one pass is enough
    fake.data["/access/permissions"]["/storage/local-lvm"] = {"Datastore.Allocate": 1}
    fake.data["/nodes/pve-1/storage/local-lvm/content"] = [
        vol("local-lvm:vm-150-disk-0", 150, 20),
    ]
    site = browse(fake)
    found = volumes.judge(site, FinOpsTuning(), datetime.now(UTC), {})
    [row] = [r for r in found.leftovers if r.volid == "local-lvm:vm-150-disk-0"]
    assert not row.seen and row.created == datetime.fromtimestamp(OLD, UTC)
    # the report's size, what it holds, not the list's
    assert row.size_gib == 20


# --- age -----------------------------------------------------------------------------


def test_without_a_create_time_the_age_is_how_long_it_stayed_unreferenced(fake):
    site = browse(fake)
    now = datetime.now(UTC)
    seen: dict = {}
    first = volumes.judge(site, FinOpsTuning(), now, seen)
    assert first.leftovers == ()
    assert seen["storage/pve-1/local-lvm:vm-150-disk-0"] == now
    week = now + timedelta(days=8)
    later = volumes.judge(site, FinOpsTuning(), week, seen)
    row = next(r for r in later.leftovers if r.volid == "local-lvm:vm-150-disk-0")
    assert row.seen and row.created == now and row.kind == volumes.ORPHAN_VOLUME
    # with no memory (a one-shot run) a storage with no create time judges nothing
    assert volumes.judge(site, FinOpsTuning(), week).leftovers == ()


def test_a_volume_first_seen_a_day_ago_is_live(fake):
    add_lv(fake, "pve-1", lv("vm-152-disk-0", 1))
    seen = {"storage/pve-1/local-lvm:vm-152-disk-0": datetime.now(UTC) - timedelta(days=1)}
    found, _ = verdict(fake, seen=seen)
    assert "local-lvm:vm-152-disk-0" not in {r.volid for r in found.leftovers}


def test_a_volume_that_gets_pointed_at_starts_over(fake):
    add_lv(fake, "pve-2", lv("vm-101-disk-4", 2))
    seen: dict = {}
    volumes.judge(browse(fake), FinOpsTuning(), datetime.now(UTC), seen)
    assert "storage/pve-2/local-lvm:vm-101-disk-4" in seen
    fake.data["/nodes/pve-2/qemu/101/config"]["scsi3"] = "local-lvm:vm-101-disk-4,size=2G"
    fake.data["/nodes/pve-2/qemu/101/pending"] = pending(fake.data["/nodes/pve-2/qemu/101/config"])
    volumes.judge(browse(fake), FinOpsTuning(), datetime.now(UTC), seen)
    assert "storage/pve-2/local-lvm:vm-101-disk-4" not in seen


def test_the_waste_pass_keeps_the_memory_on_the_provider(provider, fake):
    recs(provider)
    key = "storage/pve-1/local-lvm:vm-150-disk-0"
    provider.volume_seen[key] -= timedelta(days=8)
    provider._browsed = None  # a day later: a fresh pass
    row = next(r for r in recs(provider)
               if r.resource.resource_id == "pve-1/local-lvm:vm-150-disk-0")
    assert "no create time is readable" in row.summary and "8 days" in row.summary


def test_a_refused_pending_read_blinds_only_that_guest(fake):
    fake.deny.add("/nodes/pve-2/qemu/101/pending")
    found, _ = verdict(fake)
    assert "local-lvm:vm-101-disk-2" not in {row.volid for row in found.leftovers}
    assert "local-lvm:vm-150-disk-0" in {row.volid for row in found.leftovers}


def test_vsphere_and_the_cost_pass_get_no_verdict():
    from clont.providers.onprem.inventory import SiteInventory

    assert volumes.judge(SiteInventory(pools=()), FinOpsTuning(), datetime.now(UTC)) is None


# --- the waste pass ------------------------------------------------------------------


@pytest.fixture
def provider(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    return OnPremProvider("lab", site_config(usage_window_days=0))


def recs(provider, **tuning):
    return OnPremWasteCollector(provider, FinOpsTuning(**tuning)).recommendations(PERIOD)


def aged_recs(provider, days=30, **tuning):
    """a pass, then another `days` later: what the daemon sees after a month"""
    recs(provider, **tuning)
    for key in provider.volume_seen:
        provider.volume_seen[key] -= timedelta(days=days)
    provider._browsed = None
    return recs(provider, **tuning)


def test_the_waste_pass_prices_each_leftover(provider):
    found: dict[str, list] = {}
    for r in aged_recs(provider):
        found.setdefault(r.kind, []).append(r)
    orphans = found[volumes.ORPHAN_VOLUME]
    strays = found[volumes.STRAY_VOLUME]
    [unused] = found[volumes.UNUSED_DISK]
    assert {r.resource.resource_id for r in orphans} == {
        "pve-1/local-lvm:vm-150-disk-0", "pve-2/tank:subvol-170-disk-0",
    }
    assert {r.resource.resource_id for r in strays} == {
        "pve-2/local-lvm:vm-101-disk-2", "pve-2/local-lvm:vm-100-disk-0",
    }
    assert unused.resource.resource_id == "dns-01:unused0"
    # an inactive thin volume prints no data%: its size is only what it may hold
    inactive = {"pve-1/local-lvm:vm-150-disk-0", "pve-2/local-lvm:vm-100-disk-0",
                "dns-01:unused0"}
    for r in (*orphans, *strays, unused):
        if r.resource.resource_id in inactive:
            assert r.estimated_savings.amount == 0, r
            assert "up to ~" in r.summary and "isn't active" in r.summary
        else:
            assert r.estimated_savings.amount > 0, r
            assert "up to" not in r.summary
        assert r.approximate
        assert "delete" not in r.summary.lower()
        for grant in ("VM.Config.Disk", "Datastore.Allocate"):
            assert grant not in r.summary
    orphan = next(r for r in orphans if "150" in r.resource.resource_id)
    assert "guest 150" in orphan.summary and "20 GiB" in orphan.summary
    assert "first saw it 30 days ago" in orphan.summary


def test_one_pass_prices_no_volume_it_has_no_age_for(provider):
    assert {r.kind for r in recs(provider)} & {volumes.ORPHAN_VOLUME, volumes.STRAY_VOLUME} \
        == set()


def test_a_stray_and_an_unused_disk_route_like_their_guest(provider, fake):
    for row in fake.data["/cluster/resources"]:
        if row["vmid"] == 101:
            row.update(tags="team-data", pool="db")
        if row["vmid"] == 200:
            row.update(tags="owner-ops")
    rows = aged_recs(provider)
    stray = next(r for r in rows if r.resource.resource_id == "pve-2/local-lvm:vm-101-disk-2")
    unused = next(r for r in rows if r.kind == volumes.UNUSED_DISK)
    assert dict(stray.resource.tags) == {"team": "data", "pool": "db"}
    assert stray.resource.place == ("pool/db", "lab-pve")
    assert dict(unused.resource.tags) == {"owner": "ops"}
    # an orphan has no guest, so the storage's cluster is all it has
    orphan = next(r for r in rows if r.kind == volumes.ORPHAN_VOLUME)
    assert orphan.resource.tags == () and orphan.resource.place == ("lab-pve",)


def test_an_unused_disk_of_a_stopped_guest_is_priced_once(provider, fake):
    fake.data["/nodes/pve-2/qemu/101/config"]["unused1"] = "local-lvm:vm-101-disk-2"
    fake.data["/nodes/pve-2/qemu/101/pending"] = pending(fake.data["/nodes/pve-2/qemu/101/config"])
    rows = aged_recs(provider)
    unused = next(r for r in rows if r.resource.resource_id == "db-01:unused1")
    # db-01 is stopped: its whole disk is the stopped-vm line, this one is $0
    assert unused.estimated_savings.amount == 0
    assert "stopped-vm" in unused.summary
    assert "local-lvm:vm-101-disk-2" not in {
        r.summary.split(" ", 1)[0] for r in rows if r.kind == volumes.STRAY_VOLUME
    }


def test_small_leftovers_on_one_storage_fold_into_one_row(provider, fake):
    add_lv(fake, "pve-1", lv("vm-152-disk-0", 1))
    rows = aged_recs(provider, onprem_min_savings_usd=10_000)
    ids = {
        r.resource.resource_id for r in rows
        if r.kind in (volumes.ORPHAN_VOLUME, volumes.STRAY_VOLUME)
    }
    # two or more small orphans on a storage fold, a storage with one keeps it as it is,
    # and a stray keeps its own row: it has a guest to go to
    assert ids == {
        "pve-1/local-lvm:small-leftovers", "pve-2/local-lvm:vm-101-disk-2",
        "pve-2/local-lvm:vm-100-disk-0", "pve-2/tank:subvol-170-disk-0",
    }
    folded = next(r for r in rows if r.resource.resource_id == "pve-1/local-lvm:small-leftovers")
    assert "vm-150-disk-0" in folded.summary and "vm-152-disk-0" in folded.summary
    # neither is active, so neither has a price
    assert "up to ~21 GiB together" in folded.summary
    assert folded.estimated_savings.amount == 0


def test_a_folded_row_prices_what_its_active_volumes_hold(provider, fake):
    add_lv(fake, "pve-1", lv("vm-152-disk-0", 4, attr="Vwi-a-tz--", data="50.00"))
    alone = next(r for r in aged_recs(provider)
                 if r.resource.resource_id == "pve-1/local-lvm:vm-152-disk-0")
    assert alone.estimated_savings.amount > 0 and "~2.0 GiB" in alone.summary
    provider._browsed = None
    folded = next(r for r in recs(provider, onprem_min_savings_usd=10_000)
                  if r.resource.resource_id == "pve-1/local-lvm:small-leftovers")
    # 20 of the inactive orphan 150 at most, 2 held by 152
    assert "up to ~22 GiB together" in folded.summary
    assert folded.estimated_savings.amount == alone.estimated_savings.amount


def test_a_snapshot_list_that_doesnt_come_back_leaves_its_guest_blind(fake):
    # web-01's config names a parent: what its snapshots point at is unknown, and
    # vm-100-disk-1 and its saved ram state would read as strays
    del fake.data["/nodes/pve-1/qemu/100/snapshot"]
    found, _ = verdict(fake)
    volids = {row.volid for row in found.leftovers}
    assert not volids & {"local-lvm:vm-100-disk-1", "local-lvm:vm-100-state-before-upgrade"}
    assert "local-lvm:vm-150-disk-0" in volids


def test_two_storages_on_one_thin_pool_are_not_judged(fake):
    # `fast` and `local-lvm` both list every lv of pve/data, a guest names one of them
    fake.data["/storage"].append({"storage": "fast", "type": "lvmthin", "vgname": "pve",
                                  "thinpool": "data", "nodes": "pve-1"})
    fake.data["/nodes/pve-1/storage"].append(storage("fast", "lvmthin", "images", 100, 4))
    fake.data["/nodes/pve-1/storage/fast/content"] = []
    found, _ = verdict(fake)
    assert not [row for row in found.leftovers if row.key.startswith("storage/pve-1/")]
    assert "the same thin pool" in found.skipped["pve-1/fast"]
    assert "fast" in found.skipped["pve-1/local-lvm"]
    # pve-2 has no twin, its stray is still said
    assert "local-lvm:vm-101-disk-2" in {row.volid for row in found.leftovers}


def test_only_the_parts_clont_reads_are_kept_of_a_node_report(fake):
    key = "pve2c-0123456789"
    fake.data["/nodes/pve-1/report"] = fake.data["/nodes/pve-1/report"].replace(
        "# pveversion", f"# pvesubscription get\nkey: {key}\nstatus: active\n\n# pveversion")
    kept: dict = {}
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET, reports=kept,
                          report_max_age=3600) as session:
        session.site(browse=True)
    assert kept["pve-1"][1].startswith("# lvs")
    assert key not in kept["pve-1"][1] and "pveversion" not in kept["pve-1"][1]
    assert "vm-150-disk-0" in kept["pve-1"][1]


def test_the_storage_gap_does_not_price_a_listed_leftover_twice(fake):
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    found, site = verdict(fake, onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    without = _unaccounted_gib(site, tuning)
    with_rows = _unaccounted_gib(site, tuning, leftovers=found)
    # 20 (orphan 150) + 8 (stray of db-01) + 32 (web-01's copy on pve-2) + 3 (orphan 170)
    assert with_rows.listed == Decimal(63) == sum(row.size_gib for row in found.leftovers)
    assert with_rows.unexplained == without.unexplained - 63
    assert "orphan-volume / stray-volume" in with_rows.listed_credit


# --- clean-up cautions ---------------------------------------------------------------

SAN_WWID = "36001405aabbccdd0011"
SAN_URL = f"lvm://{SAN_WWID}/san"


def with_san(fake):
    """a thick lvm on an iscsi lun every node sees: vm-400 is no guest of this cluster,
    vm-191 nobody's"""
    for node in ("pve-1", "pve-2"):
        fake.data[f"/nodes/{node}/storage"].append(
            storage("san", "lvm", "images", 500, 40, shared=1)
        )
        for line in ("  vm-400-disk-0 san -wi-a----- 4.00g", "  vm-191-disk-0 san -wi------- 2.00g"):
            add_lv(fake, node, line)
    fake.data["/nodes/pve-1/storage/san/content"] = []
    fake.data["/storage"] += [
        {"storage": "san", "type": "lvm", "vgname": "san", "shared": 1,
         "base": f"san-lun:0.0.0.scsi-{SAN_WWID}"},
        {"storage": "san-lun", "type": "iscsi", "portal": "192.168.10.31",
         "target": "iqn.2026-12.lab:san"},
    ]


def peer(url=SAN_URL, vmids=(400,)):
    from clont.finops.onprem.gc import Peer
    from clont.providers.onprem.inventory import Datastore, SiteInventory, Vm

    ds = Datastore(uid="storage/san", name="san", capacity_gib=Decimal(500),
                   free_gib=Decimal(460), provisioned_gib=Decimal(40), kind="lvm", url=url)
    vms = tuple(
        Vm(uid=f"qemu/{v}", name=f"other-{v}", host="pve-4", powered_on=True, template=False,
           vcpu=1, ram_gib=Decimal(1), disk_gib=Decimal(4), committed_gib=Decimal(4))
        for v in vmids
    )
    return Peer("other", SiteInventory(pools=(), orphan_vms=vms, datastores=(ds,)))


def shared_verdict(fake, **kw):
    site = browse(fake)
    now = datetime.now(UTC)
    memory: dict = {}
    volumes.judge(site, FinOpsTuning(), now - timedelta(days=30), memory, **kw)
    return volumes.judge(site, FinOpsTuning(), now, memory, **kw), site


@pytest.mark.parametrize(("row", "url"), [
    ({"type": "nfs", "server": "NAS1.lab", "export": "/export/pve/"}, "nfs://nas1.lab/export/pve"),
    ({"type": "cifs", "server": "nas1", "share": "vms"}, "cifs://nas1/vms"),
    ({"type": "iscsi", "portal": "10.0.0.5", "target": "iqn.x:t"}, "iscsi://10.0.0.5/iqn.x:t"),
    ({"type": "rbd", "monhost": "10.0.0.3 10.0.0.1;10.0.0.2", "pool": "vms"},
     "rbd://10.0.0.1,10.0.0.2,10.0.0.3/vms"),
    ({"type": "rbd", "pool": "rbd"}, None),  # hyperconverged: no monitors in the config
    ({"type": "lvm", "vgname": "san", "base": f"san-lun:0.0.0.scsi-{SAN_WWID}"}, SAN_URL),
    ({"type": "lvm", "vgname": "vg0"}, "lvm:///vg0"),
    ({"type": "dir", "path": "/mnt/shared"}, None),
])
def test_a_shared_storage_is_known_by_where_it_lives(row, url):
    from clont.providers.onprem.proxmox import _storage_id

    assert _storage_id(row, {}) == url


def test_the_shared_lvm_is_read_off_the_report_and_named_by_its_lun(fake):
    with_san(fake)
    site = browse(fake)
    san = next(ds for ds in site.datastores if ds.name == "san")
    assert san.url == SAN_URL and san.uid in site.volumes.listed
    # local storages carry no identity, nobody else reaches them
    assert all(ds.url is None for ds in site.datastores if ds.name != "san")


def test_alone_a_peer_s_disk_on_shared_storage_reads_as_an_orphan_with_a_doubt(fake):
    with_san(fake)
    found, _ = shared_verdict(fake)
    rows = {r.volid: r for r in found.leftovers if r.datastore.name == "san"}
    assert set(rows) == {"san:vm-400-disk-0", "san:vm-191-disk-0"}
    assert all(volumes.SHARED_DOUBT in r.doubts for r in rows.values())


def test_a_peer_that_reaches_the_storage_keeps_its_guests_disks_live(fake):
    with_san(fake)
    found, _ = shared_verdict(fake, peers=[peer()])
    rows = {r.volid: r for r in found.leftovers if r.datastore.name == "san"}
    # 400 is the other cluster's guest, 191 is still nobody's
    assert set(rows) == {"san:vm-191-disk-0"}
    assert rows["san:vm-191-disk-0"].doubts == (volumes.SHARED_DOUBT,)


def test_a_peer_on_another_storage_changes_nothing(fake):
    with_san(fake)
    found, _ = shared_verdict(fake, peers=[peer(url="lvm://other-lun/san")])
    assert "san:vm-400-disk-0" in {r.volid for r in found.leftovers}


def test_a_peer_that_wasn_t_read_is_a_doubt_on_every_shared_verdict(fake):
    from clont.finops.onprem.gc import Peer

    with_san(fake)
    found, _ = shared_verdict(fake, peers=[Peer("dr-site", None)])
    row = next(r for r in found.leftovers if r.volid == "san:vm-191-disk-0")
    assert any("dr-site wasn't read" in d for d in row.doubts)
    # a local storage's verdict is untouched
    assert next(r for r in found.leftovers if r.volid == "local-lvm:vm-150-disk-0").doubts == ()


def test_a_declared_shared_storage_gets_no_verdict(fake):
    with_san(fake)
    found, _ = shared_verdict(fake, declared=["san"])
    assert "inventory.shared_storages" in found.skipped["san"]
    assert all(r.datastore.name != "san" for r in found.leftovers)
    # a local storage can't be declared away: nobody else reaches it
    found, _ = shared_verdict(fake, declared=["local-lvm"])
    assert "pve-1/local-lvm" not in found.skipped


def test_a_guest_made_after_its_volume_makes_the_stray_a_doubt(fake):
    # web-01 (100) was made yesterday, the copy of a 100 disk on pve-2 was seen a month ago
    made = int(NOW) - 86400
    fake.data["/nodes/pve-1/qemu/100/config"]["meta"] = f"creation-qemu=9.2.0,ctime={made}"
    found, site = verdict(fake)
    web = next(vm for vm in site.vms() if vm.name == "web-01")
    assert web.created == datetime.fromtimestamp(made, UTC)
    row = next(r for r in found.leftovers if r.volid == "local-lvm:vm-100-disk-0")
    assert volumes.REUSED_DOUBT.format(vmid="100") in row.doubts
    # db-01 keeps no meta: no doubt on its stray
    assert next(r for r in found.leftovers if r.volid == "local-lvm:vm-101-disk-2").doubts == ()


def test_a_guest_older_than_its_volume_is_no_doubt(fake):
    fake.data["/nodes/pve-1/qemu/100/config"]["meta"] = f"ctime={OLD - 86400}"
    found, _ = verdict(fake)
    assert next(r for r in found.leftovers if r.volid == "local-lvm:vm-100-disk-0").doubts == ()


def test_the_doubt_reaches_the_summary(provider, fake):
    fake.data["/nodes/pve-1/qemu/100/config"]["meta"] = f"ctime={int(NOW) - 86400}"
    row = next(r for r in aged_recs(provider)
               if r.resource.resource_id == "pve-2/local-lvm:vm-100-disk-0")
    assert "low confidence" in row.summary and "vmid was likely reused" in row.summary


def test_the_waste_pass_hands_its_peers_and_declared_storages_to_the_judge(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    with_san(fake)
    provider = OnPremProvider("lab", site_config(usage_window_days=0, shared_storages=["san"]))
    rows = aged_recs(provider)
    assert not [r for r in rows if r.resource.resource_id.startswith("san:")]


def test_no_proxmox_finding_says_delete(provider, fake):
    with_san(fake)
    fake.data["/nodes/pve-1/qemu/100/config"]["unused0"] = "local-lvm:vm-100-disk-1"
    rows = aged_recs(provider)
    assert len({r.kind for r in rows}) >= 4
    for r in rows:
        assert "delete" not in r.summary.lower(), r.summary


# --- a disk under another name or in another place -----------------------------------


def point(fake, path, **keys):
    """more keys in a guest's config, what is pending stays pending"""
    config = fake.data[f"{path}/config"]
    config |= keys
    rows = [r for r in fake.data[f"{path}/pending"] if "pending" in r]
    fake.data[f"{path}/pending"] = pending(config) + rows


def left(found):
    return {row.volid for row in found.leftovers}


def second_id(fake, sid="fast", on=("pve-1", "pve-2"), **extra):
    """another storage id on the thin pool `local-lvm` has"""
    fake.data["/storage"].append(
        {"storage": sid, "type": "lvmthin", "vgname": "pve", "thinpool": "data", **extra}
    )
    for node in on:
        fake.data[f"/nodes/{node}/storage"].append(storage(sid, "lvmthin", "images", 100, 4))
        fake.data[f"/nodes/{node}/storage/{sid}/content"] = []


@pytest.mark.parametrize(("kind", "name", "where"), [
    ("rbd", "vm-100-disk-7", {"pool": "data"}),
    ("nfs", "100/vm-100-disk-7.qcow2", {"server": "nas", "export": "/data"}),
])
def test_a_disk_two_ids_list_is_the_one_its_guest_runs_off(fake, kind, name, where):
    for sid in ("data_vm", "data_ct"):
        for node in ("pve-1", "pve-2"):
            fake.data[f"/nodes/{node}/storage"].append(
                storage(sid, kind, "images,rootdir", 1000, 100, shared=1)
            )
            fake.data[f"/nodes/{node}/storage/{sid}/content"] = [vol(f"{sid}:{name}", 100, 100)]
        fake.data["/access/permissions"][f"/storage/{sid}"] = {"Datastore.Allocate": 1}
        fake.data["/storage"].append({"storage": sid, "type": kind, "shared": 1, **where})
    point(fake, "/nodes/pve-1/qemu/100", scsi7=f"data_vm:{name},size=100G")
    found, _ = verdict(fake)
    assert not [volid for volid in left(found) if volid.startswith("data_")]
    assert "data_ct" in found.skipped["data_vm"] and "data_vm" in found.skipped["data_ct"]


def test_a_disabled_id_still_names_the_disks_of_its_guests(fake):
    # the pool got a new id, web-01's config has the old one
    second_id(fake, "vmdata")
    for node in ("pve-1", "pve-2"):
        for row in fake.data[f"/nodes/{node}/storage"]:
            if row["storage"] == "local-lvm":
                row.update(active=0, enabled=0)
    next(r for r in fake.data["/storage"] if r["storage"] == "local-lvm")["disable"] = 1
    found, _ = verdict(fake)
    assert not [volid for volid in left(found) if volid.startswith("vmdata:")]
    assert "local-lvm" in found.skipped["pve-1/vmdata"]


def test_a_second_id_on_other_nodes_only_changes_nothing_here(fake):
    second_id(fake, on=("pve-2",), nodes="pve-2")
    found, _ = verdict(fake)
    # a thin pool of that name on pve-2 is another pool
    assert "local-lvm:vm-150-disk-0" in left(found)
    assert "pve-1/local-lvm" not in found.skipped and "pve-2/local-lvm" in found.skipped


def test_the_only_copy_of_a_disk_a_guest_names_is_no_stray(fake):
    # pve-2 died, 100.conf was moved to pve-1 by hand, pve-2 is back with the disk on it
    drop_lv(fake, "pve-1", "vm-100-disk-0")
    found, _ = verdict(fake)
    assert "local-lvm:vm-100-disk-0" not in left(found)
    # the one no config names is still said
    assert "local-lvm:vm-101-disk-2" in left(found)


def test_a_group_every_node_sees_and_nobody_ticked_shared_is_not_judged(fake):
    for node in ("pve-1", "pve-2"):
        fake.data[f"/nodes/{node}/storage"].append(storage("san", "lvm", "images", 1000, 150))
        fake.data[f"/nodes/{node}/storage/san/content"] = []
        add_lv(fake, node, lv("vm-100-disk-5", 100, vg="san", attr="-wi-ao----", pool=""))
    fake.data["/storage"].append({"storage": "san", "type": "lvm", "vgname": "san"})
    point(fake, "/nodes/pve-1/qemu/100", scsi9="san:vm-100-disk-5,size=100G")
    found, _ = verdict(fake)
    assert "san:vm-100-disk-5" not in left(found)
    assert "pve-1/san" in found.skipped["pve-2/san"]


def test_one_san_group_with_an_id_per_node_has_no_strays(fake):
    # each node lists the whole group, half of it is named under the other id
    lines = [lv(f"vm-{v}-disk-5", 50, vg="san", attr="-wi-ao----", pool="") for v in (100, 101)]
    for sid, node, path in (("san-a", "pve-1", "/nodes/pve-1/qemu/100"),
                            ("san-b", "pve-2", "/nodes/pve-2/qemu/101")):
        fake.data[f"/nodes/{node}/storage"].append(
            storage(sid, "lvm", "images", 1000, 150, shared=1)
        )
        fake.data[f"/nodes/{node}/storage/{sid}/content"] = []
        fake.data["/storage"].append({"storage": sid, "type": "lvm", "vgname": "san",
                                      "shared": 1, "nodes": node})
        for line in lines:
            add_lv(fake, node, line)
        point(fake, path, scsi9=f"{sid}:vm-{path[-3:]}-disk-5,size=50G")
    assert not [v for v in left(verdict(fake)[0]) if v.startswith("san-")]


def unticked(fake, ids, kind="lvm", **where):
    """a group both nodes see, a local storage to pve. each guest's disk is on it, and
    `ids` says under which id each node has it"""
    for node, sid in zip(("pve-1", "pve-2"), ids, strict=True):
        row = {"storage": sid, "type": kind, **where}
        if ids[0] != ids[1]:
            row["nodes"] = node
        if row not in fake.data["/storage"]:
            fake.data["/storage"].append(row)
        fake.data["/access/permissions"][f"/storage/{sid}"] = {"Datastore.Allocate": 1}
        fake.data[f"/nodes/{node}/storage"].append(storage(sid, kind, "images", 1000, 150))
        fake.data[f"/nodes/{node}/storage/{sid}/content"] = [
            vol(f"{sid}:{v}/vm-{v}-disk-5.raw", v, 50) for v in (100, 101)
        ] if kind == "dir" else []
        for v in (100, 101):
            if kind == "lvm":
                add_lv(fake, node, lv(f"vm-{v}-disk-5", 50, vg="san", attr="-wi-ao----", pool=""))
    for path, sid in zip(("/nodes/pve-1/qemu/100", "/nodes/pve-2/qemu/101"), ids, strict=True):
        name = f"{path[-3:]}/vm-{path[-3:]}-disk-5.raw" if kind == "dir" else f"vm-{path[-3:]}-disk-5"
        point(fake, path, scsi9=f"{sid}:{name},size=50G")


@pytest.mark.parametrize(("ids", "kind", "where"), [
    (("san-1", "san-2"), "lvm", {"vgname": "san"}),
    (("san", "san"), "lvm", {"vgname": "san"}),
    # an nfs export mounted by hand, read by a token that sees the volumes in it
    (("nas", "nas"), "dir", {"path": "/mnt/nas"}),
])
def test_a_storage_nobody_ticked_shared_has_no_strays(fake, ids, kind, where):
    unticked(fake, ids, kind, **where)
    found, _ = verdict(fake)
    assert not [v for v in left(found) if v.partition(":")[0] in ids]
    assert f"pve-1/{ids[0]}" in found.skipped[f"pve-2/{ids[1]}"]


def test_a_disk_made_between_two_node_reports_makes_no_strays(fake):
    unticked(fake, ("san", "san"), vgname="san")
    add_lv(fake, "pve-2", lv("vm-100-fleece-0", 32, vg="san", attr="-wi-ao----", pool=""))
    found, _ = verdict(fake)
    assert not [v for v in left(found) if v.startswith("san:")]


def test_two_thin_pools_of_one_size_with_a_failed_moves_copy_are_two(fake):
    # the copy is half of what pve-2 has, and it still is one
    for node, names in (("pve-1", ("vm-100-disk-5", "vm-102-disk-5")), ("pve-2", ("vm-100-disk-5",))):
        fake.data[f"/nodes/{node}/storage"].append(storage("fast", "lvmthin", "images", 1000, 150))
        fake.data[f"/nodes/{node}/storage/fast/content"] = []
        for name in names:
            add_lv(fake, node, lv(name, 50, vg="fast"))
    fake.data["/storage"].append(
        {"storage": "fast", "type": "lvmthin", "vgname": "fast", "thinpool": "data"}
    )
    point(fake, "/nodes/pve-1/qemu/100", scsi9="fast:vm-100-disk-5,size=50G")
    assert "fast:vm-100-disk-5" in left(verdict(fake)[0])


def test_a_zvol_handed_out_over_iscsi_is_its_guests(fake):
    # pve-2 serves its own pool, where the same volume is listed under the pool's own id
    fake.data["/storage"].append(
        {"storage": "zi", "type": "zfs", "pool": "tank", "portal": "pve-2", "shared": 1}
    )
    add_zfs(fake, "tank/vm-100-disk-9  100G  700G  100G  -")
    assert "tank:vm-100-disk-9" in left(verdict(fake)[0])
    point(fake, "/nodes/pve-1/qemu/100", scsi9="zi:vm-100-disk-9,size=100G")
    assert "tank:vm-100-disk-9" not in left(verdict(fake)[0])


@pytest.mark.parametrize("value", ["volume=tank:subvol-200-disk-8,mp=/srv,size=100G",
                                   "mp=/srv,volume=tank:subvol-200-disk-8,size=100G",
                                   "volume=/tank/subvol-200-disk-8,mp=/srv"])
def test_a_mount_written_by_hand_names_its_volume(fake, value):
    add_zfs(fake, "tank/subvol-200-disk-8  90G  700G  90G  /tank/subvol-200-disk-8")
    assert "tank:subvol-200-disk-8" in left(verdict(fake)[0])
    point(fake, "/nodes/pve-2/lxc/200", mp5=value)
    assert "tank:subvol-200-disk-8" not in left(verdict(fake)[0])


@pytest.mark.parametrize("line", ["tank/vm-100-disk-9  100G  700G  40G  -",
                                  "tank/vm-100-state-old  32G  700G  32G  -"])
def test_a_leftovers_own_snapshots_come_off_the_gap_once(fake, line):
    tuning = {"onprem_unaccounted_min_gib": 0, "onprem_unaccounted_min_pct": 0}

    def gap():
        found, site = verdict(fake, **tuning)
        return _unaccounted_gib(site, FinOpsTuning(**tuning), leftovers=found).unexplained

    before = gap()
    size = int(line.split()[1][:-1]) * GIB
    add_zfs(fake, line)
    row = next(r for r in fake.data["/nodes/pve-2/storage"] if r["storage"] == "tank")
    row.update(total=row["total"] + size, used=row["used"] + size)
    assert gap() == before


def test_a_volume_a_guest_uses_by_its_path_is_live(fake):
    # a bind mount, two block devices, one in the qemu arguments
    for vmid in (160, 191):
        add_lv(fake, "pve-2", lv(f"vm-{vmid}-disk-0", 30, attr="Vwi-aotz--", data="50.00"))
    fake.data["/nodes/pve-2/report"] = fake.data["/nodes/pve-2/report"].replace(
        PVE_2_ZFS[1], f"{PVE_2_ZFS[1]}\ntank/vm-400-disk-0  30G  60G  30G  -"
    )
    names = {"local-lvm:vm-160-disk-0", "local-lvm:vm-191-disk-0", "tank:vm-400-disk-0",
             "tank:subvol-170-disk-0"}
    assert names <= left(verdict(fake)[0])
    point(fake, "/nodes/pve-2/lxc/200", mp0="/tank/subvol-170-disk-0,mp=/srv/data")
    point(fake, "/nodes/pve-2/qemu/101", scsi7="/dev/zvol/tank/vm-400-disk-0,size=30G",
          scsi8="/dev/pve/vm-160-disk-0,size=30G",
          args="-drive file=/dev/pve/vm-191-disk-0,if=virtio")
    assert not names & left(verdict(fake)[0])


def test_an_unused_slot_another_guest_runs_off_is_in_use(fake):
    point(fake, "/nodes/pve-2/qemu/101", scsi7="local-lvm:vm-200-disk-1,size=5G")
    found, _ = verdict(fake)
    assert found.unused == ()


def test_an_unused_slot_that_is_the_guests_own_disk_is_in_use(fake):
    # `qm disk rescan` adds a volume once more under every id its storage has
    second_id(fake)
    point(fake, "/nodes/pve-1/qemu/100", unused0="fast:vm-100-disk-0")
    found, _ = verdict(fake)
    assert "fast:vm-100-disk-0" not in {row.volid for row in found.unused}
    assert "local-lvm:vm-200-disk-1" in {row.volid for row in found.unused}


@pytest.mark.parametrize("answer", ["", "x", 5, True, [None], [[]]])
def test_an_odd_permissions_answer_judges_nothing_and_is_no_crash(fake, answer):
    fake.data["/access/permissions"] = answer
    found, _ = verdict(fake)
    assert found.leftovers == ()
    assert set(found.skipped.values()) == {"the token may not see every guest"}


def test_a_snapshot_with_an_absurd_time_is_no_crash(fake):
    fake.data["/nodes/pve-1/qemu/100/snapshot"][0]["snaptime"] = 1e30
    web = next(vm for vm in browse(fake).vms() if vm.name == "web-01")
    assert next(s for s in web.snapshots if s.name == "base").created is None
