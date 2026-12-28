"""proxmox first run from env, no yaml: CLONT_PVE_* -> one site on the proxmox default card.

no network: the session is the demo's canned cluster, the same replies a PVEAuditor token
gets from pve 9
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
from clont.demo import proxmox as demo
from clont.finops.onprem.config import (
    DEFAULT_HOST_CARD,
    DEFAULT_PVE_HOST_CARD,
    InventoryConfig,
    OnPremSite,
    RateCard,
)
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.rates import pool_monthly
from clont.providers.onprem import provider as provider_mod

SECRET = "5f0c6a4e-not-for-logs-8000-000000000000"
TOKEN = "clont@pve!ro"
DAY_SHARE = 24 / 730
PER_HOST = pool_monthly(RateCard(**DEFAULT_PVE_HOST_CARD).lines())


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("CLONT_CONFIG", str(tmp_path / "clont.yaml"))
    monkeypatch.setenv(cfg.PVE_HOST_ENV, "pve.example")
    monkeypatch.setenv(cfg.PVE_USER_ENV, TOKEN)
    monkeypatch.setenv(cfg.PVE_PASSWORD_ENV, SECRET)
    monkeypatch.setenv(cfg.AWS_CURRENT_CREDS_ENV, "0")
    for name in (cfg.PVE_INSECURE_ENV, cfg.PVE_CA_BUNDLE_ENV, cfg.VSPHERE_HOST_ENV):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def logins(monkeypatch):
    """every proxmox session the provider opens, with what it was handed"""
    seen: list[tuple] = []

    def fake(endpoint, user, password, **kwargs):
        seen.append((endpoint, user, password, kwargs))
        return demo.DemoSession(endpoint, user, password, **kwargs)

    monkeypatch.setattr(provider_mod, "ProxmoxInventory", fake)
    return seen


def test_no_yaml_and_env_set_gives_one_proxmox_site(env):
    config = cfg.load()
    assert list(config.onprem) == [cfg.ENV_PVE_ALIAS]
    site = config.onprem[cfg.ENV_PVE_ALIAS]
    assert site.default_card
    inv = site.inventory
    assert (inv.kind, inv.endpoint, inv.port, inv.username) == (
        "proxmox", "pve.example", 8006, TOKEN
    )
    assert inv.verify_ssl is True
    # the secret is pointed at, never copied in
    assert inv.password is None
    assert inv.password_env == cfg.PVE_PASSWORD_ENV
    assert inv.secret() == SECRET
    assert SECRET not in repr(config)
    assert SECRET not in config.model_dump_json()


def test_the_proxmox_default_card_has_no_licence_line(env):
    card = cfg.load().onprem[cfg.ENV_PVE_ALIAS].rate_card.lines()
    # pve itself is free, a subscription is read off the nodes
    assert "licenses" not in card
    assert set(card) == set(DEFAULT_HOST_CARD) - {"licenses"}
    assert card["hardware_capex"] == DEFAULT_HOST_CARD["hardware_capex"]


def test_a_vcenter_keeps_its_licence_line():
    site = OnPremSite.with_default_card(
        InventoryConfig(endpoint="vc", username="ro", password_env="X")
    )
    assert site.rate_card.lines()["licenses"] == DEFAULT_HOST_CARD["licenses"]


@pytest.mark.parametrize(
    ("value", "endpoint", "port"),
    [
        ("pve.example:18006", "pve.example", 18006),
        ("https://pve.example:8006/", "pve.example", 8006),
        ("192.168.10.31", "192.168.10.31", 8006),
        ("[fd00::31]:8006", "fd00::31", 8006),
        ("[fd00::31]", "fd00::31", 8006),
    ],
)
def test_the_host_may_carry_a_port(env, monkeypatch, value, endpoint, port):
    monkeypatch.setenv(cfg.PVE_HOST_ENV, value)
    inv = cfg.load().onprem[cfg.ENV_PVE_ALIAS].inventory
    assert (inv.endpoint, inv.port) == (endpoint, port)


@pytest.mark.parametrize("value", ["pve.example:http", "pve.example:0", "pve.example/ui"])
def test_a_bad_host_names_the_variable(env, monkeypatch, value):
    monkeypatch.setenv(cfg.PVE_HOST_ENV, value)
    with pytest.raises(ConfigError, match=cfg.PVE_HOST_ENV):
        cfg.load()


@pytest.mark.parametrize("missing", [cfg.PVE_USER_ENV, cfg.PVE_PASSWORD_ENV])
def test_a_half_set_env_names_what_is_missing(env, monkeypatch, missing):
    monkeypatch.delenv(missing)
    with pytest.raises(ConfigError, match=missing):
        cfg.load()


def test_insecure_and_ca_bundle_reach_the_inventory(env, monkeypatch):
    monkeypatch.setenv(cfg.PVE_INSECURE_ENV, "1")
    monkeypatch.setenv(cfg.PVE_CA_BUNDLE_ENV, "/etc/pve/pve-root-ca.pem")
    inv = cfg.load().onprem[cfg.ENV_PVE_ALIAS].inventory
    assert inv.verify_ssl is False
    assert inv.ca_bundle == "/etc/pve/pve-root-ca.pem"


def test_a_vcenter_and_a_proxmox_cluster_together(env, monkeypatch):
    monkeypatch.setenv(cfg.VSPHERE_HOST_ENV, "vc.example")
    monkeypatch.setenv(cfg.VSPHERE_USER_ENV, "ro@vsphere.local")
    monkeypatch.setenv(cfg.VSPHERE_PASSWORD_ENV, "vc-pass")
    config = cfg.load()
    assert list(config.onprem) == [cfg.ENV_SITE_ALIAS, cfg.ENV_PVE_ALIAS]
    assert config.onprem[cfg.ENV_SITE_ALIAS].inventory.kind == "vsphere"
    assert config.onprem[cfg.ENV_SITE_ALIAS].inventory.port == 443
    assert config.onprem[cfg.ENV_PVE_ALIAS].inventory.kind == "proxmox"


def test_yaml_onprem_wins_and_env_does_nothing(env, caplog):
    (env / "clont.yaml").write_text(
        "onprem:\n"
        "  lab:\n"
        "    rate_card: {hardware_amortization: 7300}\n"
        "    inventory: {kind: proxmox, endpoint: pve-1.lab, username: 'clont@pve!ro',\n"
        "                password_env: LAB_PVE_TOKEN}\n"
    )
    config = cfg.load()
    assert list(config.onprem) == ["lab"]
    assert not config.onprem["lab"].default_card
    # loud enough for a quiet scan, it's not the cluster that was asked for
    (said,) = [r for r in caplog.records if "friends ignored" in r.getMessage()]
    assert said.levelno == logging.WARNING and "CLONT_PVE_HOST" in said.getMessage()


def test_no_env_means_no_site(env, monkeypatch):
    monkeypatch.delenv(cfg.PVE_HOST_ENV)
    assert cfg.load().onprem == {}


def test_load_warns_about_default_prices_without_the_secret(env, caplog):
    with caplog.at_level(logging.INFO):
        cfg.load()
    assert "onprem.proxmox" in caplog.text
    assert "default rate card" in caplog.text
    assert SECRET not in caplog.text


def test_collector_bills_the_pool_at_nodes_times_the_default(env, logins):
    site = cfg.load().onprem[cfg.ENV_PVE_ALIAS]
    provider = provider_mod.OnPremProvider(cfg.ENV_PVE_ALIAS, site)
    provider.authenticate()
    day = date(2026, 12, 1)
    records = OnPremCostCollector(provider).collect(Period(start=day, end=day))
    total = sum(r.cost.amount for r in records)
    nodes = len(demo.NODES)
    assert float(total) == pytest.approx(float(nodes * PER_HOST) * DAY_SHARE, abs=0.02)
    # the secret went to the session and nowhere else
    endpoint, user, password, kwargs = logins[0]
    assert (endpoint, user, password) == ("pve.example", TOKEN, SECRET)
    assert (kwargs["port"], kwargs["verify_ssl"]) == (8006, True)


def test_run_once_summary_with_only_env(env, logins):
    result = CliRunner().invoke(app, ["run", "--once", "--summary", "-"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "proxmox (default rate-card prices, not your real costs)" in out
    assert "note: proxmox priced with default rate-card prices" in out
    assert "recommendations=0" not in out
    assert SECRET not in out
    assert logins, "never logged in to the cluster"
    # it says how to get real numbers, and leaves no file of comments behind
    assert "docs/setup-proxmox.md#3-write-the-rate-card" in out
    assert not (env / "clont.yaml").exists()


def _logged(caplog):
    return [r for r in caplog.records if r.name.startswith("clont")]


def test_a_scan_says_what_matters_and_not_how_it_went(env, logins, caplog):
    result = CliRunner().invoke(app, ["run", "--summary", "-"])
    assert result.exit_code == 0, result.output
    said = _logged(caplog)
    assert [r for r in said if r.levelno < logging.WARNING] == []
    # aws was never asked for, so it has nothing to say
    assert "cloudwatch" not in caplog.text.lower()

    caplog.clear()
    result = CliRunner().invoke(app, ["run", "--summary", "-", "-v"])
    assert result.exit_code == 0, result.output
    assert [r for r in _logged(caplog) if r.levelno == logging.INFO]


def test_a_site_that_was_not_read_is_not_listed_as_scanned(env, logins, tmp_path, monkeypatch):
    monkeypatch.setenv(cfg.VSPHERE_HOST_ENV, "vc.example")
    monkeypatch.setenv(cfg.VSPHERE_USER_ENV, "u")
    monkeypatch.setenv(cfg.VSPHERE_PASSWORD_ENV, "p")

    def refuse(*args, **kwargs):
        raise OSError("no route to host")

    monkeypatch.setattr(provider_mod, "VsphereInventory", refuse)
    out = tmp_path / "report.txt"
    result = CliRunner().invoke(app, ["run", "--summary", str(out)])
    assert result.exit_code == 0, result.output
    text = out.read_text()
    assert "vcenter (login failed, not scanned)" in text
    assert "proxmox (default rate-card prices" in text
    # nothing of it was priced, so no note on its prices
    assert "note: proxmox priced with" in result.output


def test_the_report_of_a_proxmox_scan_has_no_cloud_words(env, logins, tmp_path):
    out = tmp_path / "report.txt"
    result = CliRunner().invoke(app, ["run", "--summary", str(out)])
    assert result.exit_code == 0, result.output
    text = out.read_text()
    assert " WASTE REPORT" in text and "CLOUD WASTE" not in text
    assert "on-demand list prices" not in text and "us-east-1" not in text
    assert "priced off the site's rate card" in text


def test_the_report_has_every_guest_with_its_month(env, logins, tmp_path):
    out = tmp_path / "report.txt"
    result = CliRunner().invoke(app, ["run", "--summary", str(out)])
    assert result.exit_code == 0, result.output
    text = out.read_text()
    part = text.split("WHAT EACH VM AND CONTAINER COSTS A MONTH")[1].split("TOP SPEND")[0]
    for guest in demo.GUESTS:
        assert f" {guest.vmid} " in part and guest.name in part


def test_report_names_the_proxmox_findings(env, logins, tmp_path):
    out = tmp_path / "report.txt"
    result = CliRunner().invoke(app, ["run", "--once", "--summary", str(out)])
    assert result.exit_code == 0, result.output
    report = out.read_text()
    assert "proxmox (default rate-card prices, not your real costs)" in report
    for kind in ("subscription-mixed", "idle-vm", "stopped-vm", "unused-disk"):
        assert kind in report
    # a one-shot run has seen no volume unreferenced for a week yet
    assert "orphan-volume" not in report
    assert SECRET not in report
