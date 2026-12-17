"""`clont demo`: one real cycle over a moto account and a fake vcenter"""

from __future__ import annotations

import os
import socket
import sys
from collections import Counter

import pytest
import typer
from typer.testing import CliRunner

from clont.agent import bootstrap
from clont.cli.demo import demo
from clont.demo import MARK, scan, vsphere
from clont.providers.onprem.provider import OnPremProvider

pytest.importorskip("moto")


@pytest.fixture(scope="module")
def summary():
    return scan()


def _kinds(summary):
    # kinds don't overlap between the two sides, so one counter covers both
    return Counter({f.kind: f.count for f in summary.findings})


def test_aws_side_finds_the_seeded_waste(summary):
    kinds = _kinds(summary)
    assert kinds["unattached-ebs"] == 6
    assert kinds["orphaned-snapshot"] == 6
    assert kinds["unassociated-eip"] == 4
    assert kinds["idle-elb"] == 1


def test_vsphere_side_finds_the_seeded_waste(summary):
    kinds = _kinds(summary)
    assert kinds["stopped-vm"] == 3
    assert kinds["old-vm-snapshot"] == 2
    assert kinds["orphaned-vmdk"] == 2
    assert kinds["unregistered-vm"] == 1
    assert kinds["idle-vm"] == 1
    assert kinds["zombie-host"] == 1
    assert kinds["powered-off-host"] == 1


def test_both_accounts_are_named_and_money_is_found(summary):
    assert summary.accounts == ["aws-demo", "vsphere-demo"]
    assert summary.estimated_savings and summary.estimated_savings[0].amount > 0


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
    assert "aws-demo, vsphere-demo" in report
    assert "CLOUD WASTE REPORT" not in first + last


def test_cli_without_moto_says_how_to_get_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "moto", None)
    result = CliRunner().invoke(_app(), [])
    assert result.exit_code == 1
    assert "clont[demo]" in result.output
