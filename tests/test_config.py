"""Config loads the alias-keyed `aws` map from YAML."""

from __future__ import annotations

import pytest
import yaml
from pydantic import ValidationError

from clont.agent.bootstrap import build_agent
from clont.core import config as cfg
from clont.core.config import Config
from clont.core.errors import ConfigError

_YAML = """\
interval_seconds: 120
aws:
  prod:
    role_arn: arn:aws:iam::111111111111:role/clont-readonly
    regions: [us-east-1, eu-west-1]
  staging:
    role_arn: arn:aws:iam::222222222222:role/clont-readonly
"""


def _load(tmp_path, monkeypatch, yaml: str) -> Config:
    cfg_file = tmp_path / "clont.yaml"
    cfg_file.write_text(yaml)
    monkeypatch.setenv("CLONT_CONFIG", str(cfg_file))
    return Config()


def test_aws_loads_as_alias_keyed_dict(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, _YAML)

    assert list(config.aws) == ["prod", "staging"]
    assert config.aws["prod"].role_arn.endswith(":role/clont-readonly")
    assert config.aws["prod"].regions == ["us-east-1", "eu-west-1"]
    assert config.aws["staging"].regions == []  # default
    assert config.interval_seconds == 120


_TUNING_YAML = """\
finops:
  spend_baseline_days: 5
  idle_cpu_pct: 12
  idle_lookback_days: 30
  idle_rds_max_connections: 2
  snapshot_max_age_days: 45
monitoring:
  anomaly_sigma: 4
  anomaly_min_points: 10
  free_storage_min_pct: 15
  disk_used_max_pct: 85
  cpu_credit_min_balance: 30
  swap_usage_max_mb: 100
  disk_full_forecast_days: 7
"""


def test_finops_and_monitoring_tuning_load_from_yaml(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, _TUNING_YAML)

    assert config.finops.idle_cpu_pct == 12
    assert config.finops.idle_lookback_days == 30
    assert config.finops.idle_rds_max_connections == 2
    assert config.finops.snapshot_max_age_days == 45
    assert config.monitoring.anomaly_sigma == 4
    assert config.monitoring.anomaly_min_points == 10
    assert config.monitoring.free_storage_min_pct == 15
    assert config.monitoring.disk_used_max_pct == 85
    assert config.monitoring.cpu_credit_min_balance == 30
    assert config.monitoring.swap_usage_max_mb == 100
    assert config.monitoring.disk_full_forecast_days == 7


def test_tuning_defaults_when_section_absent(tmp_path, monkeypatch):
    # No finops/monitoring sections -> documented defaults.
    config = _load(tmp_path, monkeypatch, "interval_seconds: 300\n")
    assert config.finops.idle_cpu_pct == 5.0
    assert config.finops.snapshot_max_age_days == 90
    assert config.monitoring.anomaly_sigma == 3.0
    assert config.monitoring.anomaly_min_points == 6


def test_tuning_flows_through_bootstrap_into_agent(tmp_path, monkeypatch):
    # With no `aws` accounts, build_agent needs no cloud auth — it still wires
    # the tuning + anomaly params from config into the Agent.
    config = _load(tmp_path, monkeypatch, _TUNING_YAML)
    agent = build_agent(config)

    tuning = agent._finops_tuning
    assert tuning.idle_cpu_pct == 12
    assert tuning.idle_lookback_days == 30
    assert tuning.idle_rds_max_connections == 2
    assert tuning.snapshot_max_age_days == 45

    metric_detectors = agent._monitoring_metric_detectors
    anomaly = next(d for d in metric_detectors if hasattr(d, "_sigma"))
    assert anomaly._sigma == 4
    assert anomaly._min_points == 10

    rules = next(d for d in metric_detectors if hasattr(d, "_by_metric"))
    assert rules._by_metric["FreeStoragePercent"].limit == 15
    assert rules._by_metric["SwapUsage"].limit == 100

    forecast = next(d for d in metric_detectors if hasattr(d, "_forecast_days"))
    assert forecast._forecast_days == 7


