"""Configuration: a single YAML file, validated by pydantic-settings.

One `config.yaml` is the whole config — the single source of truth. In
Kubernetes it's a ConfigMap mounted into the pod; locally it's just a file on
disk.

On startup clont validates the file; if none exists it writes one with defaults
(see `ensure`).
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from clont.core.errors import ConfigError
from clont.core.logging import LEVEL_NAMES, get_logger
from clont.events.models import EventSeverity
from clont.finops.onprem.config import InventoryConfig, OnPremSite
from clont.providers.k8s.config import KubernetesCluster

log = get_logger("clont.config")

DEFAULT_CONFIG_PATH = "clont.yaml"

# a vcenter first run with no yaml. the password stays in the env, read at use time
VSPHERE_HOST_ENV = "CLONT_VSPHERE_HOST"
VSPHERE_USER_ENV = "CLONT_VSPHERE_USER"
VSPHERE_PASSWORD_ENV = "CLONT_VSPHERE_PASSWORD"
VSPHERE_INSECURE_ENV = "CLONT_VSPHERE_INSECURE"    # self-signed lab cert, 1/true
VSPHERE_CA_BUNDLE_ENV = "CLONT_VSPHERE_CA_BUNDLE"  # pem for a private ca
ENV_SITE_ALIAS = "vcenter"

# the same for a proxmox ve cluster: a PVEAuditor token or user, never more
PVE_HOST_ENV = "CLONT_PVE_HOST"            # host or host:port, 8006 when no port
PVE_USER_ENV = "CLONT_PVE_USER"            # clont@pve!ro for a token, clont@pve for a login
PVE_PASSWORD_ENV = "CLONT_PVE_PASSWORD"    # the token secret, or the password
PVE_INSECURE_ENV = "CLONT_PVE_INSECURE"    # pve's own self-signed cert, 1/true
PVE_CA_BUNDLE_ENV = "CLONT_PVE_CA_BUNDLE"  # pve's cluster ca, /etc/pve/pve-root-ca.pem
ENV_PVE_ALIAS = "proxmox"

# an aws first run with no yaml: the creds the shell already has, no role
AWS_CURRENT_CREDS_ENV = "CLONT_AWS_CURRENT_CREDS"  # 0/false/no/off turns it off
AWS_REGIONS_ENV = "CLONT_AWS_REGIONS"              # comma list, unset = every enabled region
ENV_AWS_ALIAS = "aws"
_OFF = ("0", "false", "no", "off")


class _Model(BaseModel):
    """Base for config sections: reject unknown keys to catch YAML typos."""

    model_config = ConfigDict(extra="forbid")


# `repeat_hours`: None = notify once per condition; a value re-notifies a
# still-standing condition at most that often.


class LogConfig(_Model):
    """The always-on log channel: full record, with throttled repeats."""

    repeat_hours: float = 3.0
    min_severity: EventSeverity = EventSeverity.INFO


class SlackConfig(_Model):
    webhook_url: str
    min_severity: EventSeverity = EventSeverity.WARN
    repeat_hours: float | None = None


class DiscordConfig(_Model):
    webhook_url: str
    min_severity: EventSeverity = EventSeverity.WARN
    repeat_hours: float | None = None


class TeamsConfig(_Model):
    webhook_url: str
    min_severity: EventSeverity = EventSeverity.WARN
    repeat_hours: float | None = None


class TelegramConfig(_Model):
    bot_token: str
    chat_id: str
    min_severity: EventSeverity = EventSeverity.WARN
    repeat_hours: float | None = None


CHANNEL_KINDS = ("slack", "discord", "telegram", "teams")  # the log is always on, so not here


class DestinationConfig(_Model):
    """A named extra place to send alerts, exactly one channel type."""

    slack: SlackConfig | None = None
    discord: DiscordConfig | None = None
    teams: TeamsConfig | None = None
    telegram: TelegramConfig | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> DestinationConfig:
        set_ = [n for n in CHANNEL_KINDS if getattr(self, n) is not None]
        if len(set_) != 1:
            raise ValueError(
                f"a destination needs exactly one of {'/'.join(CHANNEL_KINDS)}, "
                f"got {set_ or 'none'}"
            )
        return self

    @property
    def kind(self) -> str:
        return next(n for n in CHANNEL_KINDS if getattr(self, n) is not None)


MATCH_KEYS = ("kind", "account", "cloud", "owner", "place")


class RouteConfig(_Model):
    """One routing rule. every key in `match` must hold, a list value is any-of, globs ok"""

    match: dict[str, str | list[str]]
    to: list[str]

    @field_validator("match")
    @classmethod
    def _known_keys(cls, v: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
        if not v:
            raise ValueError("a route needs a non-empty match")
        unknown = sorted(set(v) - set(MATCH_KEYS))
        if unknown:
            raise ValueError(
                f"unknown match key(s) {', '.join(unknown)}, known: {', '.join(MATCH_KEYS)}"
            )
        for key, val in v.items():
            if isinstance(val, list) and not val:
                raise ValueError(f"match.{key} is an empty list, it would never match")
        return v

    @field_validator("to")
    @classmethod
    def _to_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("a route needs at least one destination in `to`")
        return v


class RoutingConfig(_Model):
    # tag keys that name an owner, read in order, first non-blank value wins
    owner_tags: list[str] = Field(default_factory=lambda: ["team", "owner"])
    routes: list[RouteConfig] = Field(default_factory=list)  # first match wins


class ChannelsConfig(_Model):
    log: LogConfig = Field(default_factory=LogConfig)   # always on
    slack: SlackConfig | None = None
    discord: DiscordConfig | None = None
    teams: TeamsConfig | None = None
    telegram: TelegramConfig | None = None
    # where last-sent times live so a restart doesn't re-alert. unset = memory only
    state_file: str | None = None
    # a warn/critical alert gone this many clean cycles in a row gets a resolved line. 0 = off
    resolve_after_cycles: int = Field(default=2, ge=0)
    # named extra channels, only reached through a route
    destinations: dict[str, DestinationConfig] = Field(default_factory=dict)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)

    @model_validator(mode="after")
    def _routes_name_destinations(self) -> ChannelsConfig:
        for i, route in enumerate(self.routing.routes):
            missing = [n for n in route.to if n not in self.destinations]
            if missing:
                known = ", ".join(sorted(self.destinations)) or "none configured"
                raise ValueError(
                    f"channels.routing.routes[{i}].to names unknown destination(s) "
                    f"{', '.join(missing)} (known: {known})"
                )
        return self


class HeartbeatConfig(_Model):
    """clont's own pulse. every_hours sends an "alive" line to every channel,
    ping_url is hit after each good cycle so a stopped clont is itself an alert"""

    every_hours: float | None = Field(default=8.0, ge=0)  # 0 = no alive line
    ping_url: str | None = None   # healthchecks.io style dead-man switch

    @field_validator("ping_url")
    @classmethod
    def _ping_https(cls, v: str | None) -> str | None:
        # the url is usually the secret, keep it off the wire in clear
        if v is not None and not v.strip().lower().startswith("https://"):
            raise ValueError("heartbeat.ping_url must use https://")
        return v.strip() if v else v


# --- API uplink (optional; paid tier)


class ApiConfig(_Model):
    """Two-way uplink to a clont server.

    When set, each cycle the agent ships its full batch (metrics, costs,
    recommendations, health, events) to `url` and dispatches the events the
    server returns through the local channels.
    """

    url: str
    api_key: str
    timeout_seconds: float = 10.0

    @field_validator("url")
    @classmethod
    def _require_https(cls, v: str) -> str:
        # The api_key rides on this request as a Bearer token; http:// would put
        # it on the wire in cleartext, breaking the "secrets never leave the box
        # unprotected" rule.
        if not v.strip().lower().startswith("https://"):
            raise ValueError("api.url must use https:// (the API key is sent as a Bearer token)")
        return v.strip()


# --- Clouds (read-only)


class CURConfig(_Model):
    """Where this account's Cost and Usage Report lands in S3.

    Set it and spend comes from the report instead of Cost Explorer — same
    numbers, no per-request charge. cur 2.0 or legacy, gzip + csv. Optional:
    left out, clont looks the export up itself at startup.

    `amortize` is what keeps an all-upfront RI or savings plan from reading as a
    one-day spike; turn it off only to reconcile against an unblended invoice.
    Dropping credits or tax gives gross spend — useful when a credit pile is
    masking what the account actually consumes.
    """

    bucket: str                      # bucket the report is delivered to
    report_name: str                 # the report/export name (= its folder)
    prefix: str = ""                 # s3 prefix chosen when the report was created
    region: str = "us-east-1"        # bucket region
    refresh_minutes: float = 60.0    # min gap between reads; AWS rewrites it a few times a day
    include_linked: bool = False     # payer report: count every linked account, not just this one
    amortize: bool = True            # spread ri/sp commitments over their term, not one day
    include_credits: bool = True     # count credits and refunds against spend
    include_tax: bool = True         # count tax as spend


class MembersConfig(_Model):
    """Fan out from a payer account to its org's member accounts.

    `organizations:ListAccounts` on this account gives the member list; clont
    assumes `role_name` in each one, so a new account is watched the day it is
    created instead of whenever someone remembers to edit the YAML.

    Members get no `cur` of their own — spend for the whole org comes from the
    payer's report, so nothing is counted twice.
    """

    role_name: str                                    # same role name in every member account
    include: list[str] = Field(default_factory=list)  # account ids; empty = every active member
    exclude: list[str] = Field(default_factory=list)  # account ids to leave alone


class AWSConfig(_Model):
    """Read-only access config for one AWS account.

    On EKS the pod's base identity comes from IRSA; clont assumes this
    cross-account read-only role from there. No static keys live here.
    """

    role_arn: str | None = None      # unset = the current credentials as they are, no assume-role
    regions: list[str] = Field(default_factory=list)
    external_id: str | None = None
    cur: CURConfig | None = None     # override; unset = found via bcm-data-exports at startup
    members: MembersConfig | None = None  # payer only: discover and fan out to linked accounts
    # set only by `aws_from_env`, never from yaml: a dead env account must not be fatal
    _from_env: bool = PrivateAttr(default=False)

    @property
    def from_env(self) -> bool:
        return self._from_env


# FinOps


class BudgetRule(_Model):
    """One operator-defined monthly spend budget.

    Matched against month-to-date spend: a `"*"` account matches every account,
    and a null `service` budgets the whole account (otherwise just that one
    Cost Explorer service name).
    """

    account: str = "*"             # account alias, or "*" = every account
    service: str | None = None     # Cost Explorer service name, or None = whole account
    monthly_limit: Decimal         # the budget ceiling for the calendar month
    currency: str = "USD"


class FinOpsConfig(_Model):
    """Cost-event thresholds (spend digest + spike) and recommendation tuning."""

    # Cost Explorer bills $0.01 per request and the daemon polls every cycle, so
    # it is opt-in: spend comes from the CUR unless you accept that charge.
    allow_cost_explorer: bool = False

    # GetMetricData bills $0.01 per *thousand metrics requested*, and the idle
    # detectors ask for one per resource per cycle — so it scales with the fleet.
    # Compute Optimizer answers the same question for free; turn this on only to
    # fall back to CloudWatch on an account not enrolled in CO.
    allow_cloudwatch_metrics: bool = False

    # How often a collector is actually called, however fast the loop ticks.
    # Spend lands once a day and recommendations a few times a day, so polling
    # either every 300s buys nothing and costs per request. A collector that
    # knows its own upstream better overrides these with a class attr.
    collect_interval_seconds: int = 86400   # spend: daily
    recommend_interval_seconds: int = 3600  # recommendations: hourly

    spend_baseline_days: int = 28     # trailing window (≈4 wks) for the same-weekday spike baseline
    spend_spike_pct: float = 50.0     # WARN when the latest day exceeds baseline by this %
    spend_min_dollars: float = 1.0    # ignore services whose latest-day spend is below this

    # Budgets + month-end forecast (run-rate projection over the daily spend stream)
    budgets: list[BudgetRule] = Field(default_factory=list)  # operator-defined monthly ceilings
    budget_warn_pct: float = 80.0     # WARN when the forecast reaches this % of a budget
    forecast_alpha: float = 0.5       # EWMA recency weight for the daily-rate forecast

    # Idle / stale recommendation thresholds (shared by the idle + snapshot collectors)
    idle_cpu_pct: float = 5.0              # avg CPU % below which a resource is idle
    idle_lookback_days: int = 14           # trailing window the idle averages span
    idle_rds_max_connections: float = 1.0  # avg DB connections below which RDS is idle
    snapshot_max_age_days: int = 90        # EBS snapshots older than this are "old"
    # ami gc. the window is generous on purpose, it stands in for quarterly batch and
    # fleets scaled to zero, which aren't read
    ami_unlaunched_days: int = Field(default=120, ge=1)  # no launch this long before an ami can be an orphan
    ami_min_age_days: int = Field(default=30, ge=0)      # an image younger than this is never an orphan
    # pinned amis, for clients who won't tag. a `clont:keep` tag on the ami does the same
    ami_keep: list[str] = Field(default_factory=list)

    # On-prem waste: one inventory pass against the operator's own rate card
    onprem_min_savings_usd: float = 1.0        # per finding per month, below it is noise
    onprem_unaccounted_min_gib: float = 100.0  # datastore space no vm claims
    onprem_unaccounted_min_pct: float = 10.0   # ...and as a share of used space, both must pass
    onprem_layout_max_lag_minutes: float = 10.0  # older running vm layouts get checked against the disk
    onprem_thin_overcommit_ratio: float = 1.5  # thin promises over capacity before it is a risk
    # measured kinds. cpu reuses idle_cpu_pct above; a vm needs both to be idle
    onprem_idle_ram_pct: float = 20.0          # p95 ram below which a running vm is idle
    # the p95 is divided by it, so 0 took the whole waste pass down with a DivisionByZero
    # and anything over 100 advised a size *under* the measured peak
    onprem_rightsize_target_pct: float = Field(default=70.0, gt=0, le=100)
    # vmware's own advice is 72h. 0 flags every snapshot, which is what a seeded run wants
    onprem_snapshot_max_days: float = Field(default=3.0, ge=0)
    # datastore gc. a file touched this recently may be a vmotion, a clone or a backup
    # proxy's hot-add in flight, so it is live
    onprem_gc_min_age_days: float = Field(default=7.0, ge=0)
    # datastore paths never called garbage, the on-prem `clont:keep`. `[ds] folder/` or
    # `folder/` on any datastore, globs allowed
    onprem_gc_keep: list[str] = Field(default_factory=list)
    # pbs: a gone guest's backups are often kept a while on purpose, so its group is
    # judged once its newest backup is this old. 0 judges it at once
    onprem_backup_orphan_days: float = Field(default=7.0, ge=0)

    # Kubernetes: what a cluster holds and never asked for — the savings floor and the
    # rightsize headroom above are shared on purpose, a node is a vm in another spelling
    # `pool_` in the name because `k8s_unrequested_pct` below is a different number: that
    # one is a WARN threshold on the whole cluster, this is the floor a pool finding needs
    k8s_pool_unrequested_pct: float = Field(default=25.0, ge=0, le=100)
    k8s_overcommit_ratio: float = 1.25     # hypervisor vcpu overcommit that makes it a double one
    k8s_claim_min_gib: float = 10.0        # a pvc smaller than this is noise
    k8s_claim_min_age_days: float = 7.0    # younger than this is a deploy in progress

    # S3 storage hygiene: lifecycle rules, noncurrent versions, abandoned uploads
    s3_multipart_min_age_days: int = 7     # incomplete uploads older than this are abandoned
    s3_cold_min_gb: float = 100.0          # ignore standard-class buckets smaller than this

    # Commitment (RI/SP) utilization & coverage thresholds
    ri_sp_min_utilization: float = 90.0    # WARN when a commitment is used less than this %
    ri_sp_min_coverage: float = 70.0       # WARN when eligible spend is covered less than this %

    # Governance: non-prod identification (off-hours) + required tag keys (tag hygiene)
    nonprod_tags: dict[str, list[str]] = Field(default_factory=dict)  # tag key -> non-prod values
    required_tags: list[str] = Field(default_factory=list)            # tag keys every resource must carry
    # showback groups spend by required_tags; WARN when this much of it carries no value
    showback_unattributed_pct: float = 20.0
    # the k8s twin of the line above: WARN when this much of a cluster's priced iron no pod
    # requested. higher than the tag threshold on purpose — a cluster with no headroom is
    # one node failure away from pending pods, so half empty is not yet a finding
    k8s_unrequested_pct: float = 50.0
    # data transfer is normally 5-15% of an aws bill; WARN once network spend passes this
    transfer_spend_pct: float = 15.0

    # agent spend: the bill side of an ai agent, read off cur, never priced per token
    agent_tag_keys: list[str] = Field(default_factory=list)  # tag keys that name an agent; empty = off
    agent_floor_pct: float = Field(default=40.0, ge=0, le=100)  # WARN when fixed floors eat this share
    agent_min_dollars: float = 1.0           # below this an agent is noise
    agent_idle_days: int = Field(default=14, gt=0)  # floor with no token traffic this long is idle
    agent_cache_min_share_pct: float = Field(default=10.0, ge=0, le=100)  # cache-read share floor


class MetricsConfig(_Model):
    """CloudWatch metric collection — the one paid meter clont has left.

    `GetMetricData` bills $0.01 per *thousand metrics requested*, so the charge
    grows with the fleet, not with the cycle count. It is therefore off by
    default; the anomaly, threshold and disk-full-forecast detectors have no
    other data source, so they are inert until you turn it on and accept the bill.
    """

    enabled: bool = False
    services: list[str] = Field(default_factory=list)  # empty = every collector with metrics
    metrics: list[str] = Field(default_factory=list)   # empty = whatever the collectors ask for
    period_seconds: int | None = None                  # override the collectors' own granularity
    max_metrics_per_cycle: int = 1000                  # hard ceiling, ≈$0.01 per cycle at 1000

    # None = read every cycle (the pre-cadence behaviour). Raising this trades
    # anomaly-detection latency for money: the detectors re-see an unchanged
    # series between refreshes, and channel repeat_hours swallows the duplicate.
    collect_every_seconds: int | None = None


class MonitoringConfig(_Model):
    """Monitoring metric-anomaly detection + the paid metric reads it runs on."""

    metrics: MetricsConfig = Field(default_factory=MetricsConfig)  # the paid CloudWatch reads

    anomaly_sigma: float = 3.0    # WARN when the latest sample is this many σ off baseline
    anomaly_min_points: int = 6   # min baseline samples before a series can flag

    # Default rules: capacity/pressure thresholds + disk-full forecast horizon.
    free_storage_min_pct: float = 10.0    # WARN when free storage drops below this %
    disk_used_max_pct: float = 90.0       # WARN when disk used rises above this %
    cpu_credit_min_balance: float = 20.0  # WARN when a burstable CPU-credit balance falls below this
    swap_usage_max_mb: float = 50.0       # WARN when swap usage exceeds this (MB)
    disk_full_forecast_days: float = 14.0  # WARN when storage is projected full within this many days


# Config

class Config(BaseSettings):
    model_config = SettingsConfigDict(
        extra="forbid",          # reject unknown keys -> catches YAML typos
        hide_input_in_errors=True,  # it would quote a token or a webhook
    )

    interval_seconds: int = 300          # daemon cycle period
    lookback_days: int = 1               # window for cost/metric queries
    log_level: str = "info"              # daemon's own operational verbosity
    aws: dict[str, AWSConfig] = Field(default_factory=dict)   # alias -> account
    onprem: dict[str, OnPremSite] = Field(default_factory=dict)  # alias -> site (own iron)
    # name -> cluster. not a provider: a cluster is a *source* priced through one of the above
    kubernetes: dict[str, KubernetesCluster] = Field(default_factory=dict)
    finops: FinOpsConfig = Field(default_factory=FinOpsConfig)
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    heartbeat: HeartbeatConfig = Field(default_factory=HeartbeatConfig)
    api: ApiConfig | None = None         # optional uplink to a clont server (paid tier)

    @field_validator("log_level")
    @classmethod
    def _check_log_level(cls, v: str) -> str:
        if v.strip().lower() not in LEVEL_NAMES:
            raise ValueError(f"log_level must be one of {', '.join(LEVEL_NAMES)}")
        return v.strip().lower()

    @model_validator(mode="after")
    def _clusters_are_priced(self) -> Config:
        """A cluster's `priced_by` must name a site or account that is actually configured.

        This is the one cross-section rule in the file, and it is here because this is the
        only place both halves are visible. A typo would otherwise come back at the first
        cycle as a cluster whose nodes map to nothing — which reads like a broken match.
        """
        for name, cluster in self.kubernetes.items():
            if cluster.priced_by not in self.aws and not self._onprem_alias(cluster.priced_by):
                known = ", ".join(sorted(set(self.aws) | set(self.onprem))) or "none configured"
                raise ValueError(
                    f"kubernetes.{name}.priced_by={cluster.priced_by!r} names no provider "
                    f"({known}): a cluster is priced through a pool, never on its own"
                )
        return self

    def _onprem_alias(self, alias: str) -> bool:
        """a site, or `<site>/<remote>` for one read through pdm"""
        if alias in self.onprem:
            return True
        site, _, remote = alias.partition("/")
        found = self.onprem.get(site)
        inventory = found.inventory if found is not None else None
        return bool(remote) and inventory is not None and inventory.pdm and (
            not inventory.remotes or remote in inventory.remotes
        )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # The YAML file is the only source. `init_settings` is kept so values
        # can still be passed explicitly (e.g. Config(aws=[...]) in tests); the
        # env, dotenv and secrets sources are deliberately dropped.
        sources: list[PydanticBaseSettingsSource] = [init_settings]
        if config_path().is_file():
            sources.append(_YamlFile(settings_cls, yaml_file=config_path()))
        return tuple(sources)


class _YamlFile(YamlConfigSettingsSource):
    """the yaml file. pyyaml's own errors quote the value they trip over, and that may be
    a password, so ours say where and nothing else"""

    def _read_file(self, file_path: Any) -> dict[str, Any]:
        try:
            return super()._read_file(file_path)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            where = f" line {mark.line + 1}, column {mark.column + 1}:" if mark else ""
            raise ConfigError(
                f"{file_path}:{where} not valid yaml. a value with a colon and a space in it, "
                "or one that starts with ! * & % @ or `, needs quotes"
            ) from None


# A valid, minimal starter config written on first run.
DEFAULT_CONFIG_YAML = """\
# clont configuration (auto-generated defaults). Edit and restart.
# Full reference: clont.example.yaml. Unknown keys are rejected on load.

