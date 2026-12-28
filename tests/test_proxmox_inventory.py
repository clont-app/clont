"""the proxmox wire against canned pve 9 api replies: mapping, auth, usage, read-only"""

from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.parse
from datetime import date
from decimal import Decimal

import pytest

from clont.core.errors import ConfigError
from clont.core.models import Period
from clont.finops.onprem.config import InventoryConfig, OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.waste import OnPremWasteCollector
from clont.providers.onprem.metrics import CPU_PCT
from clont.providers.onprem.provider import OnPremProvider
from clont.providers.onprem.proxmox import (
    NoPermission,
    ProxmoxInventory,
    _bytes,
    _disks,
)

GIB = 1024**3
NOW = time.time()
DAY = date(2026, 12, 17)
PERIOD = Period(start=date(2026, 12, 1), end=DAY)
DAY_SHARE = 24 / 730
POOL_MONTHLY = 7300
TOKEN_USER = "clont@pve!ro"
SECRET = "5f0c6a4e-0000-4000-8000-000000000000"


def node_status(cores, sockets, ram_gib):
    return {
        "cpuinfo": {
            # pve reports cores summed over sockets
            "cores": cores * sockets,
            "sockets": sockets,
            "cpus": cores * sockets * 2,
            "model": "Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz",
            "mhz": "2399.998",
            "hvm": "1",
        },
        "memory": {"total": ram_gib * GIB, "used": 4 * GIB, "free": (ram_gib - 4) * GIB},
        "pveversion": "pve-manager/9.1.1/42db4a6cf33dac83",
        "kversion": "Linux 6.17.2-1-pve #1 SMP PREEMPT_DYNAMIC",
        "uptime": 86400,
    }


def storage(sid, kind, content, total_gib, used_gib, shared=0):
    return {
        "storage": sid,
        "type": kind,
        "content": content,
        "shared": shared,
        "active": 1,
        "enabled": 1,
        "total": total_gib * GIB,
        "used": used_gib * GIB,
        "avail": (total_gib - used_gib) * GIB,
        "used_fraction": used_gib / total_gib,
    }


def rrd(rows, cpu, mem, maxmem, step=10800):
    return [
        {
            "time": int(NOW) - (rows - i) * step,
            "cpu": cpu,
            "maxcpu": 2,
            "mem": mem,
            "maxmem": maxmem,
            "disk": 0,
            "maxdisk": 32 * GIB,
            "netin": 1000.5,
            "netout": 900.25,
        }
        for i in range(rows)
    ] + [{"time": int(NOW)}]  # a slot the rrd holds nothing for


