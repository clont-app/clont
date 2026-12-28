"""vcenter first run from env, no yaml: CLONT_VSPHERE_* -> one site on the default card.

No network: the vcenter session is a fake handing back a built inventory, the same shape
the onprem cost tests use.
"""

from __future__ import annotations

import logging
from datetime import date

import pytest
from typer.testing import CliRunner

from clont.cli.app import app
from clont.core import config as cfg
from clont.core.errors import ConfigError
from clont.core.models import Period
from clont.finops.onprem.config import DEFAULT_HOST_CARD, OnPremSite, RateCard
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.rates import pool_monthly
from clont.providers.onprem import provider as provider_mod
from clont.providers.onprem.inventory import build_site

GIB = 1024**3
PASSWORD = "hunter2-not-for-logs"
DAY_SHARE = 24 / 730
PER_HOST = pool_monthly(RateCard(**DEFAULT_HOST_CARD).lines())

DATACENTERS = {"vim.Datacenter:datacenter-2": {"name": "DC0"}}
ANCESTRY = {"vim.Folder:group-h4": {"name": "host", "parent": "vim.Datacenter:datacenter-2"}}
CLUSTERS = {
    "vim.ClusterComputeResource:domain-c7": {
        "name": "prod",
        "parent": "vim.Folder:group-h4",
        "host": ["vim.HostSystem:host-1", "vim.HostSystem:host-2"],
    }
}


def _host(name: str) -> dict:
    return {
        "name": name,
        "parent": "vim.ClusterComputeResource:domain-c7",
        "hardware.cpuInfo.numCpuCores": 8,
        "hardware.cpuInfo.numCpuThreads": 16,
        "hardware.memorySize": 64 * GIB,
        "runtime.powerState": "poweredOn",
        "datastore": ["vim.Datastore:ds-1"],
        "vm": ["vim.VirtualMachine:vm-10"] if name == "esx-01" else [],
    }


HOSTS = {"vim.HostSystem:host-1": _host("esx-01"), "vim.HostSystem:host-2": _host("esx-02")}
DATASTORES = {
    "vim.Datastore:ds-1": {
        "name": "san-01",
        "summary.capacity": 1000 * GIB,
        "summary.freeSpace": 500 * GIB,
        "summary.uncommitted": 0,
    }
}
VMS = {
    "vim.VirtualMachine:vm-10": {
        "name": "app-01",
        "runtime.host": "vim.HostSystem:host-1",
        "runtime.powerState": "poweredOn",
        "config.hardware.numCPU": 4,
        "config.hardware.memoryMB": 8192,
        "summary.storage.committed": 60 * GIB,
        "summary.storage.uncommitted": 0,
    }
}


def inventory():
    return build_site(CLUSTERS, HOSTS, DATASTORES, VMS, ANCESTRY, DATACENTERS)


class FakeSession:
    """a vcenter login that answers with a fixed pass"""

    instance_uuid = "uuid-1"
    browse_denied: list[str] = []
    clones_failed = False
    cns_failed = False

    def __init__(self, logins: list[tuple]) -> None:
        self._logins = logins

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def write_grants(self):
        return []

    def browse_grants(self):
        return {}

    def site(self, **_kwargs):
        return inventory()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("CLONT_CONFIG", str(tmp_path / "clont.yaml"))
    monkeypatch.setenv(cfg.VSPHERE_HOST_ENV, "vc.example")
    monkeypatch.setenv(cfg.VSPHERE_USER_ENV, "ro@vsphere.local")
    monkeypatch.setenv(cfg.VSPHERE_PASSWORD_ENV, PASSWORD)
    for name in (cfg.VSPHERE_INSECURE_ENV, cfg.VSPHERE_CA_BUNDLE_ENV):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def logins(monkeypatch):
    """every VsphereInventory the provider would build, with what it was handed"""
    seen: list[tuple] = []

    def fake(endpoint, username, password, **kwargs):
        seen.append((endpoint, username, password, kwargs))
        return FakeSession(seen)

    monkeypatch.setattr(provider_mod, "VsphereInventory", fake)
    return seen


def test_no_yaml_and_env_set_gives_one_default_site(env):
    cfg.ensure()
    config = cfg.load()
    assert list(config.onprem) == [cfg.ENV_SITE_ALIAS]
    site = config.onprem[cfg.ENV_SITE_ALIAS]
    assert site.default_card
    assert site.inventory.endpoint == "vc.example"
    assert site.inventory.username == "ro@vsphere.local"
    assert site.inventory.verify_ssl is True
    # the password is pointed at, never copied in
    assert site.inventory.password is None
    assert site.inventory.password_env == cfg.VSPHERE_PASSWORD_ENV
    assert site.inventory.secret() == PASSWORD
    assert PASSWORD not in repr(config)
    assert PASSWORD not in config.model_dump_json()


