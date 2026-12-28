"""`clont demo`: one real cycle over a moto account, a fake vcenter and a fake pve cluster"""

from __future__ import annotations

import os
import socket
import sys
import types
from collections import Counter
from datetime import date

import pytest
import typer
from typer.testing import CliRunner

from clont.agent import bootstrap
from clont.cli.demo import demo
from clont.core.models import Period
from clont.demo import MARK, proxmox, scan, vsphere
from clont.finops.base import FinOpsTuning
from clont.finops.onprem.waste import OnPremWasteCollector
from clont.providers.onprem.provider import OnPremProvider
from clont.reporting.summary import SummaryFormat, render, to_jsonable

pytest.importorskip("moto")


@pytest.fixture(scope="module")
def summary():
    return scan()


def _kinds(summary):
    # a vm kind counts both hypervisors, the per-side tests below tell them apart
    return Counter({f.kind: f.count for f in summary.findings})


def test_aws_side_finds_the_seeded_waste(summary):
    kinds = _kinds(summary)
    assert kinds["unattached-ebs"] == 6
    assert kinds["orphaned-snapshot"] == 6
    assert kinds["unassociated-eip"] == 4
    assert kinds["idle-elb"] == 1


def test_both_hypervisors_find_the_seeded_waste(summary):
    kinds = _kinds(summary)
    # vsphere 3 + proxmox 1, and so on
    assert kinds["stopped-vm"] == 4
    assert kinds["old-vm-snapshot"] == 3
    assert kinds["idle-vm"] == 2
    assert kinds["orphaned-vmdk"] == 2
    assert kinds["unregistered-vm"] == 1
    assert kinds["zombie-host"] == 1
    assert kinds["powered-off-host"] == 1


def test_proxmox_side_finds_the_seeded_waste(summary):
    kinds = _kinds(summary)
    for kind in ("orphan-volume", "stray-volume", "unused-disk", "template-disk",
                 "subscription-mixed", "subscription-renewal"):
        assert kinds[kind] == 1, kind


def test_every_account_is_named_and_money_is_found(summary):
    assert summary.accounts == ["aws-demo", "vsphere-demo", "proxmox-demo"]
    assert summary.estimated_savings and summary.estimated_savings[0].amount > 0


@pytest.fixture
def pve():
    provider = proxmox.DemoProvider(proxmox.ALIAS, proxmox.config())
    provider.authenticate()
    return provider


def test_the_fake_cluster_is_read_by_the_real_reader(pve):
    with pve._session() as session:
        site = session.site(usage_window_days=14, browse=True)
    # every path the reader asks has a canned reply, and it only ever reads
    assert session.missed == []
    assert {method for method, _ in session.calls} == {"GET"}
    [pool] = site.pools
    assert (pool.key, len(pool.hosts)) == (proxmox.CLUSTER, len(proxmox.NODES))
    assert {h.subscription.status for h in pool.hosts} == {"active", "notfound"}
    vms = {vm.name: vm for vm in site.vms()}
    assert vms["ct-cache"].cpu_unbounded and vms["ct-batch"].cpu_limit == 2
    # two weeks of rrd, so every running guest is measured
    assert {vm.uid for vm in site.vms() if vm.running} == set(site.usage)
    assert "storage/ceph" in site.volumes.unlisted


def test_the_waste_pass_names_each_seeded_guest(pve):
    recs = OnPremWasteCollector(pve, FinOpsTuning()).recommendations(
        Period(start=date(2026, 12, 1), end=date(2026, 12, 2))
    )
    found = {(r.kind, r.resource.resource_id) for r in recs}
    assert {
        ("idle-vm", "reporting-01"),
        ("stopped-vm", "erp-legacy"),
        ("rightsize-vm", "build-01"),
        ("template-disk", "tmpl-debian-13"),
        ("unused-disk", "web-02:unused0"),
        ("orphan-volume", "pve-c/local-lvm:vm-160-disk-0"),
        ("stray-volume", "pve-c/local-lvm:vm-130-disk-1"),
        ("subscription-mixed", proxmox.CLUSTER),
        ("subscription-renewal", "pve-a"),
    } <= found
    # the lxc with no core limit is billed on the cores it used: only its ram moves
    [cache] = [r for r in recs if r.resource.resource_id == "ct-cache"]
    assert cache.kind == "rightsize-vm"
    assert "on 16 GiB (no core limit)" in cache.summary


def test_the_subscription_key_never_reaches_the_report(summary):
    out = render(summary, SummaryFormat.REPORT) + str(to_jsonable(summary))
    assert "pve2s-" not in out
    assert "DEMO0000" not in out


def test_the_demo_leaves_the_process_as_it_found_it(monkeypatch, tmp_path):
    # a real-looking config and creds: the demo must neither read nor touch them
    cfg = tmp_path / "clont.yaml"
    cfg.write_text("this is not yaml clont could load: [")
    monkeypatch.setenv("CLONT_CONFIG", str(cfg))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAREALLOOKING")
    monkeypatch.setenv("AWS_PROFILE", "prod")
    env = dict(os.environ)
    connect = socket.socket.connect

    scan()

    assert dict(os.environ) == env
    assert socket.socket.connect is connect
    assert socket.getaddrinfo is not None and socket.getaddrinfo.__name__ == "getaddrinfo"
    assert bootstrap.OnPremProvider is OnPremProvider
    assert cfg.read_text() == "this is not yaml clont could load: ["


def test_the_fake_site_never_opens_a_session():
    provider = vsphere.DemoProvider(vsphere.ALIAS, vsphere.config())
    provider.authenticate()
    assert provider.account_id == vsphere.VCENTER_UUID
    assert {p.name for p in provider.inventory().pools} == {"prod", "dev"}
    with pytest.raises(Exception, match="no vcenter"):
        provider.client("inventory")


def _app() -> typer.Typer:
    app = typer.Typer()
    app.command()(demo)
    return app


def test_cli_prints_the_report_between_two_marks():
    result = CliRunner().invoke(_app(), [])
    assert result.exit_code == 0, result.output
    out = result.stdout
    assert out.count(MARK) == 2
    first, report, last = out.split(MARK)
    assert "CLOUD WASTE REPORT" in report
    assert "aws-demo, vsphere-demo, proxmox-demo" in report
    assert "CLOUD WASTE REPORT" not in first + last


@pytest.mark.parametrize("moto", [None, types.ModuleType("moto")], ids=["none", "too old"])
def test_without_moto_the_demo_is_the_two_hypervisors(monkeypatch, moto):
    # the docker image, and a plain `pip install clont`
    monkeypatch.setitem(sys.modules, "moto", moto)
    result = CliRunner().invoke(_app(), [])
    assert result.exit_code == 0, result.output
    assert "clont[demo]" in result.stderr
    out = result.stdout
    assert "across 2 account(s): vsphere-demo, proxmox-demo" in out
    assert "aws" not in out.lower()
    # no cloud in it, so no cloud words around it
    assert " WASTE REPORT" in out and "CLOUD" not in out
    assert "on-demand" not in out and "us-east-1" not in out
    assert "rate card" in out
    # the only thing it couldn't do is aws
    assert "collector(s) failed" not in out


def test_every_guest_has_its_month_in_the_report(summary, pve):
    text = render(summary, SummaryFormat.REPORT)
    part = text.split("WHAT EACH VM AND CONTAINER COSTS A MONTH")[1].split("TOP SPEND")[0]
    for vm in pve.inventory().vms():
        assert vm.name in part
    assert "free capacity" in part and "all together" in part