def api():
    """path -> data, the `data` member of every reply"""
    return {
        "/access/ticket": {
            "ticket": "PVE:clont@pve:6761A2B0::c2lnbmF0dXJl",
            "CSRFPreventionToken": "6761A2B0:Y3NyZg",
            "username": "clont@pve",
            "cap": {},
        },
        "/cluster/status": [
            {"type": "cluster", "id": "cluster", "name": "lab-pve", "nodes": 3, "quorate": 1,
             "version": 3},
            {"type": "node", "id": "node/pve-1", "name": "pve-1", "nodeid": 1, "online": 1,
             "local": 1, "ip": "192.168.10.31", "level": ""},
            {"type": "node", "id": "node/pve-2", "name": "pve-2", "nodeid": 2, "online": 1,
             "local": 0, "ip": "192.168.10.32", "level": ""},
            {"type": "node", "id": "node/pve-3", "name": "pve-3", "nodeid": 3, "online": 0,
             "local": 0, "ip": "192.168.10.33", "level": ""},
        ],
        "/nodes": [
            {"node": "pve-1", "status": "online", "type": "node", "id": "node/pve-1",
             "cpu": 0.04, "maxcpu": 8, "mem": 4 * GIB, "maxmem": 32 * GIB, "uptime": 86400,
             "level": "", "ssl_fingerprint": "AA:BB"},
            {"node": "pve-2", "status": "online", "type": "node", "id": "node/pve-2",
             "cpu": 0.02, "maxcpu": 8, "mem": 4 * GIB, "maxmem": 32 * GIB, "uptime": 86400,
             "level": "", "ssl_fingerprint": "CC:DD"},
            # offline, the cluster still has its last known size
            {"node": "pve-3", "status": "offline", "type": "node", "id": "node/pve-3",
             "maxcpu": 8, "maxmem": 32 * GIB},
        ],
        "/nodes/pve-1/status": node_status(4, 1, 32),
        "/nodes/pve-2/status": node_status(4, 1, 32),
        "/nodes/pve-1/storage": [
            storage("local", "dir", "iso,vztmpl,backup", 40, 10),
            storage("local-lvm", "lvmthin", "images,rootdir", 100, 20),
            storage("ceph", "rbd", "images", 1000, 300, shared=1),
        ],
        "/nodes/pve-2/storage": [
            storage("local", "dir", "iso,vztmpl,backup", 40, 12),
            storage("local-lvm", "lvmthin", "rootdir,images", 200, 50),
            storage("ceph", "rbd", "images", 1000, 300, shared=1),
        ],
        "/nodes/pve-1/storage/local-lvm/content": [
            {"volid": "local-lvm:vm-100-disk-0", "format": "raw", "size": 32 * GIB,
             "vmid": "100", "content": "images", "ctime": 1765000000},
            {"volid": "local-lvm:base-102-disk-0", "format": "raw", "size": 10 * GIB,
             "vmid": "102", "content": "images", "ctime": 1765000000},
        ],
        "/nodes/pve-2/storage/local-lvm/content": [
            {"volid": "local-lvm:vm-200-disk-0", "format": "raw", "size": 8 * GIB,
             "vmid": "200", "content": "rootdir", "ctime": 1765000000},
        ],
        "/nodes/pve-1/storage/ceph/content": [
            # rbd reports what the image holds, a thin 64g disk with 10g written
            {"volid": "ceph:vm-101-disk-0", "format": "raw", "size": 64 * GIB,
             "used": 10 * GIB, "vmid": "101", "content": "images"},
            {"volid": "ceph:vm-101-disk-1", "format": "raw", "size": 528 * 1024,
             "vmid": "101", "content": "images"},
        ],
        "/cluster/resources": [
            {"id": "qemu/100", "type": "qemu", "vmid": 100, "name": "web-01", "node": "pve-1",
             "status": "running", "maxcpu": 2, "maxmem": 4 * GIB, "maxdisk": 32 * GIB,
             "cpu": 0.21, "mem": 2 * GIB, "disk": 0, "template": 0, "uptime": 3600},
            {"id": "qemu/101", "type": "qemu", "vmid": 101, "name": "db-01", "node": "pve-2",
             "status": "stopped", "maxcpu": 4, "maxmem": 8 * GIB, "maxdisk": 64 * GIB,
             "cpu": 0, "mem": 0, "disk": 0, "template": 0, "uptime": 0},
            {"id": "qemu/102", "type": "qemu", "vmid": 102, "name": "tmpl-debian",
             "node": "pve-1", "status": "stopped", "maxcpu": 1, "maxmem": 2 * GIB,
             "maxdisk": 10 * GIB, "template": 1},
            {"id": "lxc/200", "type": "lxc", "vmid": 200, "name": "dns-01", "node": "pve-2",
             "status": "running", "maxcpu": 1, "maxmem": 512 * 1024**2, "maxdisk": 8 * GIB,
             "disk": 2 * GIB, "template": 0},
            # on the offline node: listed, config unreadable
            {"id": "qemu/103", "type": "qemu", "vmid": 103, "name": "old-03", "node": "pve-3",
             "status": "unknown", "maxcpu": 2, "maxmem": 2 * GIB, "maxdisk": 20 * GIB},
        ],
        "/nodes/pve-1/qemu/100/config": {
            "name": "web-01", "cores": 2, "sockets": 1, "memory": "4096", "ostype": "l26",
            "scsi0": "local-lvm:vm-100-disk-0,iothread=1,size=32G",
            "ide2": "local:iso/debian-13.2.0-amd64-netinst.iso,media=cdrom,size=754M",
            "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0",
            "smbios1": "uuid=4b0c3a8e-1111-4222-8333-444455556666",
            "parent": "before-upgrade",
            "digest": "abc",
        },
        "/nodes/pve-1/qemu/100/snapshot": [
            {"name": "base", "snaptime": int(NOW) - 30 * 86400, "description": "",
             "vmstate": 0},
            {"name": "before-upgrade", "parent": "base", "snaptime": int(NOW) - 10 * 86400,
             "description": "pre 9.1", "vmstate": 1},
            {"name": "current", "parent": "before-upgrade", "running": 1,
             "description": "You are here!", "digest": "abc"},
        ],
        "/nodes/pve-2/qemu/101/config": {
            "name": "db-01", "cores": 4, "memory": "8192",
            "virtio0": "ceph:vm-101-disk-0,size=64G",
            "efidisk0": "ceph:vm-101-disk-1,efitype=4m,size=528K",
            "ide2": "none,media=cdrom",
            "scsi1": "/dev/disk/by-id/ata-WDC_WD40,size=3T",
        },
        "/nodes/pve-1/qemu/102/config": {
            "name": "tmpl-debian", "template": 1, "memory": "2048",
            "scsi0": "local-lvm:base-102-disk-0,size=10G",
        },
        "/nodes/pve-2/lxc/200/config": {
            "hostname": "dns-01", "cores": 1, "memory": 512, "swap": 512,
            "rootfs": "local-lvm:vm-200-disk-0,size=8G", "ostype": "debian",
        },
        "/nodes/pve-1/qemu/100/rrddata": rrd(56, 0.25, 1 * GIB, 4 * GIB),
        # three slots is not two days of history
        "/nodes/pve-2/lxc/200/rrddata": rrd(3, 0.5, 256 * 1024**2, 512 * 1024**2),
    }


