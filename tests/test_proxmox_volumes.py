"""proxmox leftover volumes: unused disks, orphan and stray volumes, and what stays live"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from clont.finops.base import FinOpsTuning
from clont.finops.onprem import volumes
from clont.finops.onprem.waste import OnPremWasteCollector, _unaccounted_gib
from clont.providers.onprem.provider import OnPremProvider
from tests.test_proxmox_inventory import (
    GIB,
    NOW,
    PERIOD,
    SECRET,
    FakeApi,
    ProxmoxInventory,
    api,
    site_config,
)

OLD = int(NOW) - 30 * 86400
YOUNG = int(NOW) - 86400


def vol(volid, vmid, gib, ctime=OLD, content="images"):
    return {"volid": volid, "format": "raw", "size": gib * GIB, "vmid": str(vmid),
            "content": content, "ctime": ctime}


def pending(config):
    # what /pending answers when nothing is pending: every key with its current value
    return [{"key": k, "value": v} for k, v in config.items()]


def leftover_api():
    data = api()
    data["/nodes/pve-1/storage/local-lvm/content"] += [
        vol("local-lvm:vm-150-disk-0", 150, 20),             # orphan: no guest 150
        vol("local-lvm:vm-151-disk-0", 151, 20, YOUNG),      # orphan shape, a day old
        vol("local-lvm:vm-100-disk-1", 100, 6),              # only a snapshot names it
        vol("local-lvm:vm-100-state-before-upgrade", 100, 4),  # a snapshot's saved ram
        vol("local-lvm:vm-100-cloudinit", 100, 0),           # cloud-init drive, a cdrom
    ]
    data["/nodes/pve-2/storage/local-lvm/content"] += [
        vol("local-lvm:vm-200-disk-1", 200, 5, content="rootdir"),  # unused0 of dns-01
        vol("local-lvm:vm-100-disk-0", 100, 32),             # web-01 runs on pve-1
    ]
    data["/nodes/pve-1/storage/ceph/content"] += [
        vol("ceph:vm-101-disk-2", 101, 16),                  # stray: db-01 names it nowhere
        vol("ceph:vm-101-disk-3", 101, 8),                   # added, pending a reboot
        vol("ceph:vm-103-disk-0", 103, 20),                  # 103 sits on the offline node
    ]
    data["/nodes/pve-1/qemu/100/config"]["ide0"] = "local-lvm:vm-100-cloudinit,media=cdrom"
    data["/nodes/pve-2/lxc/200/config"]["unused0"] = "local-lvm:vm-200-disk-1"
    for path in ("/nodes/pve-1/qemu/100", "/nodes/pve-2/qemu/101", "/nodes/pve-1/qemu/102",
                 "/nodes/pve-2/lxc/200"):
        data[f"{path}/pending"] = pending(data[f"{path}/config"])
    data["/nodes/pve-2/qemu/101/pending"].append(
        {"key": "scsi2", "pending": "ceph:vm-101-disk-3,size=8G"}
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
    # the fake answers every path the same: VM.Audit on all of them
    data["/access/permissions"] = {
        path: {"VM.Audit": 1, "Datastore.Audit": 1}
        for path in ("/vms", "/vms/150", "/vms/151", "/vms/152", "/vms/160")
    }
    return data


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi(leftover_api())
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    return found


def browse(fake):
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        return session.site(browse=True)


def verdict(fake, **tuning):
    site = browse(fake)
    return volumes.judge(site, FinOpsTuning(**tuning), datetime.now(UTC)), site


def kinds(found):
    return {(row.kind, row.volid, row.datastore.name) for row in found.leftovers}


def test_the_cost_pass_reads_no_pointers(fake):
    with ProxmoxInventory("pve.lab", "clont@pve!ro", SECRET) as session:
        site = session.site()
    assert site.volumes is None
    assert not [r for r in fake.requests if r["path"].endswith(("/pending", "/tasks"))]


def test_orphan_and_stray_volumes_are_found(fake):
    found, _ = verdict(fake)
    assert kinds(found) == {
        (volumes.ORPHAN_VOLUME, "local-lvm:vm-150-disk-0", "pve-1/local-lvm"),
        (volumes.STRAY_VOLUME, "ceph:vm-101-disk-2", "ceph"),
        # the same volid on another node's local storage is another volume
        (volumes.STRAY_VOLUME, "local-lvm:vm-100-disk-0", "pve-2/local-lvm"),
    }
    stray = next(r for r in found.leftovers if r.volid == "ceph:vm-101-disk-2")
    assert stray.vm.name == "db-01" and stray.vmid == "101"
    assert stray.doubts == (volumes.SHARED_DOUBT,)
    orphan = next(r for r in found.leftovers if r.kind == volumes.ORPHAN_VOLUME)
    assert orphan.vm is None and orphan.size_gib == 20 and orphan.doubts == ()


def test_what_a_guest_points_at_from_anywhere_stays_live(fake):
    found, _ = verdict(fake)
    flagged = {row.volid for row in found.leftovers}
    # snapshot-only disk, saved ram, cloud-init, a pending disk, a template's base
    for volid in ("local-lvm:vm-100-disk-1", "local-lvm:vm-100-state-before-upgrade",
                  "local-lvm:vm-100-cloudinit", "ceph:vm-101-disk-3",
                  "local-lvm:base-102-disk-0"):
        assert volid not in flagged, volid
    # 103's node is offline, its config unread: blind. 151 is a day old
    assert "ceph:vm-103-disk-0" not in flagged
    assert "local-lvm:vm-151-disk-0" not in flagged


def test_unused_disks_are_read_off_the_config(fake):
    found, _ = verdict(fake)
    [row] = found.unused
    assert (row.vm.name, row.slot, row.volid, row.size_gib) == (
        "dns-01", "unused0", "local-lvm:vm-200-disk-1", 5,
    )


def test_a_locked_or_busy_guest_gets_no_verdict(fake):
    fake.data["/nodes/pve-2/qemu/101/config"]["lock"] = "migrate"
    fake.data["/nodes/pve-1/tasks"] = [{"upid": "UPID:pve-1:x:qmrestore:150:root@pam:",
                                        "type": "qmrestore", "id": "150"}]
    found, _ = verdict(fake)
    assert {row.volid for row in found.leftovers} == {"local-lvm:vm-100-disk-0"}


def test_a_replica_on_the_target_node_is_live(fake):
    fake.data["/cluster/replication"] = [{"id": "100-0", "guest": 100, "target": "pve-2",
                                         "type": "local", "jobnum": 0}]
    found, _ = verdict(fake)
    assert "local-lvm:vm-100-disk-0" not in {row.volid for row in found.leftovers}


def test_a_linked_clone_holds_its_base(fake):
    fake.data["/nodes/pve-1/qemu/102/config"]["scsi0"] = "local-lvm:base-102-disk-0,size=10G"
    fake.data["/nodes/pve-2/lxc/200/config"]["rootfs"] = (
        "local-lvm:base-102-disk-0/vm-200-disk-0,size=8G"
    )
    fake.data["/nodes/pve-2/lxc/200/pending"] = pending(fake.data["/nodes/pve-2/lxc/200/config"])
    fake.data["/nodes/pve-2/storage/local-lvm/content"].append(
        vol("local-lvm:base-102-disk-0", 102, 10)
    )
    found, _ = verdict(fake)
    flagged = {(row.volid, row.datastore.name) for row in found.leftovers}
    assert ("local-lvm:base-102-disk-0", "pve-2/local-lvm") not in flagged


def test_a_list_that_hides_guest_volumes_judges_nothing_on_it(fake):
    # what PVEAuditor gets: pve drops the guest volumes it may not see from the list
    fake.data["/nodes/pve-2/storage/local-lvm/content"] = [
        v for v in fake.data["/nodes/pve-2/storage/local-lvm/content"]
        if v["volid"] != "local-lvm:vm-200-disk-0"
    ]
    found, _ = verdict(fake)
    assert "pve-2/local-lvm" in found.skipped
    assert "VM.Config.Disk" in found.skipped["pve-2/local-lvm"]
    assert all(row.datastore.name != "pve-2/local-lvm" for row in found.leftovers)
    # the other storages still are
    assert {row.datastore.name for row in found.leftovers} == {"pve-1/local-lvm", "ceph"}


def test_auditor_lists_nothing_and_unused_disks_still_show(fake):
    for path in list(fake.data):
        if path.endswith("/content"):
            fake.data[path] = []
    found, _ = verdict(fake)
    assert found.leftovers == ()
    [row] = found.unused
    assert row.size_gib is None


@pytest.mark.parametrize("path", ["/cluster/replication", "/nodes/pve-1/tasks"])
def test_an_unreadable_task_or_replication_list_judges_nothing(fake, path):
    fake.deny.add(path)
    found, _ = verdict(fake)
    assert found.leftovers == ()
    assert set(found.skipped) == {"pve-1/local-lvm", "pve-2/local-lvm", "ceph"}


def test_a_token_that_sees_disks_but_not_guests_calls_nothing_an_orphan(fake):
    # VM.Config.Disk on /vms without VM.Audit: pve lists the volumes, the guests stay
    # hidden, and every disk would read as an orphan. seen live on lab-pve
    fake.data["/access/permissions"] = {
        "/vms": {"VM.Audit": 1}, "/vms/150": {"VM.Config.Disk": 1},
    }
    found, _ = verdict(fake)
    assert volumes.ORPHAN_VOLUME not in {row.kind for row in found.leftovers}
    asked = [r["query"] for r in fake.requests if r["path"] == "/access/permissions"]
    assert {"path": "/vms/150"} in asked and {"path": "/vms/151"} in asked


def test_a_token_that_sees_guests_only_through_a_pool_judges_nothing(fake):
    # no VM.Audit on /vms: a guest outside its pools is hidden, and so is what it uses
    fake.data["/access/permissions"] = {"/vms": {"Datastore.Audit": 1}}
    found, _ = verdict(fake)
    assert found.leftovers == ()
    assert len(found.skipped) == 3
    # unused disks are read off configs it can see, they still show
    assert [row.slot for row in found.unused] == ["unused0"]


def test_without_a_create_time_the_age_is_how_long_it_stayed_unreferenced(fake):
    # rbd and zfs list no ctime: a memory across passes stands in for it
    item = vol("ceph:vm-160-disk-0", 160, 12)
    del item["ctime"]
    fake.data["/nodes/pve-1/storage/ceph/content"].append(item)
    site = browse(fake)
    now = datetime.now(UTC)
    seen: dict = {}
    first = volumes.judge(site, FinOpsTuning(), now, seen)
    assert "ceph:vm-160-disk-0" not in {r.volid for r in first.leftovers}
    assert seen["storage/ceph:vm-160-disk-0"] == now
    week = now + timedelta(days=8)
    later = volumes.judge(site, FinOpsTuning(), week, seen)
    row = next(r for r in later.leftovers if r.volid == "ceph:vm-160-disk-0")
    assert row.seen and row.created == now and row.kind == volumes.ORPHAN_VOLUME
    # with no memory (a one-shot run) a storage with no create time judges nothing
    once = volumes.judge(site, FinOpsTuning(), week)
    assert "ceph:vm-160-disk-0" not in {r.volid for r in once.leftovers}


def test_a_volume_that_gets_pointed_at_starts_over(fake):
    item = vol("ceph:vm-101-disk-4", 101, 2)
    del item["ctime"]
    fake.data["/nodes/pve-1/storage/ceph/content"].append(item)
    seen: dict = {}
    volumes.judge(browse(fake), FinOpsTuning(), datetime.now(UTC), seen)
    assert "storage/ceph:vm-101-disk-4" in seen
    fake.data["/nodes/pve-2/qemu/101/config"]["scsi3"] = "ceph:vm-101-disk-4,size=2G"
    fake.data["/nodes/pve-2/qemu/101/pending"] = pending(fake.data["/nodes/pve-2/qemu/101/config"])
    volumes.judge(browse(fake), FinOpsTuning(), datetime.now(UTC), seen)
    assert "storage/ceph:vm-101-disk-4" not in seen


def test_the_waste_pass_keeps_the_memory_on_the_provider(provider, fake):
    item = vol("ceph:vm-160-disk-0", 160, 12)
    del item["ctime"]
    fake.data["/nodes/pve-1/storage/ceph/content"].append(item)
    recs(provider)
    when = provider.volume_seen["storage/ceph:vm-160-disk-0"]
    provider.volume_seen["storage/ceph:vm-160-disk-0"] = when - timedelta(days=8)
    provider._browsed = None  # a day later: a fresh pass
    row = next(r for r in recs(provider) if r.resource.resource_id == "ceph:vm-160-disk-0")
    assert "keeps no create time" in row.summary and "8 days" in row.summary


def test_a_refused_pending_read_blinds_only_that_guest(fake):
    fake.deny.add("/nodes/pve-2/qemu/101/pending")
    found, _ = verdict(fake)
    assert "ceph:vm-101-disk-2" not in {row.volid for row in found.leftovers}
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


def test_the_waste_pass_prices_each_leftover(provider):
    found = {r.kind: [] for r in recs(provider)}
    for r in recs(provider):
        found[r.kind].append(r)
    orphans = found[volumes.ORPHAN_VOLUME]
    strays = found[volumes.STRAY_VOLUME]
    [unused] = found[volumes.UNUSED_DISK]
    assert [r.resource.resource_id for r in orphans] == ["pve-1/local-lvm:vm-150-disk-0"]
    assert {r.resource.resource_id for r in strays} == {
        "ceph:vm-101-disk-2", "pve-2/local-lvm:vm-100-disk-0",
    }
    assert unused.resource.resource_id == "dns-01:unused0"
    for r in (*orphans, *strays, unused):
        assert r.estimated_savings.amount > 0, r
        assert r.approximate
        assert "delete" not in r.summary.lower()
    orphan = orphans[0]
    assert "guest 150" in orphan.summary and "20 GiB" in orphan.summary


def test_a_stray_and_an_unused_disk_route_like_their_guest(provider, fake):
    for row in fake.data["/cluster/resources"]:
        if row["vmid"] == 101:
            row.update(tags="team-data", pool="db")
        if row["vmid"] == 200:
            row.update(tags="owner-ops")
    rows = recs(provider)
    stray = next(r for r in rows if r.resource.resource_id == "ceph:vm-101-disk-2")
    unused = next(r for r in rows if r.kind == volumes.UNUSED_DISK)
    assert dict(stray.resource.tags) == {"team": "data", "pool": "db"}
    assert stray.resource.place == ("pool/db", "lab-pve")
    assert dict(unused.resource.tags) == {"owner": "ops"}
    # an orphan has no guest, so the storage's cluster is all it has
    orphan = next(r for r in rows if r.kind == volumes.ORPHAN_VOLUME)
    assert orphan.resource.tags == () and orphan.resource.place == ("lab-pve",)


def test_an_unused_disk_of_a_stopped_guest_is_priced_once(provider, fake):
    fake.data["/nodes/pve-2/qemu/101/config"]["unused1"] = "ceph:vm-101-disk-2"
    fake.data["/nodes/pve-2/qemu/101/pending"] = pending(fake.data["/nodes/pve-2/qemu/101/config"])
    rows = recs(provider)
    unused = next(r for r in rows if r.resource.resource_id == "db-01:unused1")
    # db-01 is stopped: its whole disk is the stopped-vm line, this one is $0
    assert unused.estimated_savings.amount == 0
    assert "stopped-vm" in unused.summary
    assert "ceph:vm-101-disk-2" not in {
        r.resource.resource_id for r in rows if r.kind == volumes.STRAY_VOLUME
    }


def test_small_leftovers_on_one_storage_fold_into_one_row(provider, fake):
    fake.data["/nodes/pve-1/storage/local-lvm/content"].append(
        vol("local-lvm:vm-152-disk-0", 152, 1)
    )
    rows = recs(provider, onprem_min_savings_usd=10_000)
    ids = {
        r.resource.resource_id for r in rows
        if r.kind in (volumes.ORPHAN_VOLUME, volumes.STRAY_VOLUME)
    }
    # two small ones on pve-1/local-lvm fold, a storage with one keeps it as it is
    assert ids == {
        "pve-1/local-lvm:small-leftovers", "ceph:vm-101-disk-2",
        "pve-2/local-lvm:vm-100-disk-0",
    }
    folded = next(r for r in rows if r.resource.resource_id.endswith("small-leftovers"))
    assert "vm-150-disk-0" in folded.summary and "vm-152-disk-0" in folded.summary


def test_the_storage_gap_does_not_price_a_listed_leftover_twice(fake):
    site = browse(fake)
    tuning = FinOpsTuning(onprem_unaccounted_min_gib=0, onprem_unaccounted_min_pct=0)
    found = volumes.judge(site, tuning, datetime.now(UTC))
    without = _unaccounted_gib(site, tuning)
    with_rows = _unaccounted_gib(site, tuning, leftovers=found)
    # 20 (orphan 150) + 16 (stray on ceph) + 32 (web-01's copy on pve-2)
    assert with_rows.listed == Decimal(68) == sum(row.size_gib for row in found.leftovers)
    assert with_rows.unexplained == without.unexplained - 68
    assert "orphan-volume / stray-volume" in with_rows.listed_credit
