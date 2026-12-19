"""a made-up proxmox ve cluster: three nodes, ceph and local lvm-thin, some waste on each,
and a proxmox backup server it backs up to

answered as canned pve 9 and pbs 4 api replies to the real readers, so the waste and cost
passes see what they would see from a PVEAuditor token on a live cluster and a
DatastoreAudit one on its pbs
"""

from __future__ import annotations

import json
import math
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta
from typing import Any

from clont.finops.onprem.config import BackupConfig, InventoryConfig, OnPremSite
from clont.providers.onprem.pbs import PbsReader
from clont.providers.onprem.provider import OnPremProvider
from clont.providers.onprem.proxmox import ProxmoxInventory

GIB = 1024**3
ALIAS = "proxmox-demo"
CLUSTER = "pve-demo"
TOKEN = "clont@pve!ro"
RRD_STEP = 1800  # pve 9's month series: a slot every 30 minutes, 30 days of them
RRD_DAYS = 30
SLOTS_A_DAY = 86400 // RRD_STEP

CARD = {
    "hardware_capex": 210000,
    "lifetime_months": 60,
    "power_and_cooling": 900,
    "rack_and_network": 450,
}

# name -> sockets, cores per socket, ram gib, subscription (level letter, days to due) or none
NODES = {
    "pve-a": (2, 16, 256, ("s", 21)),    # due soon: subscription-renewal
    "pve-b": (2, 16, 256, ("s", 230)),
    "pve-c": (2, 16, 256, None),         # none at all: subscription-mixed
}


class _Guest:
    def __init__(
        self,
        vmid: int,
        name: str,
        node: str,
        *,
        kind: str = "qemu",
        cores: int | None = 2,
        cpulimit: float | None = None,
        ram_gib: float = 4,
        disks: tuple[tuple[str, int], ...] = (),  # storage, gib
        on: bool = True,
        template: bool = False,
        usage: tuple[float, float] | None = None,  # cpu share of its cores, ram share
        tags: str = "",
        unused: tuple[str, int] | None = None,     # storage, gib: detached, kept as unused0
        snapshot: tuple[str, int] | None = None,   # name, age days
        vmstate: float | None = None,              # data% of its ram state lv on local-lvm
        made: int | None = None,                   # days ago, none = before the rrd
        stopped: int | None = None,                # days ago it was shut down
    ) -> None:
        self.vmid, self.name, self.node, self.kind = vmid, name, node, kind
        self.cores, self.cpulimit, self.ram_gib = cores, cpulimit, ram_gib
        self.disks, self.on, self.template, self.usage = disks, on, template, usage
        self.tags, self.unused, self.snapshot = tags, unused, snapshot
        self.vmstate = vmstate
        self.made, self.stopped = made, stopped


GUESTS = [
    _Guest(100, "web-01", "pve-a", cores=8, ram_gib=16, disks=(("ceph", 80),),
           usage=(0.34, 0.52), tags="team-web;env-prod"),
    _Guest(101, "web-02", "pve-b", cores=8, ram_gib=16, disks=(("ceph", 80),),
           usage=(0.31, 0.55), tags="team-web;env-prod", unused=("local-lvm", 120)),
    _Guest(110, "db-01", "pve-a", cores=16, ram_gib=128, disks=(("ceph", 900),),
           usage=(0.68, 0.86), tags="team-data;env-prod", snapshot=("before-upgrade", 64),
           vmstate=43.0),
    _Guest(120, "reporting-01", "pve-b", cores=8, ram_gib=64, disks=(("ceph", 250),),
           usage=(0.015, 0.07), tags="team-data;env-prod"),
    _Guest(130, "build-01", "pve-c", cores=16, ram_gib=64, disks=(("local-lvm", 200),),
           usage=(0.12, 0.24), tags="team-ci;env-dev", made=9),
    _Guest(140, "erp-legacy", "pve-c", cores=4, ram_gib=16, disks=(("local-lvm", 600),),
           on=False, usage=(0.2, 0.5), tags="team-finance", stopped=25),
    _Guest(9000, "tmpl-debian-13", "pve-a", cores=2, ram_gib=2,
           disks=(("local-lvm", 20),), on=False, template=True),
    _Guest(200, "ct-dns", "pve-b", kind="lxc", cores=1, ram_gib=1,
           disks=(("local-lvm", 8),), usage=(0.08, 0.40), tags="team-infra"),
    # no core limit: billed on the cores it used, not the node's 64 threads
    _Guest(210, "ct-cache", "pve-c", kind="lxc", cores=None, ram_gib=16,
           disks=(("local-lvm", 16),), usage=(0.025, 0.62), tags="team-web;env-prod"),
    _Guest(220, "ct-batch", "pve-a", kind="lxc", cores=None, cpulimit=2, ram_gib=8,
           disks=(("local-lvm", 32),), usage=(0.55, 0.45), tags="team-data;env-dev"),
]