interval_seconds: 300
lookback_days: 1
log_level: info             # daemon log verbosity: debug|info|warning|error|critical

# Read-only AWS access — uncomment and fill in to start collecting.
# Each account is keyed by an alias (prod/staging/...) shown in notifications:
# aws:
#   prod:
#     role_arn: arn:aws:iam::111111111111:role/clont-readonly
#     regions: [us-east-1]
#     cur:                       # optional, found by itself; set to override
#       bucket: my-billing-bucket
#       report_name: clont-cur
#       prefix: reports
#       include_linked: true     # payer report: every linked account, split per account
#       amortize: true           # ri/sp fees spread over the term, not a one-day spike
#     members:                   # payer only: discover the org and assume this role in each
#       role_name: clont-readonly

# Your own iron, proxmox or vmware, read-only as well. The guide for each:
# docs/setup-proxmox.md, docs/setup-onprem.md
# onprem:
#   lab:
#     inventory:
#       kind: proxmox              # or vsphere
#       endpoint: pve-1.lab.local  # host only, any node of the cluster
#       username: clont@pve!ro     # the token's id. its user holds PVEAuditor, nothing more
#       password_env: LAB_PVE_TOKEN      # the variable that holds the token's secret
#       ca_bundle: /etc/clont/pve-root-ca.pem   # a copy of the node's /etc/pve/pve-root-ca.pem
#     rate_card:                   # what the cluster costs you a month
#       hardware_capex: 24000      # spread over lifetime_months
#       lifetime_months: 60
#       power_and_cooling: 120

