"""Cost collector protocol.

Each finops service module implements one collector and registers it via
`@register("finops", Cloud.X, "service")`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from clont.core.models import Cloud, Period
from clont.finops.models import CostRecord, Recommendation
from clont.providers.base import Provider


@dataclass(frozen=True, slots=True)
class FinOpsTuning:
    """Operator-tunable thresholds shared across finops collectors.

    """

    idle_cpu_pct: float = 5.0              # avg CPU % below which a resource is idle
    idle_lookback_days: int = 14           # trailing window the averages span
    idle_rds_max_connections: float = 1.0  # avg DB connections below which RDS is idle
    snapshot_max_age_days: int = 90        # snapshots older than this are "old"
    ami_unlaunched_days: int = 120         # no launch this long before an ami can be an orphan
    ami_min_age_days: int = 30             # an image younger than this is never an orphan
    ami_keep: tuple[str, ...] = ()         # ami ids the operator pins, never orphans
    s3_multipart_min_age_days: int = 7     # incomplete uploads older than this are abandoned
    s3_cold_min_gb: float = 100.0          # standard-class buckets below this aren't worth a transition
    ri_sp_min_utilization: float = 90.0    # commitment used below this % -> wasted spend
    ri_sp_min_coverage: float = 70.0       # eligible spend covered below this % -> opportunity
    # dynamodb billing mode, read off the bill's own usage amounts
    ddb_target_utilization: float = 0.7    # load the modelled provisioned capacity would run at
    ddb_min_hours: float = 72.0            # shorter windows can't show whether traffic is steady
    ddb_min_savings_pct: float = 25.0      # margin that survives the peaks cur can't show
    ddb_min_savings_usd: float = 5.0       # per month; below this the switch isn't worth the risk
    # on-prem waste. priced off the operator's own card, so the floor is their money
    onprem_min_savings_usd: float = 1.0        # per finding per month, below it is noise
    onprem_unaccounted_min_gib: float = 100.0  # datastore space no vm claims
    onprem_unaccounted_min_pct: float = 10.0   # ...and as a share of used space, both must pass
    onprem_layout_max_lag_minutes: float = 10.0  # older running vm layouts get checked against the disk
    onprem_thin_overcommit_ratio: float = 1.5  # thin promises over capacity before it is a risk
    # idle takes `idle_cpu_pct` from the aws side and adds ram: a cache runs 2% cpu at 90%
    # ram, and "switch it off" is wrong advice for it
    onprem_idle_ram_pct: float = 20.0          # p95 ram below which a running vm is idle
    onprem_rightsize_target_pct: float = 70.0  # headroom left over the p95 when shrinking
    onprem_snapshot_max_days: float = 3.0      # vm snapshot age that is a finding, vmware: 72h
    onprem_gc_min_age_days: float = 7.0        # a datastore file younger than this is live
    onprem_gc_keep: tuple[str, ...] = ()       # datastore paths the operator pins, never garbage
    onprem_backup_orphan_days: float = 7.0     # a gone guest's newest backup this old is a finding
    # kubernetes: the findings only a cluster view makes visible. the savings floor and the
    # headroom target are the on-prem ones on purpose — a node is a vm in another spelling
    k8s_pool_unrequested_pct: float = 25.0   # pool capacity no pod asked for before it is a finding
    k8s_overcommit_ratio: float = 1.25       # hypervisor vcpu overcommit that makes it a double one
    k8s_claim_min_gib: float = 10.0          # a pvc smaller than this is noise
    k8s_claim_min_age_days: float = 7.0      # younger than this is a deploy in progress
    nonprod_tags: dict[str, tuple[str, ...]] = field(default_factory=dict)  # tag key -> non-prod values
    required_tags: tuple[str, ...] = ()    # tag keys every cost-bearing resource must carry
    agent_tag_keys: tuple[str, ...] = ()   # tag keys that name an agent; empty = agent spend off
    agent_idle_days: int = 14              # floor with no token rows this long is idle
    allow_cost_explorer: bool = False      # off = the billed ce:GetCostAndUsage is never called
    # off = the CloudWatch idle detectors stay quiet and idle advice comes from
    # Compute Optimizer instead; GetMetricData bills per metric requested
    allow_cloudwatch_metrics: bool = False


class CostCollector(Protocol):
    cloud: Cloud
    service: str

    # How often the agent actually calls this collector. Collectors are
    # duck-typed through `registry` and don't inherit this Protocol, so these
    # are documentation — the runner reads them with getattr and falls back to
    # the operator's finops.collect_interval_seconds / recommend_interval_seconds.
    collect_every_seconds: int
    recommend_every_seconds: int

    def __init__(self, provider: Provider, tuning: FinOpsTuning | None = None) -> None: ...

    def collect(self, period: Period) -> list[CostRecord]:
        """Return cost records for the given period."""
        ...

    def recommendations(self, period: Period) -> list[Recommendation]:
        """Return optimization suggestions (may be empty)."""
        ...