# volumes on a node's local-lvm that no disk points at: name -> node, gib
LEFTOVERS = {
    "vm-160-disk-0": ("pve-c", 250),   # orphan-volume: no guest 160 any more
    "vm-130-disk-1": ("pve-c", 80),    # stray-volume: build-01 names it nowhere
}
LEFTOVER_AGE_DAYS = 45
LOCAL_LVM_GIB = 1800
CEPH_GIB = 12000

PBS = "pbs.demo.invalid"
PBS_STORE = "backups"
PBS_GIB = (6000, 2100)  # total, used
PBS_CARD = {"hardware_capex": 24000, "lifetime_months": 60, "power_and_cooling": 80}
PBS_KEEP_DAYS = 14
# backed up nightly at 01:00: vmid -> logical gib a snapshot. a vm's is its whole disk, an
# lxc's the files in its archive
BACKED_UP = {100: 80, 110: 900, 200: 1.5}
# backups of a guest long gone: vmid, name, gib, snapshots, newest days ago
GONE_BACKUP = (150, "app-old", 120, 5, 30)


def _volid(guest: _Guest, storage: str, index: int) -> str:
    if guest.kind == "lxc":
        return f"{storage}:vm-{guest.vmid}-disk-{index}"
    prefix = "base" if guest.template else "vm"
    return f"{storage}:{prefix}-{guest.vmid}-disk-{index}"


def _config(guest: _Guest, now: float) -> dict:
    out: dict[str, Any] = {"memory": str(int(guest.ram_gib * 1024))}
    if guest.cores is not None:
        out["cores"] = guest.cores
    if guest.cpulimit is not None:
        out["cpulimit"] = str(guest.cpulimit)
    if guest.tags:
        out["tags"] = guest.tags
    if guest.template:
        out["template"] = 1
    for i, (storage, gib) in enumerate(guest.disks):
        volid = _volid(guest, storage, i)
        if guest.kind == "lxc":
            out["rootfs" if i == 0 else f"mp{i - 1}"] = f"{volid},size={gib}G"
        else:
            out[f"scsi{i}"] = f"{volid},iothread=1,size={gib}G"
    if guest.kind == "lxc":
        out.update(hostname=guest.name, ostype="debian", swap=512)
        out["net0"] = f"name=eth0,bridge=vmbr0,hwaddr=BC:24:11:00:{guest.vmid // 100:02X}:00"
    else:
        out.update(name=guest.name, sockets=1, ostype="l26", scsihw="virtio-scsi-single")
        out["net0"] = f"virtio=BC:24:11:00:{guest.vmid % 256:02X}:01,bridge=vmbr0"
        out["smbios1"] = f"uuid=00000000-0000-4000-8000-{guest.vmid:012d}"
        out["meta"] = f"creation-qemu=9.2.0,ctime={int(now) - 400 * 86400}"
    if guest.unused:
        out["unused0"] = f"{guest.unused[0]}:vm-{guest.vmid}-disk-{len(guest.disks)}"
    if guest.snapshot:
        out["parent"] = guest.snapshot[0]
    out["digest"] = f"{guest.vmid:040x}"
    return out


def _rrd(guest: _Guest, maxcpu: float, now: float) -> list[dict]:
    """what pvestatd wrote: sizes every slot, cpu and mem only while it ran"""
    cpu, ram = guest.usage or (0, 0)
    # the fraction is of `maxcpu`: its cores, or every node thread for an lxc with no limit
    cores = guest.cores or guest.cpulimit or maxcpu
    rng = random.Random(guest.vmid)
    rows: list[dict] = []
    start = int(now) - RRD_DAYS * 86400
    made = now - guest.made * 86400 if guest.made else None
    halt = now - guest.stopped * 86400 if guest.stopped else None
    boot = guest.disks[0][1] * GIB if guest.disks else 0
    for i in range(RRD_DAYS * SLOTS_A_DAY):
        t = start + i * RRD_STEP
        if made is not None and t < made:
            rows.append({"time": t})
            continue
        row: dict[str, Any] = {"time": t, "maxcpu": maxcpu, "maxmem": int(guest.ram_gib * GIB),
                               "maxdisk": boot, "disk": 0}
        running = not guest.template and (guest.on or (halt is not None and t < halt))
        if running:
            # a busy day and a quiet night
            day = 0.75 + 0.25 * math.sin(i * 2 * math.pi / SLOTS_A_DAY)
            share = min(1.0, cpu * day * rng.uniform(0.9, 1.1))
            row.update(
                cpu=share * cores / maxcpu,
                mem=int(guest.ram_gib * GIB * min(1.0, ram * rng.uniform(0.95, 1.05))),
                netin=rng.uniform(1e4, 1e6),
                netout=rng.uniform(1e4, 1e6),
                diskread=rng.uniform(1e3, 1e5),
                diskwrite=rng.uniform(1e3, 1e5),
            )
        rows.append(row)
    rows.append({"time": int(now)})  # a slot the rrd holds nothing for, time alone
    return rows