# FinOps: spend-event thresholds + idle/stale recommendation tuning.
# finops:
#   spend_baseline_days: 28        # trailing window (~4 wks) for same-weekday spike baseline
#   spend_spike_pct: 50            # WARN when the latest day exceeds baseline by this %
#   spend_min_dollars: 1           # ignore services below this latest-day spend
#   budget_warn_pct: 80            # WARN when the month-end forecast reaches this % of a budget
#   forecast_alpha: 0.5            # EWMA recency weight for the daily-rate forecast
#   budgets:                       # monthly ceilings; account "*" = every account
#     - account: prod
#       monthly_limit: 5000        # whole-account budget (omit `service`)
#     - account: prod
#       service: Amazon Elastic Compute Cloud - Compute
#       monthly_limit: 2000        # per-service budget
#   idle_cpu_pct: 5                # avg CPU % below which a resource is idle
#   idle_lookback_days: 14         # trailing window the idle averages span
#   idle_rds_max_connections: 1    # avg DB connections below which RDS is idle
#   snapshot_max_age_days: 90      # EBS snapshots older than this are "old"
#   ami_unlaunched_days: 120       # an ami unlaunched this long, with nothing pointing at it, is an orphan
#   ami_min_age_days: 30           # ...unless it is younger than this
#   ami_keep: [ami-0abc123]        # never an orphan, same as a clont:keep tag on the ami
#   s3_multipart_min_age_days: 7   # incomplete multipart uploads older than this are abandoned
#   s3_cold_min_gb: 100            # ignore standard-class buckets smaller than this
#   ri_sp_min_utilization: 90      # WARN when a commitment is used less than this %
#   ri_sp_min_coverage: 70         # WARN when eligible spend is covered less than this %
#   nonprod_tags:                  # tags marking schedulable non-prod resources (off-hours)
#     Environment: [dev, staging, test, qa]
#   required_tags: [Owner, Environment]   # tag keys every cost-bearing resource must carry
#   showback_unattributed_pct: 20  # WARN when this share of spend carries no required tag
#   k8s_unrequested_pct: 50        # WARN when this share of a cluster's iron no pod requested
#   k8s_pool_unrequested_pct: 25   # ...and the share a node-pool finding needs before it fires
#   k8s_overcommit_ratio: 1.25     # pool vcpu overcommit that makes an empty pool a double one
#   k8s_claim_min_gib: 10          # a pvc nothing mounts smaller than this is noise
#   k8s_claim_min_age_days: 7      # a younger unmounted pvc is a deploy in progress
#   transfer_spend_pct: 15         # WARN when data transfer takes this share of spend
#   agent_tag_keys: [agent]        # tag keys that name an agent; empty = agent spend off

