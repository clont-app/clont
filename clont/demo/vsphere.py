"""a made-up vcenter: two clusters, a san and an nfs share, some waste on each

built from the same property dicts the real pass reads, through `build_site`, so the
waste and cost passes see exactly what they would see from pyvmomi
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from clont.core.errors import ConfigError
from clont.finops.onprem.config import InventoryConfig, OnPremSite
from clont.providers.onprem.inventory import DatastoreFile, SiteInventory, build_site
from clont.providers.onprem.metrics import Usage
from clont.providers.onprem.provider import OnPremProvider

GIB = 1024**3
ALIAS = "vsphere-demo"
VCENTER_UUID = "00000000-demo-0000-0000-000000000000"

# how long the iron is written off, then what each cluster costs
CARD = {"lifetime_months": 48}
CLUSTER_CARDS = {
    "prod": {
        "hardware_capex": 360000, "licenses": 4000,
        "power_and_cooling": 1200, "rack_and_network": 600,
    },
    "dev": {
        "hardware_capex": 80000, "licenses": 1200,
        "power_and_cooling": 600, "rack_and_network": 600,
    },
}

CLUSTERS = {
    "prod": ["esx-01", "esx-02", "esx-03"],
    "dev": ["esx-dev-01", "esx-dev-02"],
}
# name -> cores, ram gib, powered on
HOSTS = {
    "esx-01": (32, 512, True),
    "esx-02": (32, 512, True),
    "esx-03": (32, 512, True),      # nothing runs here: zombie-host
    "esx-dev-01": (16, 256, True),
    "esx-dev-02": (16, 256, False),  # switched off, still in the cluster
}
# name -> capacity gib, the clusters that mount it
DATASTORES = {
    "san-01": (8000, ("prod",)),
    "dev-nfs": (3000, ("dev",)),
}


class _Vm:
    def __init__(
        self,
        name: str,
        host: str,
        ds: str,
        gib: int,
        vcpu: int,
        ram_gib: int,
        on: bool = True,
        usage: tuple[float, float] | None = None,  # p95 cpu %, ram %
        snapshot: tuple[str, int, int] | None = None,  # name, age days, delta gib
    ) -> None:
        self.name, self.host, self.ds, self.gib = name, host, ds, gib
        self.vcpu, self.ram_gib, self.on = vcpu, ram_gib, on
        self.usage, self.snapshot = usage, snapshot


VMS = [
    _Vm("web-01", "esx-01", "san-01", 80, 8, 32, usage=(31, 40)),
    _Vm("web-02", "esx-02", "san-01", 80, 8, 32, usage=(64, 78)),
    _Vm("db-01", "esx-01", "san-01", 900, 16, 128, usage=(72, 88),
        snapshot=("before-upgrade", 64, 210)),
    _Vm("reporting-01", "esx-02", "san-01", 250, 8, 64, usage=(2, 9)),
    _Vm("erp-legacy", "esx-01", "san-01", 600, 4, 16, on=False),
    _Vm("jenkins-old", "esx-02", "san-01", 300, 4, 8, on=False),
    _Vm("ci-runner-01", "esx-dev-01", "dev-nfs", 200, 8, 32, usage=(55, 62),
        snapshot=("pre-patch", 21, 45)),
    _Vm("test-sql", "esx-dev-01", "dev-nfs", 250, 4, 16, on=False),
]

# files on the datastores no vm points at: name -> datastore, gib, age days, has a vmx
LEFTOVERS = {
    "old-app-03": ("san-01", 400, 140, False),
    "migration-tmp": ("san-01", 120, 75, False),
    "sandbox-07": ("dev-nfs", 160, 200, True),
}


def _host_id(name: str) -> str:
    return f"vim.HostSystem:{name}"


def _ds_id(name: str) -> str:
    return f"vim.Datastore:{name}"


def _vm_id(name: str) -> str:
    return f"vim.VirtualMachine:{name}"


def _vm_props(vm: _Vm, now: datetime) -> dict:
    folder = f"[{vm.ds}] {vm.name}"
    files = [
        {"key": 0, "name": f"{folder}/{vm.name}.vmx", "type": "config", "size": 0},
        {"key": 1, "name": f"{folder}/{vm.name}.vmdk", "type": "diskDescriptor", "size": 0},
        {"key": 2, "name": f"{folder}/{vm.name}-flat.vmdk", "type": "diskExtent",
         "size": vm.gib * GIB},
    ]
    props: dict = {
        "name": vm.name,
        "runtime.host": _host_id(vm.host),
        "runtime.powerState": "poweredOn" if vm.on else "poweredOff",
        "config.hardware.numCPU": vm.vcpu,
        "config.hardware.memoryMB": vm.ram_gib * 1024,
        "config.files.vmPathName": f"{folder}/{vm.name}.vmx",
        "summary.storage.uncommitted": 0,
        "datastore": [_ds_id(vm.ds)],
    }
    delta = 0
    if vm.snapshot:
        snap, age, delta = vm.snapshot
        files += [
            {"key": 3, "name": f"{folder}/{vm.name}-000001.vmdk", "type": "diskDescriptor",
             "size": 0},
            {"key": 4, "name": f"{folder}/{vm.name}-000001-delta.vmdk", "type": "diskExtent",
             "size": delta * GIB},
        ]
        ref = f"vim.vm.Snapshot:{vm.name}-1"
        props["snapshot"] = {
            "rootSnapshotList": [
                {"snapshot": ref, "name": snap, "createTime": now - timedelta(days=age)}
            ]
        }
        # the snapshot froze the base disk, the vm writes to the delta since
        props["layoutEx.snapshot"] = [
            {"key": ref, "dataKey": -1, "disk": [{"key": 2000, "chain": [{"fileKey": [1, 2]}]}]}
        ]
        props["layoutEx.disk"] = [
            {"key": 2000, "chain": [{"fileKey": [1, 2]}, {"fileKey": [3, 4]}]}
        ]
    props["layoutEx.file"] = files
    props["summary.storage.committed"] = (vm.gib + delta) * GIB
    return props


def _usage(vm: _Vm) -> Usage:
    cpu, ram = vm.usage or (0, 0)
    return Usage(
        vcpu=Decimal(vm.vcpu) * Decimal(str(cpu)) / 100,
        ram_gib=Decimal(vm.ram_gib) * Decimal(str(ram)) / 100,
        cpu_pct=Decimal(str(cpu)),
        ram_pct=Decimal(str(ram)),
        samples=168,  # two weeks of 2-hour rollups
    )


def site(now: datetime | None = None) -> SiteInventory:
    """the browsed pass of the fake vcenter, usage and file list included"""
    now = now or datetime.now(UTC)
    old = now - timedelta(days=200)
    vms = {_vm_id(vm.name): _vm_props(vm, now) for vm in VMS}

    hosts = {}
    for name, (cores, ram, on) in HOSTS.items():
        cluster = next(c for c, members in CLUSTERS.items() if name in members)
        hosts[_host_id(name)] = {
            "name": name,
            "hardware.cpuInfo.numCpuCores": cores,
            "hardware.memorySize": ram * GIB,
            "runtime.powerState": "poweredOn" if on else "poweredOff",
            "config.product.version": "8.0.3",
            "datastore": [_ds_id(ds) for ds, (_, on_) in DATASTORES.items() if cluster in on_],
            "vm": [_vm_id(vm.name) for vm in VMS if vm.host == name],
        }
    clusters = {
        f"vim.ClusterComputeResource:{name}": {
            "name": name,
            "host": [_host_id(h) for h in members],
        }
        for name, members in CLUSTERS.items()
    }

    files: dict[str, list[DatastoreFile]] = {_ds_id(ds): [] for ds in DATASTORES}
    used: dict[str, int] = dict.fromkeys(DATASTORES, 0)
    for vm in VMS:
        for f in vms[_vm_id(vm.name)]["layoutEx.file"]:
            files[_ds_id(vm.ds)].append(
                DatastoreFile(_ds_id(vm.ds), f["name"], Decimal(f["size"]) / GIB, old)
            )
            used[vm.ds] += f["size"]
    for name, (ds, gib, age, vmx) in LEFTOVERS.items():
        when = now - timedelta(days=age)
        folder = f"[{ds}] {name}"
        rows = [(f"{folder}/{name}.vmdk", 0), (f"{folder}/{name}-flat.vmdk", gib)]
        if vmx:
            rows.append((f"{folder}/{name}.vmx", 0))
        for path, size in rows:
            files[_ds_id(ds)].append(DatastoreFile(_ds_id(ds), path, Decimal(size), when))
        used[ds] += gib * GIB

    datastores = {}
    for name, (capacity, mounted_by) in DATASTORES.items():
        # a little slack on top: logs, swap, what vmfs keeps for itself
        taken = used[name] + 6 * GIB
        datastores[_ds_id(name)] = {
            "name": name,
            "summary.capacity": capacity * GIB,
            "summary.freeSpace": capacity * GIB - taken,
            "summary.uncommitted": 0,
            "summary.type": "VMFS" if name.startswith("san") else "NFS",
            "host": [
                {"key": _host_id(h)} for c in mounted_by for h in CLUSTERS[c]
            ],
        }

    built = build_site(clusters, hosts, datastores, vms)
    built.files.update({uid: tuple(sorted(rows, key=lambda r: r.path))
                        for uid, rows in files.items()})
    built.usage.update({_vm_id(vm.name): _usage(vm) for vm in VMS if vm.on and vm.usage})
    return built


def config() -> OnPremSite:
    """the site block a real `onprem:` entry would hold, with a password nobody uses"""
    return OnPremSite(
        inventory=InventoryConfig(
            endpoint="vcenter.demo.invalid", username="clont-ro@vsphere.local", password="demo"
        ),
        rate_card=CARD,
        clusters={name: {"rate_card": card} for name, card in CLUSTER_CARDS.items()},
    )


class DemoProvider(OnPremProvider):
    """an on-prem site whose every pass is the fake vcenter above, no session ever opened"""

    def __init__(self, alias: str, site_config: OnPremSite, **kwargs) -> None:
        super().__init__(alias, site_config, **kwargs)
        self._fake = site()
        # the pass `site` works the cards out for
        self._last = (0.0, self._fake)

    def authenticate(self) -> None:
        self.account_id = VCENTER_UUID

    def inventory(self, *, refresh: bool = False) -> SiteInventory:
        return self._fake

    def browsed_inventory(self, *, layout_lag_minutes: float | None = None) -> SiteInventory:
        return self._fake

    def peer_inventory(self) -> SiteInventory:
        return self._fake

    def preflight(self) -> list[str]:
        return []

    def _session(self):
        # anything still reaching for a real vcenter is a demo bug, never a network call
        raise ConfigError("the demo site has no vcenter to talk to")