def _node_rrd(threads: int, ram_gib: int, now: float) -> list[dict]:
    start = int(now) - RRD_DAYS * 86400
    rows: list[dict] = [
        {"time": start + i * RRD_STEP, "maxcpu": threads, "cpu": 0.2,
         "memtotal": ram_gib * GIB, "memused": 90 * GIB, "loadavg": 6.5,
         "netin": 2.5e6, "netout": 2.1e6, "roottotal": 96 * GIB, "rootused": 31 * GIB}
        for i in range(RRD_DAYS * SLOTS_A_DAY)
    ]
    rows.append({"time": int(now)})
    return rows


def _lv(name: str, gib: float, *, active: bool, data: float | None = None) -> str:
    attr = "Vwi-aotz--" if active else "Vwi---tz--"
    pct = f"{data:.2f}" if data is not None else ""
    return f"  {name:<24} pve  {attr} {gib:>8.2f}g data {'':<15} {pct}".rstrip()


def _report(node: str) -> str:
    """the two sections of `pvereport` clont reads, `# lvs` and `# zfs list`"""
    lvs = [
        (
            "  LV                       VG   Attr       LSize     Pool Origin          Data%  "
            "Meta%  Move Log Cpy%Sync Convert"
        ),
        (
            f"  data                     pve  twi-aotz-- {LOCAL_LVM_GIB:>8.2f}g"
            "                      41.20  2.10"
        ),
        "  root                     pve  -wi-ao----   96.00g",
        "  swap                     pve  -wi-ao----    8.00g",
    ]
    for guest in GUESTS:
        if guest.node != node:
            continue
        for i, (storage, gib) in enumerate(guest.disks):
            if storage == "local-lvm":
                name = _volid(guest, storage, i).split(":", 1)[1]
                # an active thin volume prints what it holds, an inactive one nothing
                lvs.append(_lv(name, gib, active=guest.on, data=55.0 if guest.on else None))
        if guest.unused and guest.unused[0] == "local-lvm":
            lvs.append(_lv(f"vm-{guest.vmid}-disk-{len(guest.disks)}", guest.unused[1],
                           active=False))
        if guest.snapshot and guest.vmstate is not None:
            # pve sizes a ram state at twice the ram plus 500 MiB, thin holds what was written
            lvs.append(_lv(f"vm-{guest.vmid}-state-{guest.snapshot[0]}", _state_gib(guest),
                           active=True, data=guest.vmstate))
    for name, (where, gib) in LEFTOVERS.items():
        if where == node:
            lvs.append(_lv(name, gib, active=False))
    return "\n".join([
        "==== general system info ====", "", "# hostname", node, "",
        "==== info about volumes ====", "", "# lvs", *lvs, "",
        "# zfs list", "no pools available", "",
        "# pvesm status", "Name Type Status Total Used Available %", "",
    ])


def _state_gib(guest: _Guest) -> float:
    return guest.ram_gib * 2 + 0.5


def _local_used(node: str) -> float:
    gib: float = sum(g for name, (where, g) in LEFTOVERS.items() if where == node)
    for guest in GUESTS:
        if guest.node == node:
            gib += sum(g for s, g in guest.disks if s == "local-lvm")
            if guest.unused and guest.unused[0] == "local-lvm":
                gib += guest.unused[1]
            if guest.snapshot and guest.vmstate is not None:
                gib += _state_gib(guest) * guest.vmstate / 100
    return gib