# Monitoring metric-anomaly detection + Tier-1 default rules (thresholds + forecast).
# monitoring:
#   anomaly_sigma: 3              # WARN when the latest sample is this many σ off baseline
#   anomaly_min_points: 6         # min baseline samples before a series can flag
#   free_storage_min_pct: 10     # WARN when free storage drops below this % (RDS)
#   disk_used_max_pct: 90        # WARN when disk used rises above this % (Redshift)
#   cpu_credit_min_balance: 20   # WARN when a burstable CPU-credit balance falls below this
#   swap_usage_max_mb: 50        # WARN when swap usage exceeds this in MB (ElastiCache)
#   disk_full_forecast_days: 14  # WARN when storage is projected full within this many days

# Optional API uplink (paid tier). When set, each cycle ships the full batch
# (metrics, costs, recommendations, health, events) to your server and dispatches
# the events it returns through the channels below. Omit it to stay fully local.
# api:
#   url: https://api.example.com/ingest
#   api_key: "REDACTED"          # secret — keep this YAML readable only by the agent
#   timeout_seconds: 10

channels:
  log:                      # always on
    repeat_hours: 3
    min_severity: info
  # slack:
  #   webhook_url: https://hooks.slack.com/services/XXX/YYY/ZZZ
  #   min_severity: warn
  #   repeat_hours: 24
  # discord:
  #   webhook_url: https://discord.com/api/webhooks/XXX/YYY
  # teams:
  #   webhook_url: https://XXX.environment.api.powerplatform.com/...&sig=YYY
  # telegram:
  #   bot_token: "123456:ABC-DEF..."
  #   chat_id: "-1001234567890"
  # resolve_after_cycles: 2   # warn/critical gone this many cycles -> a "resolved" line, 0 = off
  # destinations:             # named extra channels, only reached through a route
  #   payments:
  #     slack: {webhook_url: https://hooks.slack.com/services/AAA/BBB/CCC}
  # routing:                  # first match wins, no match -> the channels above, log gets all
  #   owner_tags: [team, owner]
  #   routes:
  #     - match: {owner: payments}    # also kind, account, cloud, place. globs ok
  #       to: [payments]