class FakeApi:
    """swaps `ProxmoxInventory._fetch`, records what was asked and how"""

    def __init__(self, data=None, *, deny=()):
        self.data = api() if data is None else data
        self.deny = set(deny)
        self.down = {"pve-3"}
        self.requests = []

    def __call__(self, session, request):
        url = urllib.parse.urlsplit(request.full_url)
        path = url.path.removeprefix("/api2/json")
        self.requests.append(
            {
                "method": request.get_method(),
                "path": path,
                "query": dict(urllib.parse.parse_qsl(url.query)),
                "headers": {k.lower(): v for k, v in request.header_items()},
                "body": request.data,
                "host": url.netloc,
            }
        )
        if path in self.deny:
            raise urllib.error.HTTPError(request.full_url, 403, "Permission check failed", {}, None)
        # any node answers for a dead one's rrd, the rest is asked of the node itself
        if path.split("/")[2:3] in [[n] for n in self.down] and not path.endswith("/rrddata"):
            raise urllib.error.HTTPError(
                request.full_url, 595, "No route to host", {}, io.BytesIO(b"")
            )
        if path not in self.data:
            raise urllib.error.HTTPError(request.full_url, 500, "does not exist", {}, None)
        return json.loads(json.dumps({"data": self.data[path]}))


@pytest.fixture
def fake(monkeypatch):
    found = FakeApi()
    monkeypatch.setattr(ProxmoxInventory, "_fetch", lambda self, req: found(self, req))
    return found


def session(user=TOKEN_USER, **kwargs):
    return ProxmoxInventory("pve.lab", user, SECRET, **kwargs)


def read(user=TOKEN_USER, window=0):
    with session(user) as s:
        return s.site(usage_window_days=window), s


def test_a_three_node_cluster_is_one_pool(fake):
    site, _ = read()
    assert len(site.pools) == 1
    pool = site.pools[0]
    assert (pool.name, pool.kind, pool.key) == ("lab-pve", "cluster", "lab-pve")
    assert [h.name for h in pool.hosts] == ["pve-1", "pve-2", "pve-3"]
    one = pool.hosts[0]
    # total cores, never threads
    assert (one.cores, one.threads, one.ram_gib, one.version) == (4, 8, Decimal(32), "9.1.1")