def _storage(sid: str, kind: str, content: str, total_gib: int, used_gib: float,
             shared: int = 0) -> dict:
    return {
        "storage": sid, "type": kind, "content": content, "shared": shared, "active": 1,
        "enabled": 1, "total": total_gib * GIB, "used": int(used_gib * GIB),
        "avail": int((total_gib - used_gib) * GIB), "used_fraction": used_gib / total_gib,
    }


def _subscription(nodeid: int, sockets: int, sub: tuple[str, int] | None, today: date) -> dict:
    if sub is None:
        return {"status": "notfound", "message": "There is no subscription key",
                "url": "https://www.proxmox.com/en/proxmox-virtual-environment/pricing"}
    level, due_in = sub
    return {
        "status": "active",
        "level": level,
        # a made-up key: the reader takes its socket count and level and drops the rest
        "key": f"pve{sockets}{level}-de{nodeid:08x}",
        "serverid": "DEMO0000000000000000000000000000",
        "productname": "Proxmox VE Standard Subscription 2 CPUs/year",
        "regdate": (today - timedelta(days=365 - due_in)).isoformat() + " 00:00:00",
        "nextduedate": (today + timedelta(days=due_in)).isoformat(),
        "checktime": int(time.time()) - 3600,
    }


def api(now: float | None = None) -> dict[str, Any]:
    """path -> the `data` member pve answers it with"""
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, UTC).date()
    data: dict[str, Any] = {}
    status: list[dict] = [{"type": "cluster", "id": "cluster", "name": CLUSTER,
                           "nodes": len(NODES), "quorate": 1, "version": 5}]
    nodes = []
    for i, (name, (sockets, cores, ram, sub)) in enumerate(NODES.items(), 1):
        threads = sockets * cores * 2
        status.append({"type": "node", "id": f"node/{name}", "name": name, "nodeid": i,
                       "online": 1, "local": int(i == 1), "ip": f"10.0.10.{10 + i}",
                       "level": sub[0] if sub else ""})
        nodes.append({"node": name, "status": "online", "type": "node", "id": f"node/{name}",
                      "cpu": 0.2, "maxcpu": threads, "mem": 90 * GIB, "maxmem": ram * GIB,
                      "uptime": 40 * 86400, "level": sub[0] if sub else ""})
        data[f"/nodes/{name}/status"] = {
            "cpuinfo": {"cores": sockets * cores, "sockets": sockets, "cpus": threads,
                        "model": "AMD EPYC 7313 16-Core Processor", "mhz": "3000.000",
                        "hvm": "1"},
            "memory": {"total": ram * GIB, "used": 90 * GIB, "free": (ram - 90) * GIB},
            "pveversion": "pve-manager/9.1.4/5ac30304265fbd8e",
            "kversion": "Linux 6.17.4-2-pve #1 SMP PREEMPT_DYNAMIC",
            "uptime": 40 * 86400,
        }
        data[f"/nodes/{name}/subscription"] = _subscription(i, sockets, sub, today)
        data[f"/nodes/{name}/rrddata"] = _node_rrd(threads, ram, now)
        data[f"/nodes/{name}/storage"] = [
            _storage("local", "dir", "iso,vztmpl,backup", 96, 31),
            _storage("local-lvm", "lvmthin", "images,rootdir", LOCAL_LVM_GIB,
                     _local_used(name) * 0.7),
            _storage("ceph", "rbd", "images,rootdir", CEPH_GIB, 3600, shared=1),
            # the pbs as pve mounts it: backups only, never a guest's disk
            _storage("pbs", "pbs", "backup", PBS_GIB[0], PBS_GIB[1], shared=1),
        ]
        # PVEAuditor: a content list holds isos and templates, never a guest volume
        for sid in ("local-lvm", "ceph"):
            data[f"/nodes/{name}/storage/{sid}/content"] = []
        data[f"/nodes/{name}/report"] = _report(name)
        data[f"/nodes/{name}/tasks"] = []
    data["/cluster/status"] = status
    data["/nodes"] = nodes
    data["/storage"] = [
        {"storage": "local", "type": "dir", "path": "/var/lib/vz", "content": "iso,vztmpl"},
        {"storage": "local-lvm", "type": "lvmthin", "vgname": "pve", "thinpool": "data",
         "content": "images,rootdir"},
        {"storage": "ceph", "type": "rbd", "pool": "rbd", "shared": 1, "krbd": 0,
         "content": "images,rootdir"},
        {"storage": "pbs", "type": "pbs", "server": PBS, "datastore": PBS_STORE,
         "username": "pve-backup@pbs!pve", "content": "backup"},
    ]
    data["/cluster/replication"] = []
    # a hyperconverged ceph, three copies: pve's rbd storage already reports what is
    # left after them, the pool list says so
    raw = CEPH_GIB * 3 * GIB / 0.95
    data["/nodes/pve-a/ceph/pool"] = [
        {"pool_name": "rbd", "pool": 2, "type": "replicated", "size": 3, "min_size": 2,
         "crush_rule": 0, "crush_rule_name": "replicated_rule", "bytes_used": 3600 * 3 * GIB,
         "percent_used": 0.3, "pg_num": 128, "pg_autoscale_mode": "on",
         "autoscale_status": {"pool_name": "rbd", "pool_id": 2, "raw_used_rate": 3,
                              "subtree_capacity": int(raw), "crush_root_id": -1,
                              "raw_used": 3600 * 3 * GIB, "logical_used": 3600 * GIB}},
    ]

    resources = []
    for guest in GUESTS:
        sockets, cores, _, _ = NODES[guest.node]
        maxcpu = guest.cores or math.ceil(guest.cpulimit or 0) or sockets * cores * 2
        cpu, ram = guest.usage or (0, 0)
        resources.append({
            "id": f"{guest.kind}/{guest.vmid}", "type": guest.kind, "vmid": guest.vmid,
            "name": guest.name, "node": guest.node,
            "status": "running" if guest.on else "stopped",
            "maxcpu": maxcpu, "maxmem": int(guest.ram_gib * GIB),
            "maxdisk": sum(g for _, g in guest.disks) * GIB,
            "cpu": cpu * (guest.cores or guest.cpulimit or maxcpu) / maxcpu if guest.on else 0,
            "mem": int(guest.ram_gib * GIB * ram) if guest.on else 0,
            "disk": 0, "template": int(guest.template), "tags": guest.tags,
            "uptime": 20 * 86400 if guest.on else 0,
        })
        base = f"/nodes/{guest.node}/{guest.kind}/{guest.vmid}"
        config = _config(guest, now)
        data[f"{base}/config"] = config
        data[f"{base}/pending"] = [{"key": k, "value": v} for k, v in config.items()]
        data[f"{base}/rrddata"] = _rrd(guest, maxcpu, now)
        if guest.snapshot:
            snap, age = guest.snapshot
            taken = int(now) - age * 86400
            data[f"{base}/snapshot"] = [
                {"name": snap, "snaptime": taken, "description": "before the 17 upgrade",
                 "vmstate": int(guest.vmstate is not None)},
                {"name": "current", "parent": snap, "running": 1,
                 "description": "You are here!", "digest": config["digest"]},
            ]
            data[f"{base}/snapshot/{snap}/config"] = {
                k: v for k, v in config.items() if k not in ("parent", "digest")
            } | {"snaptime": taken}
            if guest.vmstate is not None:
                data[f"{base}/snapshot/{snap}/config"]["vmstate"] = (
                    f"local-lvm:vm-{guest.vmid}-state-{snap}"
                )
    data["/cluster/resources"] = resources

    # PVEAuditor on / with propagate: the same audit privileges on every path asked
    audit = {"VM.Audit": 1, "Datastore.Audit": 1, "Sys.Audit": 1, "SDN.Audit": 1}
    paths = ["/", "/vms", "/storage/local", "/storage/local-lvm", "/storage/ceph",
             "/storage/pbs"]
    paths += [f"/vms/{g.vmid}" for g in GUESTS]
    paths += [f"/vms/{name.split('-')[1]}" for name in LEFTOVERS]
    paths.append(f"/vms/{GONE_BACKUP[0]}")
    data["/access/permissions"] = {p: dict(audit) for p in paths}
    return data


