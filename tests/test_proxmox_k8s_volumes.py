"""kubernetes volumes on proxmox: a disk a csi driver made is never called a leftover.

the driver (`csi.proxmox.sinextra.dev`) cuts a pv as `vm-9999-pvc-<uuid>` on a pve storage
and points a node vm at it only while a pod runs there. detached, no guest names it, and
vmid 9999 is no guest. names, handles and the replication helper are off the driver's
source, v0.23.0
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from clont.finops.base import FinOpsTuning
from clont.finops.k8s.datastores import place
from clont.finops.onprem import volumes
from clont.finops.onprem.waste import _unaccounted_gib
from clont.providers.k8s.pvs import build_volumes
from clont.providers.onprem.inventory import SiteInventory
from clont.providers.onprem.provider import OnPremProvider
from tests.test_proxmox_inventory import (
    GIB,
    SECRET,
    FakeApi,
    ProxmoxInventory,
    site_config,
)
from tests.test_proxmox_volumes import (
    add_lv,
    aged_recs,
    browse,
    leftover_api,
    lv,
    pending,
    point,
    recs,
    shared_verdict,
    verdict,
)

CSI = "csi.proxmox.sinextra.dev"
PVC = "pvc-0b9a4f3e-7c0b-4d0e-9d7a-5a1f0c2e8b11"
DISK = f"vm-9999-{PVC}"
OTHER = "vm-9999-pvc-77d2c1aa-1111-4222-8333-94b0a6f1d3c5"


def pv(handle, name=PVC, driver=CSI, phase="Bound"):
    return {
        "metadata": {"name": name},
        "spec": {"capacity": {"storage": "10Gi"}, "claimRef": {"namespace": "db", "name": "data"},
                 "csi": {"driver": driver, "volumeHandle": handle}},
        "status": {"phase": phase},
    }


def storage_of(*pvs):
    """what a cluster clont reads says it holds, off its pv list"""
    site = SiteInventory(pools=())
    return place("lab", [], build_volumes(pvs), [], site, pvs_read=True).storage


@pytest.fixture
def fake(monkeypatch):
    data = leftover_api()
    data["/access/permissions"]["/vms/9999"] = {"VM.Audit": 1, "Datastore.Audit": 1}
    found = FakeApi(data)
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    # detached on a thin pool, half full
    add_lv(found, "pve-1", lv(DISK, 10, attr="Vwi-a-tz--", data="50.00"))
    return found


@pytest.fixture
def provider(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    return OnPremProvider("lab", site_config(usage_window_days=0))


def flagged(found):
    return {(row.volid, row.datastore.name) for row in found.leftovers}


# --- the name ------------------------------------------------------------------------


def test_a_detached_csi_volume_is_no_leftover(fake):
    found, _ = verdict(fake)
    assert (f"local-lvm:{DISK}", "pve-1/local-lvm") not in flagged(found)
    # what pve names itself is still judged next to it
    assert ("local-lvm:vm-150-disk-0", "pve-1/local-lvm") in flagged(found)
    assert [v.volid for v in found.kept] == [f"local-lvm:{DISK}"]


def test_the_waste_pass_names_no_csi_volume_a_leftover(provider):
    for rec in aged_recs(provider):
        assert "pvc-" not in rec.resource.resource_id, rec
        if rec.kind in (volumes.ORPHAN_VOLUME, volumes.STRAY_VOLUME):
            assert "pvc-" not in rec.summary, rec


def test_another_controller_vmid_is_no_leftover_either(fake):
    # `controllerVmID` is the operator's pick, a guest's own id even
    add_lv(fake, "pve-1", lv(f"vm-150-{PVC}", 10))
    add_lv(fake, "pve-1", lv(f"vm-100-{PVC}", 10))
    found, _ = verdict(fake)
    assert not {volid for volid, _ in flagged(found) if "pvc-" in volid}


@pytest.mark.parametrize(("name", "ours"), [
    ("vm-150-disk-0", True),
    ("vm-150-disk-12.qcow2", True),
    ("base-150-disk-0", True),
    ("vm-150-cloudinit", True),
    ("vm-150-state-before", True),
    ("vm-150-fleece-0", True),
    # a copy somebody renamed is still pve's disk
    ("vm-150-disk-0-old", True),
    ("vm-150-data", False),
    ("vm-9999-mydb", False),
    (f"vm-9999-{PVC}.raw", False),
])
def test_only_a_name_pve_gives_is_judged(fake, name, ours):
    # not the active orphan 150 the fixture has: another storage, one volume on it
    fake.data["/nodes/pve-2/report"] = fake.data["/nodes/pve-2/report"].replace(
        "tank/subvol-170-disk-0   3.0G  5.00G   3.0G  /tank/subvol-170-disk-0",
        f"tank/{name}   3.0G  5.00G   3.0G  -",
    )
    found, _ = verdict(fake)
    assert ((f"tank:{name}", "pve-2/tank") in flagged(found)) is ours


def test_an_attached_csi_volume_is_its_node_vm_s_disk(fake):
    config = fake.data["/nodes/pve-1/qemu/100/config"]
    config["scsi3"] = f"local-lvm:{DISK},backup=0,iothread=1,size=10G"
    fake.data["/nodes/pve-1/qemu/100/pending"] = pending(config)
    found, site = verdict(fake)
    assert found.kept == ()
    web = next(vm for vm in site.vms() if vm.name == "web-01")
    # 40% of 32 and 50% of 10
    assert web.committed_gib == pytest.approx(Decimal("17.8"), abs=Decimal("0.01"))


def test_the_log_says_what_was_left_alone(fake, caplog):
    with caplog.at_level(logging.INFO):
        verdict(fake)
    assert f"local-lvm:{DISK}" in caplog.text and "not judged" in caplog.text


# --- the pvs of a cluster clont reads --------------------------------------------------


@pytest.mark.parametrize(("handle", "named"), [
    (f"lab/pve-1/local-lvm/{DISK}", f"local-lvm:{DISK}"),
    # shared or replicated: no zone
    (f"lab//ceph/{DISK}", f"ceph:{DISK}"),
    # a file storage keeps a folder per vmid
    (f"lab//nfs/9999/{DISK}.raw", f"nfs:{DISK}.raw"),
    ("lab/pve-1/local-lvm/vm-150-disk-0", "local-lvm:vm-150-disk-0"),
])
def test_a_pv_names_its_pve_volume(handle, named):
    assert storage_of(pv(handle)).pve_volumes == {named}


def test_other_drivers_and_odd_handles_name_none():
    assert storage_of(
        pv("lab/pve-1/local-lvm/vm-1-disk-0", driver="csi.vsphere.vmware.com"),
        pv("not-a-handle"),
    ).pve_volumes == frozenset()


def test_a_static_pv_keeps_a_disk_pve_named(fake):
    claimed = storage_of(pv("lab/pve-1/local-lvm/vm-150-disk-0", name="mydb")).pve_volumes
    before, _ = shared_verdict(fake)
    assert ("local-lvm:vm-150-disk-0", "pve-1/local-lvm") in flagged(before)
    after, _ = shared_verdict(fake, claimed=claimed)
    assert ("local-lvm:vm-150-disk-0", "pve-1/local-lvm") not in flagged(after)
    assert "local-lvm:vm-150-disk-0" in {v.volid for v in after.kept}


def test_an_unused_slot_a_pv_claims_is_in_use(fake):
    claimed = storage_of(pv("lab/pve-2/local-lvm/vm-200-disk-1", name="mydb")).pve_volumes
    found, _ = shared_verdict(fake, claimed=claimed)
    assert found.unused == ()


def test_the_waste_pass_asks_the_clusters_what_they_claim(provider):
    provider.attach_guest(
        "lab", lambda: storage_of(pv("lab/pve-1/local-lvm/vm-150-disk-0", name="mydb"))
    )
    ids = {r.resource.resource_id for r in aged_recs(provider)}
    assert "pve-1/local-lvm:vm-150-disk-0" not in ids
    assert "pve-2/tank:subvol-170-disk-0" in ids


# --- the replication helper --------------------------------------------------------------


def with_helper(fake, name=PVC, disk=None):
    """`replicate: "true"`: a vm named for the pv, never started, only there to own the
    disk pve's own replication copies"""
    disk = disk or f"vm-10000-{name}"
    fake.data["/cluster/resources"].append(
        {"id": "qemu/10000", "type": "qemu", "vmid": 10000, "name": name, "node": "pve-2",
         "status": "stopped", "maxcpu": 1, "maxmem": GIB // 2, "maxdisk": 5 * GIB,
         "template": 0},
    )
    config = {"name": name, "cores": 1, "memory": "512", "boot": "order=scsi0",
              "scsi0": f"tank:{disk},backup=1,replicate=1,size=5G"}
    fake.data["/nodes/pve-2/qemu/10000/config"] = config
    fake.data["/nodes/pve-2/qemu/10000/pending"] = pending(config)
    fake.data["/nodes/pve-2/report"] = fake.data["/nodes/pve-2/report"].replace(
        "# zfs list\n", f"# zfs list\ntank/{disk}  4.0G  9G  4.0G  -\n"
    ).replace("NAME                     USED  AVAIL  REFER  MOUNTPOINT\n", "")