"""


def config_path() -> Path:
    """The resolved config file path ($CLONT_CONFIG or ./clont.yaml)."""
    return Path(os.environ.get("CLONT_CONFIG", DEFAULT_CONFIG_PATH))


def ensure() -> Path:
    """Write a default config file if none exists yet. Returns the path.
     A failure to write (read-only filesystem) is logged
    """
    path = config_path()
    if path.is_file():
        return path
    if any(os.environ.get(host_env, "").strip() for _, host_env, _ in _ENV_SITES):
        # the env is the config, a file of commented out lines only raises questions
        return path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_CONFIG_YAML)
        log.info("wrote default config to %s", path)
    except OSError as exc:
        log.warning("could not write default config to %s: %s", path, exc)
    return path


def _site_from_env(
    kind: str, host_env: str, user_env: str, password_env: str, insecure_env: str, ca_env: str
) -> OnPremSite | None:
    host = os.environ.get(host_env, "").strip()
    if not host:
        return None
    user = os.environ.get(user_env, "").strip()
    missing = [
        name
        for name, value in ((user_env, user), (password_env, os.environ.get(password_env, "")))
        if not value
    ]
    if missing:
        raise ConfigError(f"{host_env} is set but {', '.join(missing)} is not")
    insecure = os.environ.get(insecure_env, "").strip().lower() in ("1", "true", "yes")
    endpoint, port = _host_port(host, host_env)
    inventory = InventoryConfig(
        kind=kind,
        endpoint=endpoint,
        username=user,
        password_env=password_env,  # never copied into the config
        verify_ssl=not insecure,
        ca_bundle=os.environ.get(ca_env) or None,
        # no port: the kind's own, 443 or 8006
        **({} if port is None else {"port": port}),
    )
    return OnPremSite.with_default_card(inventory)


def _host_port(value: str, name: str) -> tuple[str, int | None]:
    """`host`, `host:port` or `[v6]:port`, a pasted https:// and trailing / dropped"""
    host = value.removeprefix("https://").rstrip("/")
    port: str | None = None
    if host.startswith("["):
        inner, _, rest = host[1:].partition("]")
        host, port = inner, rest.removeprefix(":") or None
    elif host.count(":") == 1:
        host, port = host.split(":")
    if not host or "/" in host:
        raise ConfigError(f"{name}={value!r} is not a host or host:port")
    if port is None:
        return host, None
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ConfigError(f"{name}={value!r}: {port!r} is not a port")
    return host, int(port)


