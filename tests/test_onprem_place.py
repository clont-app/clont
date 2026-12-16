"""vsphere place for alert routing: a vm's folder path and its cluster on every finding"""

from __future__ import annotations

from decimal import Decimal

from clont.finops.onprem.config import OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.waste import OnPremWasteCollector
from clont.providers.onprem.inventory import Pool, Vm, build_site, vm_place
from tests.test_onprem_waste import (
    CARD,
    CLUSTERS,
    DATASTORES,
    HOSTS,
    PERIOD,
    VMS,
    FakeProvider,
)

DATACENTERS = {"vim.Datacenter:datacenter-2": {"name": "DC0"}}
ANCESTRY = {
    "vim.Folder:group-v3": {"name": "vm", "parent": "vim.Datacenter:datacenter-2"},
    "vim.Folder:group-v20": {"name": "teams", "parent": "vim.Folder:group-v3"},
    "vim.Folder:group-v21": {"name": "payments", "parent": "vim.Folder:group-v20"},
    # a folder whose walk never reaches a datacenter
    "vim.Folder:group-v99": {"name": "lost", "parent": "vim.Folder:group-gone"},
}


def _vms(**parents):
    out = {key: dict(props) for key, props in VMS.items()}
    for vm, parent in parents.items():
        out[f"vim.VirtualMachine:{vm}"]["parent"] = parent
    return out


def _site(vms=None, clusters=None):
    return build_site(
        CLUSTERS if clusters is None else clusters,
        HOSTS,
        DATASTORES,
        vms or _vms(),
        ANCESTRY,
        DATACENTERS,
    )


def _by_uid(site):
    return {vm.uid: vm for vm in site.vms()}


def test_vm_gets_its_folder_path():
    site = _site(_vms(**{"vm-10": "vim.Folder:group-v3", "vm-11": "vim.Folder:group-v21"}))
    vms = _by_uid(site)
    assert vms["vim.VirtualMachine:vm-10"].folder == "/DC0/vm"
    assert vms["vim.VirtualMachine:vm-11"].folder == "/DC0/vm/teams/payments"


def test_folder_is_none_when_unknown():
    site = _site(_vms(**{"vm-10": "vim.Folder:group-v99"}))
    vms = _by_uid(site)
    assert vms["vim.VirtualMachine:vm-10"].folder is None
    # no parent read at all
    assert vms["vim.VirtualMachine:vm-11"].folder is None
    # no ancestry handed in
    plain = build_site(CLUSTERS, HOSTS, DATASTORES, _vms(**{"vm-10": "vim.Folder:group-v21"}))
    assert all(vm.folder is None for vm in plain.vms())


def _vm(folder):
    return Vm(uid="vm-1", name="a", host=None, powered_on=True, template=False, vcpu=1,
              ram_gib=Decimal(1), disk_gib=Decimal(1), committed_gib=Decimal(1), folder=folder)


def _pool(kind):
    return Pool(name="prod", kind=kind, datacenter="DC0", hosts=(), datastores=(), vms=())


def test_vm_place_drops_the_root_folder_and_standalone_hosts():
    assert vm_place(_vm("/DC0/vm/payments"), _pool("cluster")) == ("/DC0/vm/payments", "prod")
    assert vm_place(_vm("/DC0/vm"), _pool("cluster")) == ("prod",)
    assert vm_place(_vm("/DC0/vm/payments"), _pool("host")) == ("/DC0/vm/payments",)
    assert vm_place(_vm(None), None) == ()


def _advise(site):
    provider = FakeProvider(OnPremSite(**CARD), site)
    return OnPremWasteCollector(provider).recommendations(PERIOD)


def test_waste_findings_carry_place():
    ghost = {
        "name": "ghost",
        "parent": "vim.Folder:group-v21",
        "runtime.powerState": "poweredOff",
        "summary.storage.committed": 50 * 1024**3,
    }
    vms = _vms(**{"vm-11": "vim.Folder:group-v21"})
    vms["vim.VirtualMachine:vm-99"] = ghost
    recs = {r.kind: r for r in _advise(_site(vms))}
    # a vm finding: its folder and its cluster
    assert recs["stopped-vm"].resource.place == ("/DC0/vm/teams/payments", "prod")
    # a host finding: the cluster only
    assert recs["zombie-host"].resource.place == ("prod",)
    # an orphan vm is on no host, so in no cluster: its folder only
    assert recs["orphan-vm"].resource.place == ("/DC0/vm/teams/payments",)
    # site-wide: nothing
    assert recs["unaccounted-storage"].resource.place == ()


def test_cost_records_carry_place():
    site = _site(_vms(**{"vm-10": "vim.Folder:group-v21", "vm-11": "vim.Folder:group-v3"}))
    provider = FakeProvider(OnPremSite(**CARD, clusters={"prod": {}}), site)
    records = {
        r.resource.resource_id: r.resource.place
        for r in OnPremCostCollector(provider).collect(PERIOD)
        if r.service == "vm"
    }
    assert records["app-01"] == ("/DC0/vm/teams/payments", "prod")
    assert records["old-01"] == ("prod",)