def test_a_replicated_volume_s_helper_vm_is_not_waste(provider, fake):
    with_helper(fake)
    rows = aged_recs(provider, onprem_min_savings_usd=0)
    assert not [r for r in rows if PVC in r.resource.resource_id]
    # a guest somebody stopped is still said
    assert "db-01" in {r.resource.resource_id for r in rows if r.kind == "stopped-vm"}


def test_a_helper_with_a_disk_of_its_own_is_a_stopped_guest(provider, fake):
    with_helper(fake)
    point(fake, "/nodes/pve-2/qemu/10000", scsi1="local-lvm:vm-10000-disk-1,size=5G")
    rows = aged_recs(provider, onprem_min_savings_usd=0)
    assert PVC in {r.resource.resource_id for r in rows if r.kind == "stopped-vm"}


def test_a_stopped_guest_with_a_disk_pve_named_is_still_said(provider, fake):
    with_helper(fake, name="disk-0")
    rows = aged_recs(provider, onprem_min_savings_usd=0)
    assert "disk-0" in {r.resource.resource_id for r in rows if r.kind == "stopped-vm"}


# --- the storage gap -----------------------------------------------------------------------


def test_the_gap_leaves_them_out_and_says_whose_they_are(fake):
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    found, site = verdict(fake, onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    gap = _unaccounted_gib(site, tuning, leftovers=found)
    # half of 10 GiB is written
    assert gap.kept == 5 and gap.kept_rows == 1
    without = _unaccounted_gib(
        site, tuning, leftovers=volumes.Verdict(found.leftovers, found.unused, found.judged, {})
    )
    assert gap.unexplained == without.unexplained - 5
    assert DISK in gap.kept_credit and "kubernetes" in gap.kept_credit
    assert without.kept_credit == ""


def test_the_gap_finding_carries_the_sentence(provider, fake):
    # the guest on the offline node is unread, it would take ceph out of the gap
    fake.data["/cluster/resources"].pop()
    rows = aged_recs(provider, onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    gap = next(r for r in rows if r.kind == "unaccounted-storage")
    assert "5 GiB is 1 volume(s)" in gap.summary and DISK in gap.summary


def test_a_volume_that_goes_from_leftover_to_claimed_starts_over(fake):
    seen: dict = {}
    site = browse(fake)
    now = datetime.now(UTC)
    volumes.judge(site, FinOpsTuning(), now, seen)
    key = "storage/pve-1/local-lvm:vm-150-disk-0"
    assert key in seen
    volumes.judge(site, FinOpsTuning(), now, seen, claimed={"local-lvm:vm-150-disk-0"})
    assert key not in seen


# --- a cluster that didn't answer ----------------------------------------------------------


def down():
    raise RuntimeError("connection refused")


def refused():
    # 403 on persistentvolumes: the cluster is read, what its pvs claim isn't
    return place("lab", [], [], [], SiteInventory(pools=()), pvs_read=False).storage


@pytest.mark.parametrize("reader", [down, refused])
def test_nothing_is_judged_while_a_cluster_s_pvs_are_unread(provider, reader, caplog):
    provider.attach_guest("prod", reader)
    with caplog.at_level(logging.WARNING):
        rows = aged_recs(provider)
    assert not {r.kind for r in rows} & {
        volumes.ORPHAN_VOLUME, volumes.STRAY_VOLUME, volumes.UNUSED_DISK,
    }
    assert "not judged" in caplog.text


def test_what_a_driver_made_is_still_known_then(fake):
    found, _ = shared_verdict(fake, unread=("prod",))
    assert found.leftovers == () and found.unused == () and found.judged == ()
    assert [v.volid for v in found.kept] == [f"local-lvm:{DISK}"]
    assert all("prod" in why for why in found.skipped.values()) and found.skipped


def test_a_pass_without_the_pvs_leaves_the_ages_alone(provider):
    up = True

    def reader():
        return storage_of(pv("lab/pve-1/local-lvm/vm-150-disk-0", name="mydb")) if up else down()

    provider.attach_guest("prod", reader)
    aged_recs(provider)
    before = dict(provider.volume_seen)
    up = False
    provider._browsed = None
    recs(provider)
    assert provider.volume_seen == before and before
    up = True
    provider._browsed = None
    ids = {r.resource.resource_id for r in recs(provider)}
    # one still claimed, the other as old as it was
    assert "pve-1/local-lvm:vm-150-disk-0" not in ids
    assert "pve-2/tank:subvol-170-disk-0" in ids


# --- one disk, two vms ---------------------------------------------------------------------


def test_a_csi_disk_in_an_unused_slot_is_no_unused_disk(fake):
    # `qm disk rescan` puts every volume named for a vmid into its config
    point(fake, "/nodes/pve-1/qemu/100", unused3=f"local-lvm:{DISK}")
    found, _ = verdict(fake)
    assert not [row for row in found.unused if "pvc-" in row.volid]


def test_a_mounted_replicated_volume_is_billed_once(fake):
    with_helper(fake)
    node_vm = next(r for r in fake.data["/cluster/resources"] if r["vmid"] == 101)
    node_vm["status"] = "running"
    alone = {vm.uid: vm.committed_gib for vm in browse(fake).vms()}
    assert alone["qemu/10000"] == 4
    # a pod mounts it, the node vm gets the same disk
    point(fake, "/nodes/pve-2/qemu/101", scsi3=f"tank:vm-10000-{PVC},backup=0,size=5G")
    both = {vm.uid: vm.committed_gib for vm in browse(fake).vms()}
    assert both["qemu/10000"] == 0 and both["qemu/101"] == alone["qemu/101"] + 4
    # a node vm that is off isn't the one that pays
    node_vm["status"] = "stopped"
    assert {vm.uid: vm.committed_gib for vm in browse(fake).vms()} == alone