def test_agent_spend_defaults_leave_the_feature_off(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, "interval_seconds: 300\n")
    assert config.finops.agent_tag_keys == []
    assert config.finops.agent_floor_pct == 40.0
    assert config.finops.agent_min_dollars == 1.0
    assert config.finops.agent_idle_days == 14
    assert config.finops.agent_cache_min_share_pct == 10.0
    assert build_agent(config)._finops_tuning.agent_tag_keys == ()


def test_agent_tag_keys_flow_through_bootstrap(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, "finops:\n  agent_tag_keys: [agent, team]\n")
    assert build_agent(config)._finops_tuning.agent_tag_keys == ("agent", "team")


def test_agent_floor_pct_must_be_a_share(tmp_path, monkeypatch):
    with pytest.raises(ValidationError):
        _load(tmp_path, monkeypatch, "finops:\n  agent_floor_pct: 140\n")


def test_unknown_finops_key_is_rejected(tmp_path, monkeypatch):
    bad = "finops:\n  idle_cpu_percentage: 5\n"  # typo'd key name
    with pytest.raises(Exception):
        _load(tmp_path, monkeypatch, bad)


_GOVERNANCE_YAML = """\
finops:
  budget_warn_pct: 75
  forecast_alpha: 0.3
  budgets:
    - account: prod
      monthly_limit: 5000
    - account: "*"
      service: Amazon Elastic Compute Cloud - Compute
      monthly_limit: 2000
      currency: USD
  ri_sp_min_utilization: 85
  ri_sp_min_coverage: 60
  nonprod_tags:
    Environment: [dev, staging]
  required_tags: [Owner, Environment]
"""


def test_budgets_and_governance_load_from_yaml(tmp_path, monkeypatch):
    from decimal import Decimal

    config = _load(tmp_path, monkeypatch, _GOVERNANCE_YAML)

    assert config.finops.budget_warn_pct == 75
    assert config.finops.forecast_alpha == 0.3
    assert [b.monthly_limit for b in config.finops.budgets] == [Decimal(5000), Decimal(2000)]
    assert config.finops.budgets[0].account == "prod"
    assert config.finops.budgets[0].service is None
    assert config.finops.budgets[1].account == "*"
    assert config.finops.budgets[1].service == "Amazon Elastic Compute Cloud - Compute"
    assert config.finops.ri_sp_min_utilization == 85
    assert config.finops.nonprod_tags == {"Environment": ["dev", "staging"]}
    assert config.finops.required_tags == ["Owner", "Environment"]


def test_governance_flows_through_bootstrap_into_agent(tmp_path, monkeypatch):
    from decimal import Decimal

    config = _load(tmp_path, monkeypatch, _GOVERNANCE_YAML)
    agent = build_agent(config)

    tuning = agent._finops_tuning
    assert tuning.ri_sp_min_utilization == 85
    assert tuning.ri_sp_min_coverage == 60
    assert tuning.nonprod_tags == {"Environment": ("dev", "staging")}
    assert tuning.required_tags == ("Owner", "Environment")

    # Budget + forecast detectors are wired into the cost-detector chain.
    budget = next(d for d in agent._finops_cost_detectors if hasattr(d, "_budgets"))
    assert [b.monthly_limit for b in budget._budgets] == [Decimal(5000), Decimal(2000)]
    assert budget._warn == Decimal("0.75")


_API_YAML = """\
api:
  url: https://api.example.com/ingest
  api_key: secret-key
  timeout_seconds: 5
"""


def test_api_block_loads_from_yaml(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, _API_YAML)
    assert config.api is not None
    assert config.api.url == "https://api.example.com/ingest"
    assert config.api.api_key == "secret-key"
    assert config.api.timeout_seconds == 5


def test_api_absent_means_no_uplink(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, "interval_seconds: 300\n")
    assert config.api is None
    assert build_agent(config)._uplink is None


def test_api_flows_through_bootstrap_into_agent(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, _API_YAML)
    uplink = build_agent(config)._uplink
    assert uplink is not None
    assert uplink._url == "https://api.example.com/ingest"
    assert uplink._api_key == "secret-key"
    assert uplink._timeout == 5


def test_unknown_api_key_is_rejected(tmp_path, monkeypatch):
    bad = "api:\n  url: https://x\n  api_key: k\n  retries: 3\n"  # unknown field
    with pytest.raises(Exception):
        _load(tmp_path, monkeypatch, bad)