def test_a_two_socket_node_is_not_counted_twice(fake):
    fake.data["/nodes/pve-1/status"] = node_status(16, 2, 256)
    site, _ = read()
    one = site.pools[0].hosts[0]
    assert (one.cores, one.threads) == (32, 64)


def test_an_offline_node_is_a_powered_off_host(fake):
    site, _ = read()
    pool = site.pools[0]
    assert pool.hosts_powered_off == ("pve-3",)
    off = pool.hosts[2]
    # sized off the cluster's last known logical cpus, its status is unreachable
    assert (off.cores, off.ram_gib) == (8, Decimal(32))
    # still installed iron: in the divisor
    assert pool.capacity()["vcpu"] == Decimal(16)


def test_an_offline_node_with_no_size_is_left_out(fake):
    fake.data["/nodes"][2] = {"node": "pve-3", "status": "offline", "type": "node"}
    site, _ = read()
    assert [h.name for h in site.pools[0].hosts] == ["pve-1", "pve-2"]
    # its vm has no host clont could price, it is an orphan, not lost
    assert [vm.name for vm in site.orphan_vms] == ["old-03"]


def test_shared_storage_is_one_datastore_local_is_one_per_node(fake):
    site, _ = read()
    by_uid = {ds.uid: ds for ds in site.datastores}
    assert set(by_uid) == {"storage/ceph", "storage/pve-1/local-lvm", "storage/pve-2/local-lvm"}
    ceph = by_uid["storage/ceph"]
    assert ceph.name == "ceph"
    assert ceph.mount_hosts == ("pve-1", "pve-2")
    assert ceph.capacity_gib == Decimal(1000)
    assert by_uid["storage/pve-1/local-lvm"].name == "pve-1/local-lvm"
    assert by_uid["storage/pve-1/local-lvm"].capacity_gib == Decimal(100)
    assert by_uid["storage/pve-2/local-lvm"].capacity_gib == Decimal(200)
    assert by_uid["storage/pve-2/local-lvm"].mount_hosts == ("pve-2",)
    # iso/backup-only `local` holds no guest disk, it's not vm capacity
    assert site.pools[0].capacity()["storage_gib"] == Decimal(1300)
    # the shared one is listed once, not per node
    content = [r["path"] for r in fake.requests if r["path"].endswith("/ceph/content")]
    assert content == ["/nodes/pve-1/storage/ceph/content"]


def test_running_stopped_template_and_lxc(fake):
    site, _ = read()
    vms = {vm.uid: vm for vm in site.vms()}
    web, db, tmpl, ct = vms["qemu/100"], vms["qemu/101"], vms["qemu/102"], vms["lxc/200"]

    assert (web.name, web.host, web.running, web.vcpu, web.ram_gib) == (
        "web-01", "pve-1", True, 2, Decimal(4)
    )
    assert web.datastores == ("storage/pve-1/local-lvm",)
    # the cdrom iso is not a disk. nobody says how full the thin one is, so it counts as
    # what its storage has in use at most
    assert web.disk_gib == Decimal(32)
    assert web.committed_gib == web.guessed_gib == Decimal(20)
    assert web.bios_uuid == "4b0c3a8e-1111-4222-8333-444455556666"

    assert not db.powered_on and not db.template
    assert db.provisioned()["vcpu"] == 0
    # thin rbd: 64g promised, 10g written; the efi disk has no `used`, counted at size
    efi = Decimal(528 * 1024) / GIB
    assert db.disk_gib == Decimal(64) + efi
    assert db.committed_gib == Decimal(10) + efi
    assert db.datastores == ("storage/ceph",)

    assert tmpl.template and not tmpl.running
    assert tmpl.committed_gib == Decimal(10)

    assert (ct.name, ct.vcpu, ct.ram_gib, ct.running) == ("dns-01", 1, Decimal("0.5"), True)
    assert ct.datastores == ("storage/pve-2/local-lvm",)

    by_uid = {ds.uid: ds for ds in site.datastores}
    assert by_uid["storage/ceph"].vms == ("qemu/101",)
    assert set(by_uid["storage/pve-1/local-lvm"].vms) == {"qemu/100", "qemu/102"}


