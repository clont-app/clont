"""debug logs keep sdk creds out, estimates stay off the spend digest, --version."""

from __future__ import annotations

import logging
from datetime import date

from typer.testing import CliRunner

from clont import __version__
from clont.agent import runner as runner_mod
from clont.agent.runner import Agent
from clont.api.uplink import Batch
from clont.cli.app import app
from clont.core.logging import set_level
from clont.core.models import Money, Period
from clont.finops.models import CostRecord


def test_debug_does_not_open_sdk_loggers():
    try:
        set_level(logging.DEBUG)
        assert logging.getLogger().level == logging.DEBUG
        for name in ("botocore", "boto3", "urllib3"):
            assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)
        set_level(logging.WARNING)
        assert not logging.getLogger("botocore").isEnabledFor(logging.INFO)
    finally:
        set_level(logging.INFO)


def _rec(service: str) -> CostRecord:
    day = date(2026, 11, 29)
    return CostRecord("aws", service, Period(day, day), Money(1, "USD"), alias="a")


class _Est:
    estimate = True

    def __init__(self, provider, tuning=None):
        pass

    def collect(self, period):
        return [_rec("public_ipv4")]

    def recommendations(self, period):
        return []


class _Billed(_Est):
    estimate = False

    def collect(self, period):
        return [_rec("ec2")]


def _run(monkeypatch, classes):
    monkeypatch.setattr(runner_mod.registry, "collectors_for", lambda d, c: classes)
    agent = Agent([], [])
    batch = Batch()
    provider = type("P", (), {"alias": "a", "cloud": "aws"})()
    agent._finops_collect(provider, agent._period(), batch, force=True)
    return batch


def test_estimate_alone_gives_no_digest_or_forecast(monkeypatch):
    batch = _run(monkeypatch, [_Est])
    assert len(batch.costs) == 1  # still in the report and the uplink
    keys = {e.key for e in batch.events}
    assert not any(k.startswith(("finops:spend:digest", "finops:spend:forecast")) for k in keys)


def test_billed_spend_still_digests(monkeypatch):
    batch = _run(monkeypatch, [_Billed, _Est])
    digests = [e for e in batch.events if e.key == "finops:spend:digest:a"]
    assert len(digests) == 1
    assert "public_ipv4" not in digests[0].message


def test_version_flag():
    out = CliRunner().invoke(app, ["--version"])
    assert out.exit_code == 0
    assert out.stdout.strip() == f"clont {__version__}"
