"""proxmox snapshots: age, count, ram state, and a price only where the storage says.

the fake token is PVEAuditor. a ram state is a volume of its own, sized off the node
report when its storage is lvm or zfs. a disk's snapshots are sized only on a sparse zfs
zvol or a subvol, where used minus refer is what they hold. lvm-thin, rbd and qcow2 don't
say, and the finding names them instead of guessing
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from clont.finops.base import FinOpsTuning
from clont.finops.onprem.waste import (
    OnPremWasteCollector,
    _count_once,
    _unaccounted_gib,
    snapshot_findings,
)
from clont.providers.onprem.inventory import Snapshot, Vm
from clont.providers.onprem.provider import OnPremProvider
from clont.providers.onprem.proxmox import _report_snapshot_bytes
from tests.test_proxmox_inventory import (
    GIB,
    NOW,
    PERIOD,
    SECRET,
    FakeApi,
    ProxmoxInventory,
    site_config,
)
from tests.test_proxmox_volumes import PVE_2_LVS as _PVE_2_LVS
from tests.test_proxmox_volumes import (
    PVE_2_ZFS,
    ZFS_HEAD,
    leftover_api,
    lv,
    pending,
    report,
)

OLD = int(NOW) - 40 * 86400
NEW = int(NOW) - 86400
TANK = {"type": "zfspool", "pool": "tank", "sparse": 1}

# a guest on zfs: 8g promised, 2g written, 1g its snapshots keep, a 1.5g ram state
ZFS_APP = [
    "tank/vm-300-disk-0       3.00G  96.4G  2.00G  -",
    "tank/vm-300-state-nightly 1.50G 96.4G  1.50G  -",
]


def zfs_app(data, *, snaps=(("nightly", OLD, 1),), node="pve-2"):
    """guest 300 on tank, snapshots (name, snaptime, vmstate) oldest first"""
    config = {"name": "zfs-app", "cores": 2, "memory": "2048",
              "scsi0": "tank:vm-300-disk-0,size=8G", "parent": snaps[-1][0], "digest": "z"}
    data["/cluster/resources"].append(
        {"id": "qemu/300", "type": "qemu", "vmid": 300, "name": "zfs-app", "node": node,
         "status": "running", "maxcpu": 2, "maxmem": 2 * GIB, "maxdisk": 8 * GIB,
         "template": 0}
    )
    base = f"/nodes/{node}/qemu/300"
    data[f"{base}/config"] = config
    data[f"{base}/pending"] = pending(config)
    rows, parent = [], None
    for name, when, state in snaps:
        row = {"name": name, "snaptime": when, "description": "", "vmstate": state}
        if parent:
            row["parent"] = parent
        rows.append(row)
        taken = {k: v for k, v in config.items() if k not in ("parent", "digest")}
        taken["snaptime"] = when
        if state:
            taken["vmstate"] = f"tank:vm-300-state-{name}"
        data[f"{base}/snapshot/{name}/config"] = taken
        parent = name
    rows.append({"name": "current", "parent": parent, "running": 1, "digest": "z"})
    data[f"{base}/snapshot"] = rows
    data["/access/permissions"]["/vms/300"] = {"VM.Audit": 1}
    return data


def snap_api(*, zfs=ZFS_APP, **kwargs):
    data = zfs_app(leftover_api(), **kwargs)
    data["/nodes/pve-2/report"] = report(_PVE_2_LVS, [*PVE_2_ZFS, *zfs])
    return data


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi(snap_api())
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    return found


def browse(fake):
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        return session.site(browse=True), session


def guest(site, uid):
    return next(vm for vm in site.vms() if vm.uid == uid)


@pytest.fixture
def provider(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    return OnPremProvider("lab", site_config(usage_window_days=0))


def recs(provider, **tuning):
    return OnPremWasteCollector(provider, FinOpsTuning(**tuning)).recommendations(PERIOD)


def snapshot_rec(provider, name, **tuning):
    rows = [r for r in recs(provider, **tuning) if r.kind == "old-vm-snapshot"]
    return next(r for r in rows if r.resource.resource_id == name)


# --- the node report -----------------------------------------------------------------


def test_used_minus_refer_is_a_sparse_zvols_snapshots():
    text = report([], ZFS_APP)
    assert _report_snapshot_bytes(text, TANK) == {
        "vm-300-disk-0": GIB, "vm-300-state-nightly": 0,
    }


def test_a_zvol_with_a_reservation_is_not_sized():
    # without sparse, used counts the refreservation too: it can't be told apart
    text = report([], ZFS_APP)
    assert _report_snapshot_bytes(text, {"type": "zfspool", "pool": "tank"}) == {}


def test_a_subvol_has_no_reservation_and_is_sized():
    text = report([], ["tank/subvol-210-disk-0   3.5G  4.50G   3.0G  /tank/subvol-210-disk-0"])
    assert _report_snapshot_bytes(text, {"type": "zfspool", "pool": "tank"}) == {
        "subvol-210-disk-0": GIB // 2,
    }


def test_rounding_never_reads_as_negative():
    text = report([], ["tank/vm-301-disk-0  1.01G  96.4G  1.02G  -"])
    assert _report_snapshot_bytes(text, TANK) == {"vm-301-disk-0": 0}


def test_only_zfs_children_of_the_pool_and_never_lvm():
    text = report([], [*PVE_2_ZFS, "other/vm-302-disk-0  2G 9G 1G -"])
    # the pool itself and another pool's volume are no guest volume of tank
    assert _report_snapshot_bytes(text, TANK) == {"subvol-170-disk-0": 0}
    assert _report_snapshot_bytes(text, {"type": "lvmthin", "vgname": "pve"}) == {}
    assert _report_snapshot_bytes("# lvs\n", TANK) == {}


# --- what the pass reads -------------------------------------------------------------


def test_ram_state_comes_off_the_snapshot_list_without_browsing(fake):
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        site = session.site()
    web = guest(site, "qemu/100")
    assert [(s.name, s.ram_state) for s in web.snapshots] == [
        ("base", False), ("before-upgrade", True),
    ]
    # sizes need the browse pass
    assert all(s.state_gib is None for s in web.snapshots)
    assert web.snapshot_disk_gib is None


def test_a_zfs_guest_gets_its_ram_state_and_disk_snapshots_sized(fake):
    site, session = browse(fake)
    app = guest(site, "qemu/300")
    [nightly] = app.snapshots
    assert nightly.ram_state and nightly.state_storage == "tank"
    assert nightly.state_gib == Decimal("1.5")
    assert app.snapshot_disk_gib == 1
    assert app.snapshot_unsized == ()
    assert app.snapshot_gib == Decimal("2.5")
    assert {m for m, _ in session.calls} == {"GET"}


def test_an_inactive_thin_ram_state_has_no_size(fake):
    site, _ = browse(fake)
    web = guest(site, "qemu/100")
    state = next(s for s in web.snapshots if s.name == "before-upgrade")
    # the lv prints no data% while inactive: 4g is what it may hold, not what it does
    assert state.ram_state and state.state_storage == "local-lvm"
    assert state.state_gib is None
    assert web.snapshot_disk_gib is None
    assert web.snapshot_unsized == ("local-lvm",)


def test_an_active_thin_ram_state_is_sized_off_its_data(fake):
    path = "/nodes/pve-1/report"
    fake.data[path] = fake.data[path].replace(
        lv("vm-100-state-before-upgrade", 4),
        lv("vm-100-state-before-upgrade", 4, attr="Vwi-a-tz--", data="25.00"),
    )
    site, _ = browse(fake)
    state = next(s for s in guest(site, "qemu/100").snapshots if s.name == "before-upgrade")
    assert state.state_gib == 1


def test_a_non_sparse_zvol_is_named_not_sized(fake):
    tank = next(r for r in fake.data["/storage"] if r["storage"] == "tank")
    tank.pop("sparse")
    site, _ = browse(fake)
    app = guest(site, "qemu/300")
    assert app.snapshot_disk_gib is None
    assert app.snapshot_unsized == ("tank",)
    # a state zvol's used is what it holds, reservation and all: that is still its space
    assert app.snapshots[0].state_gib == Decimal("1.5")


def test_a_linked_clone_on_zfs_is_not_sized(fake):
    for path in ("/nodes/pve-2/qemu/300/config", "/nodes/pve-2/qemu/300/snapshot/nightly/config"):
        fake.data[path]["scsi0"] = "tank:base-299-disk-0/vm-300-disk-0,size=8G"
    site, _ = browse(fake)
    app = guest(site, "qemu/300")
    # refer counts the base's blocks, so used minus refer means nothing there
    assert app.snapshot_disk_gib is None
    assert app.snapshot_unsized == ("tank",)


def test_a_replicated_guest_keeps_zfs_snapshots_of_its_own(fake):
    fake.data["/cluster/replication"] = [{"id": "300-0", "guest": "300", "target": "pve-1"}]
    site, _ = browse(fake)
    app = guest(site, "qemu/300")
    assert app.snapshot_disk_gib is None
    assert app.snapshot_unsized == ("tank",)


def test_a_snapshot_config_not_read_leaves_the_guest_unsized(fake):
    del fake.data["/nodes/pve-2/qemu/300/snapshot/nightly/config"]
    site, _ = browse(fake)
    app = guest(site, "qemu/300")
    assert app.snapshot_disk_gib is None and app.snapshot_unsized == ()
    assert app.snapshots[0].ram_state and app.snapshots[0].state_gib is None


def test_ceph_disks_are_named_not_sized(fake):
    data = fake.data
    data["/nodes/pve-2/qemu/300/config"]["scsi1"] = "ceph:vm-300-disk-1,size=16G"
    data["/nodes/pve-2/qemu/300/snapshot/nightly/config"]["scsi1"] = "ceph:vm-300-disk-1,size=16G"
    site, _ = browse(fake)
    app = guest(site, "qemu/300")
    assert app.snapshot_disk_gib == 1
    assert app.snapshot_unsized == ("ceph",)


# --- the finding ---------------------------------------------------------------------


def pve_vm(*snaps, disk=None, unsized=(), uid="qemu/300", on=True):
    return Vm(
        uid=uid, name="zfs-app", host="pve-2", powered_on=on, template=False, vcpu=2,
        ram_gib=Decimal(2), disk_gib=Decimal(8), committed_gib=Decimal(8),
        snapshots=tuple(snaps), snapshot_disk_gib=disk, snapshot_unsized=unsized,
    )


def snap(name, days, *, state=None, storage="tank", ram=None):
    now = datetime.now(UTC)
    return Snapshot(
        uid=f"qemu/300@{name}", name=name, path=name, created=now - timedelta(days=days),
        ram_state=state is not None if ram is None else ram,
        state_gib=state, state_storage=storage if (state is not None or ram) else None,
    )


def findings(vm, days=7):
    return snapshot_findings([vm], "lab-pve", Decimal(1), FinOpsTuning(
        onprem_snapshot_max_days=days), datetime.now(UTC), hypervisor="proxmox")


def test_every_snapshot_old_prices_the_ram_states_and_the_disks():
    vm = pve_vm(snap("weekly", 40, state=Decimal("1.5")), snap("nightly", 20), disk=Decimal(1))
    [f] = findings(vm)
    assert f.monthly == Decimal("2.5")
    assert f.approximate and f.uncommitted
    assert "2 of 2 snapshot(s) older than 7 days" in f.summary
    assert "'weekly' 40 days (ram state ~1.5 GiB)" in f.summary
    assert "holding ~2.5 GiB" in f.summary
    assert "delsnapshot" not in f.summary and "snapshots tab" in f.summary
    assert "vsphere" not in f.summary and "delta" not in f.summary


def test_a_newer_snapshot_keeps_the_disk_blocks_out_of_the_price():
    vm = pve_vm(snap("weekly", 40, state=Decimal("1.5")), snap("nightly", 1), disk=Decimal(1))
    [f] = findings(vm)
    # zfs says what all of them hold together, deleting the old one frees an unknown part
    assert f.monthly == Decimal("1.5")
    assert "1 of 2 snapshot(s)" in f.summary
    assert "~1.0 GiB on zfs, are shared with 1 newer snapshot(s)" in f.summary
    assert "delsnapshot" not in f.summary and "snapshots tab" in f.summary


def test_an_unsized_storage_is_named_and_priced_at_nothing():
    vm = pve_vm(snap("pre", 30, ram=True, storage="ceph"), unsized=("ceph", "local-lvm"))
    [f] = findings(vm)
    assert f.monthly == 0
    assert "'pre' 30 days (ram state on ceph, size not reported)" in f.summary
    assert "of unknown size" in f.summary
    assert "what they hold on ceph, local-lvm isn't priced" in f.summary


def test_a_container_is_pointed_at_pct():
    vm = pve_vm(snap("pre", 30), uid="lxc/210", unsized=("local-lvm",))
    [f] = findings(vm)
    assert "delsnapshot" not in f.summary and "snapshots tab" in f.summary
    assert "ram state" not in f.summary


def test_a_young_snapshot_is_no_finding():
    assert findings(pve_vm(snap("nightly", 1, state=Decimal(2)), disk=Decimal(1))) == []


def test_a_backup_tools_leftover_is_named():
    [f] = findings(pve_vm(snap("vzdump-veeam backup temporary snapshot", 9)))
    assert "left behind by veeam" in f.summary


def test_a_stopped_guest_keeps_its_snapshot_price():
    # a stopped-vm line prices the disks, a pve snapshot's space is not in them
    vm = pve_vm(snap("weekly", 40, state=Decimal(2)), disk=Decimal(1), on=False)
    [f] = findings(vm)
    stopped = type(f)(kind="stopped-vm", resource_id="zfs-app", region="lab-pve",
                      summary="powered off", monthly=Decimal(8), uid=vm.uid)
    out = _count_once([stopped, f])
    assert out[1].monthly == 3 and "already priced" not in out[1].summary


def test_vsphere_wording_is_unchanged():
    vm = replace(pve_vm(uid="vm-42"), snapshots=(
        Snapshot(uid="snapshot-1", name="weekly", path="weekly",
                 created=datetime.now(UTC) - timedelta(days=40), size_gib=Decimal(3)),
    ))
    [f] = snapshot_findings([vm], "c", Decimal(1), FinOpsTuning(onprem_snapshot_max_days=7),
                            datetime.now(UTC))
    assert f.monthly == 3 and not f.uncommitted
    assert "vsphere consolidates the chain" in f.summary


# --- through the collector -----------------------------------------------------------


def test_the_collector_speaks_proxmox_and_prices_on_the_pool_rate(provider):
    rows = recs(provider, onprem_snapshot_max_days=7)
    app = next(r for r in rows if r.kind == "old-vm-snapshot"
               and r.resource.resource_id == "zfs-app")
    web = next(r for r in rows if r.kind == "old-vm-snapshot"
               and r.resource.resource_id == "web-01")
    assert app.estimated_savings.amount > 0 and app.approximate
    assert "(ram state ~1.5 GiB)" in app.summary and "holding ~2.5 GiB" in app.summary
    assert "delsnapshot" not in app.summary and "snapshots tab" in app.summary
    # web-01's both snapshots sit on thin lvm: named, no money
    assert web.estimated_savings.amount == 0
    assert "on local-lvm isn't priced" in web.summary
    assert "ram state on local-lvm, size not reported" in web.summary
    for r in rows:
        assert "vsphere" not in r.summary, r.summary


def test_the_snapshot_space_comes_off_the_storage_gap(fake):
    site, _ = browse(fake)
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    gap = _unaccounted_gib(site, tuning)
    dead = {ds.uid for ds in site.unmounted_datastores}
    used = sum(
        (ds.capacity_gib - ds.free_gib for ds in site.datastores if ds.uid not in dead),
        Decimal(0),
    )
    committed = sum((vm.committed_gib for vm in site.vms()), Decimal(0))
    assert gap is not None
    assert gap.raw == used - committed - Decimal("2.5")


def test_the_header_and_an_empty_section_are_no_volume():
    assert _report_snapshot_bytes(f"# zfs list\n{ZFS_HEAD}\n", TANK) == {}


def test_a_small_ram_state_reads_in_mib():
    vm = pve_vm(snap("s1", 9), snap("s2", 8, state=Decimal("0.0014")), disk=Decimal("0.25"))
    [f] = findings(vm)
    assert "(ram state ~1 MiB)" in f.summary
    assert "holding ~257 MiB" in f.summary