def vsphere_from_env() -> OnPremSite | None:
    """one site from CLONT_VSPHERE_*, default rate card. none when the host is unset"""
    return _site_from_env(
        "vsphere",
        VSPHERE_HOST_ENV,
        VSPHERE_USER_ENV,
        VSPHERE_PASSWORD_ENV,
        VSPHERE_INSECURE_ENV,
        VSPHERE_CA_BUNDLE_ENV,
    )


def pve_from_env() -> OnPremSite | None:
    """one proxmox cluster from CLONT_PVE_*, default rate card. none when the host is unset"""
    return _site_from_env(
        "proxmox",
        PVE_HOST_ENV,
        PVE_USER_ENV,
        PVE_PASSWORD_ENV,
        PVE_INSECURE_ENV,
        PVE_CA_BUNDLE_ENV,
    )


# alias, the host variable, the reader. the env names one site of each kind at most
_ENV_SITES = (
    (ENV_SITE_ALIAS, VSPHERE_HOST_ENV, vsphere_from_env),
    (ENV_PVE_ALIAS, PVE_HOST_ENV, pve_from_env),
)


def aws_from_env() -> AWSConfig | None:
    """one account on whatever the default credential chain finds, no role. none without creds"""
    if os.environ.get(AWS_CURRENT_CREDS_ENV, "").strip().lower() in _OFF:
        return None
    import botocore.session  # only here, config loads must not pay for botocore otherwise

    try:
        creds = botocore.session.get_session().get_credentials()
    except Exception as exc:  # noqa: BLE001 - a broken profile is no aws, not a crash
        log.warning("aws credentials lookup failed: %s", exc)
        return None
    if creds is None:
        return None
    regions = [r.strip() for r in os.environ.get(AWS_REGIONS_ENV, "").split(",") if r.strip()]
    aws = AWSConfig(regions=regions)
    aws._from_env = True
    return aws