def test_a_vm_on_an_offline_node_keeps_the_cluster_numbers(fake):
    site, _ = read()
    old = next(vm for vm in site.vms() if vm.uid == "qemu/103")
    assert old.host == "pve-3" and not old.powered_on
    assert (old.vcpu, old.committed_gib) == (2, Decimal(20))
    assert old in site.pools[0].vms


def test_snapshots_are_flattened_root_first(fake):
    site, _ = read()
    web = next(vm for vm in site.vms() if vm.uid == "qemu/100")
    assert [s.path for s in web.snapshots] == ["base", "base / before-upgrade"]
    assert web.snapshots[0].uid == "qemu/100@base"
    assert web.snapshots[0].created is not None
    # only a vm whose config names a parent has its snapshot list read
    asked = {r["path"] for r in fake.requests if r["path"].endswith("/snapshot")}
    assert asked == {"/nodes/pve-1/qemu/100/snapshot"}


def test_token_auth_sends_the_token_header_and_never_posts(fake):
    with session() as s:
        s.site()
    headers = fake.requests[0]["headers"]
    assert headers["authorization"] == f"PVEAPIToken={TOKEN_USER}={SECRET}"
    assert "cookie" not in headers
    assert all(r["method"] == "GET" for r in fake.requests)
    assert fake.requests[0]["host"] == "pve.lab:8006"


def test_ticket_auth_posts_once_then_uses_the_cookie(fake):
    with session("clont@pve") as s:
        s.site()
    login, *rest = fake.requests
    assert (login["method"], login["path"]) == ("POST", "/access/ticket")
    assert urllib.parse.parse_qs(login["body"].decode()) == {
        "username": ["clont@pve"],
        "password": [SECRET],
    }
    assert rest and all(r["method"] == "GET" for r in rest)
    assert rest[0]["headers"]["cookie"] == "PVEAuthCookie=PVE:clont@pve:6761A2B0::c2lnbmF0dXJl"
    assert rest[0]["headers"]["csrfpreventiontoken"] == "6761A2B0:Y3NyZg"
    assert "authorization" not in rest[0]["headers"]


def test_a_refused_login_is_a_config_error(monkeypatch):
    def refuse(self, request):
        raise urllib.error.HTTPError(request.full_url, 401, "authentication failure", {}, None)

    monkeypatch.setattr(ProxmoxInventory, "_fetch", refuse)
    with pytest.raises(ConfigError, match="login refused"):
        session("clont@pve").connect()


def test_only_gets_after_the_login(fake):
    with session("clont@pve") as s:
        s.site(usage_window_days=7)
    methods = [m for m, _ in s.calls]
    assert methods[0] == "POST"
    assert set(methods[1:]) == {"GET"}
    assert s.calls[0][1] == "/access/ticket"
    # the session's own record matches the wire
    assert [(r["method"], r["path"]) for r in fake.requests] == s.calls


def test_usage_rows_from_rrddata(fake):
    site, _ = read(window=7)
    row = site.usage["qemu/100"]
    # rrd cpu is a fraction of the vm's own vcpus, mem bytes of its maxmem
    assert row.cpu_pct == Decimal(25)
    assert row.vcpu == Decimal("0.5")
    assert row.ram_pct == Decimal(25)
    assert row.ram_gib == Decimal(1)
    # three slots is under two days, no row rather than a guess
    assert "lxc/200" not in site.usage
    # stopped guests are never asked
    rrd_paths = {r["path"] for r in fake.requests if r["path"].endswith("/rrddata")}
    assert rrd_paths == {"/nodes/pve-1/qemu/100/rrddata", "/nodes/pve-2/lxc/200/rrddata"}
    assert {r["query"]["timeframe"] for r in fake.requests if "rrddata" in r["path"]} == {"week"}