def _pbs_snapshot(when: float, gib: float, name: str, *, protected: bool = False) -> dict:
    size = int(gib * GIB)
    # a vm's disk is a fixed index, its size the whole image; pbs sums the files
    return {"backup-time": int(when), "size": size + 4096, "protected": protected,
            "comment": name, "owner": "pve-backup@pbs!pve", "verification": {"state": "ok"},
            "files": [{"filename": "drive-scsi0.img.fidx", "size": size, "crypt-mode": "none"},
                      {"filename": "index.json.blob", "size": 4096, "crypt-mode": "none"}]}


def pbs_api(now: float | None = None) -> dict[str, Any]:
    """path -> the `data` member pbs 4 answers it with, for a DatastoreAudit token"""
    now = time.time() if now is None else now
    nightly = datetime.fromtimestamp(now, UTC).replace(hour=1, minute=0, second=0,
                                                       microsecond=0).timestamp()
    if nightly > now:
        nightly -= 86400
    names = {g.vmid: g for g in GUESTS}
    snaps = []
    for vmid, gib in BACKED_UP.items():
        guest = names[vmid]
        for day in range(PBS_KEEP_DAYS):
            row = _pbs_snapshot(nightly - day * 86400, gib, guest.name,
                                protected=guest.snapshot is not None and day == PBS_KEEP_DAYS - 1)
            snaps.append({"backup-type": "ct" if guest.kind == "lxc" else "vm",
                          "backup-id": str(vmid)} | row)
    vmid, name, gib, count, newest = GONE_BACKUP
    for i in range(count):
        snaps.append({"backup-type": "vm", "backup-id": str(vmid)}
                     | _pbs_snapshot(nightly - (newest + 7 * i) * 86400, gib, name))
    total, used = (g * GIB for g in PBS_GIB)
    status = {"total": total, "used": used, "avail": total - used, "backend-type": "filesystem"}
    base = f"/admin/datastore/{PBS_STORE}"
    return {
        "/admin/datastore": [{"store": PBS_STORE, "comment": None, "backend-type": "filesystem",
                              "mount-status": "nonremovable"}],
        "/status/datastore-usage": [
            {"store": PBS_STORE, **status, "history-start": int(now) - 30 * 86400,
             "history-delta": 1800, "mount-status": "nonremovable",
             "estimated-full-date": int(now) + 400 * 86400}
        ],
        f"{base}/status": status,
        f"{base}/namespace": [{"ns": ""}],
        f"{base}/snapshots": snaps,
    }