def _first_run(config: Config) -> bool:
    """the yaml names no cloud at all. a configured deployment never grows an account by itself"""
    return not (config.aws or config.onprem or config.kubernetes)


def load() -> Config:
    """Load the yaml, plus a vcenter, a proxmox cluster and the current aws creds from env
    when the yaml has none"""
    config = Config()
    extra: dict[str, object] = {}
    sites: dict[str, OnPremSite] = {}
    for alias, host_env, read in _ENV_SITES:
        if not os.environ.get(host_env, "").strip():
            continue
        if config.onprem:
            log.warning("onprem is set in %s, %s and friends ignored", config_path(), host_env)
            continue
        site = read()
        log.warning(
            "onprem.%s from %s at %s: priced with the default rate card, not your real costs",
            alias,
            host_env,
            site.inventory.endpoint,
        )
        sites[alias] = site
    if sites:
        extra["onprem"] = sites
    if _first_run(config):
        aws = aws_from_env()
        if aws is not None:
            log.warning(
                "aws.%s from the current aws credentials, no role assumed (%s=0 turns it off)",
                ENV_AWS_ALIAS,
                AWS_CURRENT_CREDS_ENV,
            )
            extra["aws"] = {ENV_AWS_ALIAS: aws}
    # init wins over yaml, and the yaml has none of these to clash with
    return Config(**extra) if extra else config