def test_api_url_must_be_https(tmp_path, monkeypatch):
    # http:// would send the Bearer api_key in cleartext -> rejected at load.
    insecure = "api:\n  url: http://api.example.com/ingest\n  api_key: k\n"
    with pytest.raises(Exception, match="https"):
        _load(tmp_path, monkeypatch, insecure)


def test_the_rightsize_target_must_be_a_usable_share(tmp_path, monkeypatch):
    # it divides the measured p95: 0 took the whole on-prem waste pass down with a
    # DivisionByZero, and over 100 advised a size under the peak the vm actually hit
    for bad in (0, 120):
        with pytest.raises(Exception):
            _load(tmp_path, monkeypatch, f"finops:\n  onprem_rightsize_target_pct: {bad}\n")
    config = _load(tmp_path, monkeypatch, "finops:\n  onprem_rightsize_target_pct: 80\n")
    assert config.finops.onprem_rightsize_target_pct == 80


_K8S_TUNING_YAML = """\
finops:
  k8s_pool_unrequested_pct: 40
  k8s_overcommit_ratio: 2.0
  k8s_claim_min_gib: 50
  k8s_claim_min_age_days: 30
"""


def test_the_k8s_knobs_reach_the_tuning_the_cluster_sources_run_on(tmp_path, monkeypatch):
    agent = build_agent(_load(tmp_path, monkeypatch, _K8S_TUNING_YAML))
    tuning = agent._finops_tuning
    assert (tuning.k8s_pool_unrequested_pct, tuning.k8s_overcommit_ratio) == (40, 2.0)
    assert (tuning.k8s_claim_min_gib, tuning.k8s_claim_min_age_days) == (50, 30)
    # and the defaults are the documented ones when nobody says
    plain = build_agent(_load(tmp_path, monkeypatch, "interval_seconds: 300\n"))._finops_tuning
    assert (plain.k8s_pool_unrequested_pct, plain.k8s_claim_min_age_days) == (25.0, 7.0)


def test_the_pool_floor_and_the_showback_warning_are_two_different_knobs(tmp_path, monkeypatch):
    # they were one name in the same model once, so the later field silently won and the
    # pool finding ran on the detector's 50
    config = _load(tmp_path, monkeypatch, "finops:\n  k8s_unrequested_pct: 80\n").finops
    assert (config.k8s_unrequested_pct, config.k8s_pool_unrequested_pct) == (80, 25.0)


@pytest.mark.parametrize("line", [
    'password: "5f0c-secret',        # no closing quote
    "password: 5f0c-secret: x: y",
    "password: *5f0c-secret",
    "password: !5f0c-secret",
    "password: %5f0c-secret",
    "\tpassword: 5f0c-secret",
])
def test_a_yaml_error_says_where_and_not_what(tmp_path, monkeypatch, line):
    # the parser quotes the value it trips over, and that is a password
    with pytest.raises(ConfigError) as err:
        _load(tmp_path, monkeypatch, f"onprem:\n  lab:\n    inventory:\n      {line}\n")
    assert "5f0c" not in str(err.value) and "secret" not in str(err.value)
    assert "clont.yaml: line " in str(err.value) and "quotes" in str(err.value)


def test_the_starter_file_shows_a_proxmox_site_that_loads():
    text = cfg.DEFAULT_CONFIG_YAML
    block = text[text.index("# onprem:"):text.index("# FinOps:")]
    sites = yaml.safe_load("\n".join(line[2:] for line in block.splitlines()))["onprem"]
    config = Config(onprem=sites)
    assert config.onprem["lab"].inventory.kind == "proxmox"
    # nothing in it is on until somebody uncomments it
    assert "onprem" not in yaml.safe_load(text)


@pytest.mark.parametrize("name", ["CLONT_PVE_HOST", "CLONT_VSPHERE_HOST"])
def test_a_site_in_the_env_needs_no_starter_file(tmp_path, monkeypatch, name):
    path = tmp_path / "clont.yaml"
    monkeypatch.setenv("CLONT_CONFIG", str(path))
    monkeypatch.setenv(name, "lab.example")
    assert cfg.ensure() == path and not path.exists()
    monkeypatch.setenv(name, " ")
    assert cfg.ensure() == path and path.exists()