def test_no_env_means_no_site(env, monkeypatch):
    monkeypatch.delenv(cfg.VSPHERE_HOST_ENV)
    assert cfg.load().onprem == {}


def test_yaml_onprem_wins_and_env_does_nothing(env):
    (env / "clont.yaml").write_text(
        "onprem:\n"
        "  dc1:\n"
        "    rate_card: {hardware_amortization: 7300}\n"
        "    inventory: {endpoint: vc1.dc1, username: clont-ro, password_env: VC1_PW}\n"
    )
    config = cfg.load()
    assert list(config.onprem) == ["dc1"]
    assert not config.onprem["dc1"].default_card
    assert config.onprem["dc1"].inventory.endpoint == "vc1.dc1"


def test_yaml_without_onprem_still_takes_the_env_site(env):
    (env / "clont.yaml").write_text("interval_seconds: 60\n")
    config = cfg.load()
    assert config.interval_seconds == 60
    assert list(config.onprem) == [cfg.ENV_SITE_ALIAS]


@pytest.mark.parametrize("missing", [cfg.VSPHERE_USER_ENV, cfg.VSPHERE_PASSWORD_ENV])
def test_a_half_set_env_names_what_is_missing(env, monkeypatch, missing):
    monkeypatch.delenv(missing)
    with pytest.raises(ConfigError, match=missing):
        cfg.load()


def test_insecure_and_ca_bundle_reach_the_inventory(env, monkeypatch):
    monkeypatch.setenv(cfg.VSPHERE_INSECURE_ENV, "true")
    monkeypatch.setenv(cfg.VSPHERE_CA_BUNDLE_ENV, "/etc/ssl/vc.pem")
    inv = cfg.load().onprem[cfg.ENV_SITE_ALIAS].inventory
    assert inv.verify_ssl is False
    assert inv.ca_bundle == "/etc/ssl/vc.pem"


def test_load_warns_about_default_prices_without_the_password(env, caplog):
    with caplog.at_level(logging.INFO):
        cfg.load()
    text = caplog.text
    assert "default rate card" in text
    assert PASSWORD not in text


def test_default_card_scales_with_the_hosts_in_each_pool():
    site = OnPremSite.with_default_card(
        cfg.InventoryConfig(endpoint="vc", username="ro", password_env="X")
    )
    sized = site.sized({"DC0/prod": 2, "DC0/lab": 1, "DC0/empty": 0})
    assert pool_monthly(sized.card_for("DC0/prod", "prod")["rate_card"]) == 2 * PER_HOST
    assert pool_monthly(sized.card_for("DC0/lab", "lab")["rate_card"]) == PER_HOST
    # capex scales, the lifetime it is spread over does not
    card = sized.card_for("DC0/prod", "prod")["rate_card"]
    assert card["lifetime_months"] == DEFAULT_HOST_CARD["lifetime_months"]
    assert card["hardware_capex"] == 2 * DEFAULT_HOST_CARD["hardware_capex"]
    assert sized.default_card


def test_a_yaml_site_is_never_resized():
    site = OnPremSite(rate_card={"hardware_amortization": 7300})
    assert site.sized({"DC0/prod": 5}) is site
    assert not site.default_card


def test_collector_bills_the_pool_at_hosts_times_the_default(env, logins):
    site = cfg.load().onprem[cfg.ENV_SITE_ALIAS]
    provider = provider_mod.OnPremProvider(cfg.ENV_SITE_ALIAS, site)
    provider.authenticate()
    day = date(2026, 12, 1)
    records = OnPremCostCollector(provider).collect(Period(start=day, end=day))
    total = sum(r.cost.amount for r in records)
    assert float(total) == pytest.approx(float(2 * PER_HOST) * DAY_SHARE, abs=0.02)
    # the password went to the session and nowhere else
    endpoint, user, password, kwargs = logins[0]
    assert (endpoint, user, password) == ("vc.example", "ro@vsphere.local", PASSWORD)
    assert kwargs["verify_ssl"] is True


def test_run_once_summary_with_only_env(env, logins):
    runner = CliRunner()
    result = runner.invoke(app, ["run", "--once", "--summary", "-"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "vcenter (default rate-card prices, not your real costs)" in out
    assert "note: vcenter priced with default rate-card prices" in out
    assert PASSWORD not in out
    assert logins, "never logged in to the vcenter"
    # first run still leaves a starter yaml behind, with no onprem in it
    assert "onprem:\n" not in (env / "clont.yaml").read_text()


def test_report_rendering_carries_the_default_note(env, logins, tmp_path):
    out = tmp_path / "report.txt"
    result = CliRunner().invoke(app, ["run", "--summary", str(out)])
    assert result.exit_code == 0, result.output
    report = out.read_text()
    assert "vcenter (default rate-card prices, not your real costs)" in report
    assert PASSWORD not in report