class DemoPbs(PbsReader):
    """the real pbs reader, its one network call answered from `pbs_api()`"""

    def __init__(self, *args: Any, data: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._data = pbs_api() if data is None else data
        self.missed: list[str] = []

    def _fetch(self, request: urllib.request.Request) -> Any:
        url = urllib.parse.urlsplit(request.full_url)
        path = url.path.removeprefix("/api2/json")
        if request.get_method() != "GET" or path not in self._data:
            self.missed.append(f"{request.get_method()} {path}")
            raise urllib.error.HTTPError(request.full_url, 400, "not in the demo", {}, None)
        return {"data": json.loads(json.dumps(self._data[path]))}


class DemoSession(ProxmoxInventory):
    """the real reader, its one network call answered from `api()`"""

    def __init__(self, *args: Any, data: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._data = api() if data is None else data
        self.missed: list[str] = []

    def _fetch(self, request: urllib.request.Request) -> Any:
        url = urllib.parse.urlsplit(request.full_url)
        path = url.path.removeprefix("/api2/json")
        if request.get_method() != "GET" or path not in self._data:
            self.missed.append(f"{request.get_method()} {path}")
            raise urllib.error.HTTPError(request.full_url, 500, "not in the demo", {}, None)
        # a copy, so nothing the pass does to a reply leaks into the next one
        return {"data": json.loads(json.dumps(self._data[path]))}


def config() -> OnPremSite:
    """the site block a real `onprem:` entry would hold, with a secret nobody uses"""
    return OnPremSite(
        inventory=InventoryConfig(
            kind="proxmox", endpoint="pve.demo.invalid", username=TOKEN, password="demo"
        ),
        rate_card=CARD,
        backup=BackupConfig(endpoint=PBS, username="clont@pbs!ro", password="demo",
                            rate_card=PBS_CARD),
    )


class DemoProvider(OnPremProvider):
    """an on-prem site whose every session is the fake cluster above"""

    def __init__(self, alias: str, site_config: OnPremSite, **kwargs: Any) -> None:
        super().__init__(alias, site_config, **kwargs)
        self._data = api()
        # the daemon has run for weeks: the leftovers have sat unreferenced that long
        since = datetime.now(UTC) - timedelta(days=LEFTOVER_AGE_DAYS)
        for name, (node, _) in LEFTOVERS.items():
            self.volume_seen[f"storage/{node}/local-lvm:{name}"] = since

    def _pbs_reader(self, config: BackupConfig) -> DemoPbs:
        return DemoPbs(config.endpoint, config.username, config.secret(), port=config.port,
                       datastores=config.datastores)

    def _session(self) -> DemoSession:
        inv = self._config
        return DemoSession(inv.endpoint, inv.username, inv.secret(), port=inv.port,
                           tag_keys=inv.tag_keys, data=self._data)