def test_a_long_window_asks_the_month_series(fake):
    with session() as s:
        samples, _ = s.samples(
            tuple(vm for vm in s.site().vms() if vm.uid == "qemu/100"), 14, {"pve-1"}
        )
    asked = [r["query"] for r in fake.requests if r["path"].endswith("/rrddata")]
    assert asked == [{"timeframe": "month", "cf": "AVERAGE"}]
    assert len(samples["qemu/100"][CPU_PCT]) == 56


def test_no_window_reads_no_rrd(fake):
    read(window=0)
    assert not any("rrddata" in r["path"] for r in fake.requests)


def test_cluster_id_is_stable_and_not_the_endpoint(fake):
    _, one = read()
    _, two = read()
    assert one.instance_uuid == two.instance_uuid
    assert one.instance_uuid and "pve.lab" not in one.instance_uuid


def test_a_standalone_node_is_its_own_host_pool(fake):
    data = fake.data
    data["/cluster/status"] = [
        {"type": "node", "id": "node/pve-1", "name": "pve-1", "nodeid": 0, "online": 1,
         "local": 1, "ip": "192.168.10.31", "level": ""}
    ]
    data["/nodes"] = data["/nodes"][:1]
    data["/cluster/resources"] = [r for r in data["/cluster/resources"] if r["node"] == "pve-1"]
    site, s = read()
    pool = site.pools[0]
    assert (pool.name, pool.kind) == ("pve-1", "host")
    assert s.instance_uuid is not None


def test_the_vsphere_only_surface_is_inert(fake):
    with session() as s:
        site = s.site(browse=True, clones=True, cns=True, devices=True, layout_lag_minutes=5)
        assert s.browse_grants() is None
    assert (s.clones_failed, s.cns_failed, s.browse_denied) == (False, False, [])
    assert site.files == {} and site.clones is None and site.cns is None


def test_disk_parsing():
    assert _bytes("32G") == 32 * GIB
    assert _bytes("528K") == 528 * 1024
    assert _bytes("1.5T") == int(Decimal("1.5") * 1024**4)
    assert _bytes("1024") == 1024
    assert _bytes("") == 0
    config = {
        "scsi0": "local-lvm:vm-1-disk-0,size=8G",
        "unused0": "local-lvm:vm-1-disk-1",
        "ide2": "local:iso/x.iso,media=cdrom",
        "sata0": "/dev/sdb,size=1T",
        "net0": "virtio=AA,bridge=vmbr0",
    }
    assert _disks("qemu", config) == [
        ("local-lvm", "local-lvm:vm-1-disk-0", 8 * GIB),
        ("local-lvm", "local-lvm:vm-1-disk-1", 0),
    ]
    lxc = {"rootfs": "local:200/vm-200-disk-0.raw,size=4G", "mp0": "ceph:x,mp=/d"}
    assert _disks("lxc", lxc) == [
        ("ceph", "ceph:x", 0),
        ("local", "local:200/vm-200-disk-0.raw", 4 * GIB),
    ]


def test_proxmox_defaults_to_port_8006_and_vsphere_keeps_443():
    pve = InventoryConfig(kind="proxmox", endpoint="pve", username=TOKEN_USER, password="x")
    assert pve.port == 8006
    assert InventoryConfig(endpoint="vc", username="u", password="x").port == 443
    pinned = InventoryConfig(
        kind="proxmox", endpoint="pve", username=TOKEN_USER, password="x", port=443
    )
    assert pinned.port == 443


def site_config(**inventory):
    return OnPremSite(
        inventory=InventoryConfig(
            kind="proxmox",
            endpoint="pve.lab",
            username=TOKEN_USER,
            password_env="PVE_TOKEN",
            **inventory,
        ),
        rate_card={"hardware_amortization": POOL_MONTHLY},
    )


