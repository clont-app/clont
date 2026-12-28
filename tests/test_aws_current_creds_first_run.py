"""aws first run with no yaml: the shell's own creds, no role, no trust policy.

moto stands in for aws, so there is no network and no real account.
"""

from __future__ import annotations

from datetime import UTC, datetime

import boto3
import pytest
from moto import mock_aws
from typer.testing import CliRunner

from clont.agent import bootstrap
from clont.cli.app import app
from clont.core import config as cfg
from clont.core.errors import AuthError
from clont.api.uplink import Batch
from clont.providers.aws.provider import AWSProvider
from clont.reporting.summary import render_report, render_text, summarize


@pytest.fixture
def creds(monkeypatch, tmp_path):
    monkeypatch.setenv("CLONT_CONFIG", str(tmp_path / "clont.yaml"))
    monkeypatch.delenv(cfg.AWS_CURRENT_CREDS_ENV, raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    return tmp_path


def test_no_creds_no_account(monkeypatch, tmp_path):
    monkeypatch.delenv(cfg.AWS_CURRENT_CREDS_ENV, raising=False)
    monkeypatch.setattr("botocore.session.Session.get_credentials", lambda self: None)
    assert cfg.aws_from_env() is None


def test_opt_out(creds, monkeypatch):
    monkeypatch.setenv(cfg.AWS_CURRENT_CREDS_ENV, "off")
    assert cfg.aws_from_env() is None


def test_empty_yaml_gets_one_env_account(creds, monkeypatch):
    monkeypatch.setenv(cfg.AWS_REGIONS_ENV, "eu-west-1, us-east-1")
    config = cfg.load()
    assert list(config.aws) == [cfg.ENV_AWS_ALIAS]
    aws = config.aws[cfg.ENV_AWS_ALIAS]
    assert aws.role_arn is None
    assert aws.from_env
    assert aws.regions == ["eu-west-1", "us-east-1"]


def test_configured_yaml_never_grows_an_account(creds):
    (creds / "clont.yaml").write_text(
        "aws:\n  prod:\n    role_arn: arn:aws:iam::111111111111:role/clont-readonly\n"
    )
    assert list(cfg.load().aws) == ["prod"]


def test_onprem_only_yaml_stays_onprem_only(creds):
    (creds / "clont.yaml").write_text("onprem:\n  dc1:\n    rate_card: {power_and_cooling: 100}\n")
    assert cfg.load().aws == {}


def test_yaml_account_without_role_is_not_from_env():
    aws = cfg.AWSConfig()
    assert aws.role_arn is None
    assert not aws.from_env


@mock_aws
def test_provider_uses_current_creds_without_assume_role(creds):
    provider = AWSProvider("aws", cfg.AWSConfig(regions=["us-east-1"]))
    provider.authenticate()
    assert provider.current_creds
    assert provider.account_id == "123456789012"


def test_dead_env_account_is_not_fatal(creds, monkeypatch):
    def boom(self):
        raise RuntimeError("expired token")

    monkeypatch.setattr(AWSProvider, "authenticate", boom)
    config = cfg.load()
    assert config.aws[cfg.ENV_AWS_ALIAS].from_env
    agent = bootstrap.build_agent(config)
    assert agent.providers == []


def test_dead_yaml_account_is_still_fatal(monkeypatch):
    def boom(self):
        raise RuntimeError("no trust")

    monkeypatch.setattr(AWSProvider, "authenticate", boom)
    config = cfg.Config(aws={"prod": {"role_arn": "arn:aws:iam::111111111111:role/x"}})
    with pytest.raises(AuthError, match="no configured accounts"):
        bootstrap.build_agent(config)


@mock_aws
def test_denied_checks_are_kept_on_the_provider(creds, monkeypatch):
    monkeypatch.setattr(AWSProvider, "preflight", lambda self: ["ec2:DescribeImages"])
    provider = bootstrap._authenticate("aws", cfg.AWSConfig(regions=["us-east-1"]))
    assert provider is not None
    assert provider.denied == ["ec2:DescribeImages"]


@mock_aws
def test_role_accounts_skip_the_extra_preflight(creds, monkeypatch):
    called = []
    monkeypatch.setattr(AWSProvider, "preflight", lambda self: called.append(1) or [])
    iam = boto3.client("iam")
    role = iam.create_role(RoleName="ro", AssumeRolePolicyDocument="{}")["Role"]["Arn"]
    assert bootstrap._authenticate("prod", cfg.AWSConfig(role_arn=role)) is not None
    assert called == []


def test_summary_names_the_skipped_checks():
    report = summarize(
        Batch(),
        accounts=["aws (current aws credentials, no role)"],
        generated_at=datetime(2026, 12, 18, tzinfo=UTC),
        permission_gaps={"aws": ["ec2:DescribeImages", "savingsplans:DescribeSavingsPlans"]},
    )
    text = render_text(report)
    assert "note: aws lacks permission, these checks were skipped:" in text
    assert "  savingsplans:DescribeSavingsPlans" in text
    shared = render_report(report)
    assert "aws: no permission for 2 check(s), skipped:" in shared
    assert "current aws credentials, no role" in shared


@mock_aws
def test_fresh_install_run_once_gives_a_result(creds, monkeypatch):
    monkeypatch.setenv(cfg.AWS_REGIONS_ENV, "us-east-1")
    boto3.client("ec2", region_name="us-east-1").create_volume(AvailabilityZone="us-east-1a", Size=8)
    result = CliRunner().invoke(app, ["run", "--once", "--summary", "-"])
    assert result.exit_code == 0, result.output
    assert "accounts:   aws (current aws credentials, no role)" in result.output
    assert "accounts:   none" not in result.output


def test_dead_env_login_is_not_a_clean_scan(creds, monkeypatch):
    def boom(self):
        raise RuntimeError("expired token")

    monkeypatch.setattr(AWSProvider, "authenticate", boom)
    result = CliRunner().invoke(app, ["run", "--once", "--summary", "-"])
    assert result.exit_code == 0, result.output
    assert "aws (login failed, not scanned)" in result.output
    assert "current aws credentials, no role" not in result.output