@pytest.fixture
def provider(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    return OnPremProvider("lab", site_config(usage_window_days=7))


def test_the_provider_dispatches_to_proxmox(provider, fake):
    provider.authenticate()
    assert provider.account_id
    assert provider.regions() == ["lab-pve"]
    assert fake.requests[0]["headers"]["authorization"] == f"PVEAPIToken={TOKEN_USER}={SECRET}"


def test_a_proxmox_site_gets_priced(provider):
    records = OnPremCostCollector(provider).collect(PERIOD)
    vms = {r.resource.resource_id for r in records if r.service == "vm"}
    assert vms == {"web-01", "db-01", "tmpl-debian", "dns-01", "old-03"}
    assert any(r.service == "headroom" for r in records)
    total = sum(float(r.cost.amount) for r in records)
    # the vms plus the headroom add back up to what the cluster costs
    assert total == pytest.approx(POOL_MONTHLY * DAY_SHARE, abs=0.05)
    assert all(r.alias == "lab" and r.cloud == "onprem" for r in records)


def test_a_proxmox_site_gets_waste_findings(provider):
    recs = OnPremWasteCollector(provider).recommendations(PERIOD)
    kinds = {rec.kind for rec in recs}
    assert "old-vm-snapshot" in kinds
    assert "powered-off-host" in kinds
    assert "rightsize-vm" in kinds
    assert {"stopped-vm", "template-disk"} & kinds


def test_preflight_names_the_auditor_role(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    fake.deny = {"/nodes/pve-1/status"}
    provider = OnPremProvider("lab", site_config())
    (hint,) = provider.preflight()
    assert hint.startswith(f"{TOKEN_USER}: the PVEAuditor role on /")


def test_preflight_names_a_login_that_sees_no_node(fake, monkeypatch):
    monkeypatch.setenv("PVE_TOKEN", SECRET)
    fake.data["/nodes"] = []
    provider = OnPremProvider("lab", site_config())
    (hint,) = provider.preflight()
    assert "no node is visible" in hint and "PVEAuditor" in hint


def test_preflight_is_quiet_with_the_role(provider):
    assert provider.preflight() == []


# --- a login with too little, and one with too much ------------------------------------


@pytest.mark.parametrize("user", [TOKEN_USER, "clont@pve"])
def test_a_login_with_no_role_is_told_the_command_that_gives_it(fake, user):
    fake.deny = {"/cluster/status"}
    with pytest.raises(NoPermission) as caught:
        session(user).connect()
    said = str(caught.value)
    assert "pveum acl modify / -user clont@pve -role PVEAuditor" in said
    # only a token has rights of its own to forget
    assert ("-token 'clont@pve!" in said) is ("!" in user)
    assert SECRET not in said


def test_the_auditor_role_logs_in_without_a_warning(provider, fake, caplog):
    fake.data["/access/permissions"] = {
        "/": {"VM.Audit": 1, "VM.GuestAgent.Audit": 1, "Sys.Audit": 1, "Datastore.Audit": 1,
              "Pool.Audit": 1, "SDN.Audit": 1, "Mapping.Audit": 1},
    }
    with caplog.at_level("WARNING"):
        provider.authenticate()
    assert caplog.messages == []
    assert {r["method"] for r in fake.requests} == {"GET"}


def test_a_token_that_could_change_the_cluster_is_named(provider, fake, caplog):
    fake.data["/access/permissions"] = {
        "/": {"VM.Audit": 1}, "/vms": {"VM.PowerMgmt": 1, "VM.Allocate": 0},
    }
    with caplog.at_level("WARNING"):
        provider.authenticate()
    assert caplog.messages == [
        f"lab: {TOKEN_USER} holds more than clont needs: VM.Allocate, VM.PowerMgmt. "
        "clont only reads, the PVEAuditor role is enough"
    ]


@pytest.mark.parametrize("how", ["denied", "missing"])
def test_permissions_that_cant_be_read_stop_nobody(provider, fake, caplog, how):
    if how == "denied":
        fake.deny = {"/access/permissions"}
    else:
        fake.data.pop("/access/permissions", None)
    with caplog.at_level("WARNING"):
        provider.authenticate()
    assert provider.account_id and caplog.messages == []
