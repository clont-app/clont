"""Build a ready-to-run Agent from validated config."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import clont.finops.aws
import clont.monitoring.aws
from clont import channels
from clont.agent.heartbeat import Heartbeat
from clont.agent.runner import Agent
from clont.api.uplink import ApiUplink
from clont.core.config import AWSConfig, Config, MetricsConfig
from clont.core.errors import AuthError, ConfigError
from clont.core.logging import get_logger
from clont.core.models import Cloud
from clont.events.models import Event
from clont.finops.aws import cur_setup
from clont.finops.base import FinOpsTuning
from clont.finops.k8s.source import KubernetesSource
# the module, not the package: `core.config` already imports the onprem config models, so
# registering from the package __init__ would drag the collectors into every config load
from clont.finops.onprem import costs as _onprem_costs  # noqa: F401 - for registration
from clont.finops.onprem import waste as _onprem_waste  # noqa: F401 - for registration
from clont.finops.onprem.config import OnPremSite
from clont.monitoring.base import PER_METRIC_USD, MetricsPolicy
from clont.providers.aws import organizations
from clont.providers.aws.owners import OwnerLookup
from clont.providers.aws.provider import AWSProvider
from clont.providers.base import Provider
from clont.providers.onprem.provider import OnPremProvider, pdm_remotes

log = get_logger("clont.bootstrap")


def _log_cost_source(alias: str, cur, allow_cost_explorer: bool) -> None:
    """Say once, at startup, where this account's spend will come from."""
    if cur is not None:
        log.info("%s: spend from CUR s3://%s/%s", alias, cur.bucket, cur.prefix)
    elif allow_cost_explorer:
        log.warning("%s: spend from Cost Explorer — billed $0.01 per cycle", alias)
    else:
        log.warning(
            "%s: no spend data — no cur export found; create one or set aws.%s.cur",
            alias,
            alias,
        )


def _find_cur(provider: AWSProvider, config: Config) -> Event | None:
    """Fill in a cur the yaml left out; a notice when agents run with no bill at all."""
    try:
        if provider.cur is None:
            found = cur_setup.discover(provider)
            if found is not None:
                provider.use_cur(found)
    except Exception as exc:  # noqa: BLE001 - a lookup must not cost the account
        log.warning("%s: cur lookup failed: %s", provider.alias, exc)
    _log_cost_source(provider.alias, provider.cur, config.finops.allow_cost_explorer)
    if provider.cur is not None:
        return None
    try:
        signs = cur_setup.agent_signs(provider, tuple(config.finops.agent_tag_keys))
    except Exception as exc:  # noqa: BLE001 - same
        log.warning("%s: agent check failed: %s", provider.alias, exc)
        return None
    if not signs:
        return None  # no agents, nothing to nag about
    event = cur_setup.notice(provider.alias, signs)
    log.warning("%s\n%s", event.title, event.message)
    return event


def _build_metrics_policy(cfg: MetricsConfig) -> MetricsPolicy | None:
    """The CloudWatch budget, or None when the operator hasn't opted in.

    Says out loud what the choice costs — or what it costs you in coverage, since
    the anomaly/threshold/forecast detectors have no other input.
    """
    if not cfg.enabled:
        log.warning(
            "cloudwatch metrics off — anomaly, threshold and disk-full forecast "
            "detection are inert; set monitoring.metrics.enabled (billed per metric)"
        )
        return None
    log.warning(
        "cloudwatch metrics on: up to %d metrics/cycle (~$%.3f per cycle)",
        cfg.max_metrics_per_cycle,
        cfg.max_metrics_per_cycle * PER_METRIC_USD,
    )
    return MetricsPolicy(
        services=frozenset(cfg.services),
        metrics=frozenset(cfg.metrics),
        period_seconds=cfg.period_seconds,
        max_per_cycle=cfg.max_metrics_per_cycle,
    )


def _authenticate(alias: str, aws: AWSConfig) -> AWSProvider | None:
    provider = AWSProvider(alias, aws)
    try:
        provider.authenticate()  # RO role assumption
    except Exception as exc:  # noqa: BLE001 - isolate one bad account
        log.warning("skipping account %s: %s", alias, exc)
        return None
    if provider.current_creds:
        _check_permissions(provider)
    return provider


def _check_permissions(provider: AWSProvider) -> None:
    """a first-run identity is whatever the visitor has, so say up front what it can't read"""
    try:
        provider.denied = provider.preflight()
    except Exception as exc:  # noqa: BLE001 - a probe failing must not cost the scan
        log.warning("%s: permission check failed: %s", provider.alias, exc)
        return
    if provider.denied:
        log.warning(
            "%s: current credentials lack %s, those checks are skipped",
            provider.alias,
            ", ".join(provider.denied),
        )


def _onprem_providers(sites: dict[str, OnPremSite]) -> list[Provider]:
    """One provider per site that has somewhere to read from.

    A site priced but not yet connected is normal — the card can be written before anyone
    hands over a read-only account — so it is a warning and not a failure. Same isolation
    as aws: one unreachable vcenter does not take the rest of the floor down.
    """
    providers: list[Provider] = []
    down: list[str] = []
    for alias, site in sites.items():
        if site.inventory is None:
            log.warning("onprem %s: priced but no inventory block, nothing will be collected", alias)
            # its arrays may be ours too, and nothing says what's on them
            down.append(alias)
            continue
        members: list[tuple[str, str | None]] = [(alias, None)]
        if site.inventory.pdm:
            try:
                names = pdm_remotes(site.inventory)
            except Exception as exc:  # noqa: BLE001 - isolate one bad site
                log.warning("skipping onprem site %s: pdm not read: %s", alias, exc)
                down.append(alias)
                continue
            if not names:
                log.warning("skipping onprem site %s: pdm has no pve remote to read", alias)
                down.append(alias)
                continue
            # vmid 100 is in every cluster, each remote is a site of its own
            members = [(f"{alias}/{name}", name) for name in names]
        up: list[OnPremProvider] = []
        for name, remote in members:
            provider = OnPremProvider(name, site, remote=remote)
            provider.backup_elsewhere = _backups_elsewhere(alias, sites)
            try:
                provider.authenticate()
            except Exception as exc:  # noqa: BLE001 - isolate one bad site
                log.warning("skipping onprem site %s: %s", name, exc)
                down.append(name)
                continue
            up.append(provider)
        for provider in up:
            # the remotes of one pdm have one card between them
            provider.beside = tuple(other for other in up if other is not provider)
            provider.beside_down = len(up) < len(members)
        providers.extend(up)
    _link_peers(providers, down)
    return providers


def _backups_elsewhere(
    alias: str, sites: dict[str, OnPremSite]
) -> tuple[tuple[str, str, bool], ...]:
    """(store, namespace, has a card for it) the other sites name as theirs on this site's
    backup server. off the config, so one that is down today keeps them"""
    ours = sites[alias].backup
    out: set[tuple[str, str, bool]] = set()
    for other, site in sites.items():
        theirs = site.backup
        if other == alias or ours is None or theirs is None:
            continue
        if (theirs.endpoint.lower(), theirs.port) == (ours.endpoint.lower(), ours.port):
            card = theirs.rate_card is not None
            out |= {(st, ns, card) for st in theirs.datastores or [""] for ns in theirs.namespaces}
    return tuple(sorted(out))


def _link_peers(providers: list[Provider], down: list[str]) -> None:
    """every site sees the others' vms, so an array two vcenters share keeps both sides'
    files live in datastore gc. a site that didn't come up is a peer that can't be read"""
    for provider in providers:
        attach = getattr(provider, "attach_peer", None)
        if attach is None:
            continue
        for other in providers:
            if other is not provider:
                read = getattr(other, "peer_inventory", None) or other.inventory
                attach(other.alias, read)
        for alias in down:
            attach(alias, _unreachable(f"onprem site {alias}"))


def _unreachable(what: str) -> Callable[[], Any]:
    def read() -> Any:
        raise ConfigError(f"{what} did not come up")

    return read


def _tuning(config: Config) -> FinOpsTuning:
    """The one `FinOpsTuning` the cycle runs on.

    Built here rather than inline in the `Agent(...)` call because the k8s sources need the
    same knobs — `rightsize-workload` is the `rightsize-vm` arithmetic, so a second copy of
    the thresholds is a second answer waiting to happen.
    """
    return FinOpsTuning(
        idle_cpu_pct=config.finops.idle_cpu_pct,
        idle_lookback_days=config.finops.idle_lookback_days,
        idle_rds_max_connections=config.finops.idle_rds_max_connections,
        snapshot_max_age_days=config.finops.snapshot_max_age_days,
        ami_unlaunched_days=config.finops.ami_unlaunched_days,
        ami_min_age_days=config.finops.ami_min_age_days,
        ami_keep=tuple(config.finops.ami_keep),
        onprem_min_savings_usd=config.finops.onprem_min_savings_usd,
        onprem_unaccounted_min_gib=config.finops.onprem_unaccounted_min_gib,
        onprem_unaccounted_min_pct=config.finops.onprem_unaccounted_min_pct,
        onprem_layout_max_lag_minutes=config.finops.onprem_layout_max_lag_minutes,
        onprem_thin_overcommit_ratio=config.finops.onprem_thin_overcommit_ratio,
        onprem_idle_ram_pct=config.finops.onprem_idle_ram_pct,
        onprem_rightsize_target_pct=config.finops.onprem_rightsize_target_pct,
        onprem_snapshot_max_days=config.finops.onprem_snapshot_max_days,
        onprem_gc_min_age_days=config.finops.onprem_gc_min_age_days,
        onprem_gc_keep=tuple(config.finops.onprem_gc_keep),
        onprem_backup_orphan_days=config.finops.onprem_backup_orphan_days,
        k8s_pool_unrequested_pct=config.finops.k8s_pool_unrequested_pct,
        k8s_overcommit_ratio=config.finops.k8s_overcommit_ratio,
        k8s_claim_min_gib=config.finops.k8s_claim_min_gib,
        k8s_claim_min_age_days=config.finops.k8s_claim_min_age_days,
        s3_multipart_min_age_days=config.finops.s3_multipart_min_age_days,
        s3_cold_min_gb=config.finops.s3_cold_min_gb,
        ri_sp_min_utilization=config.finops.ri_sp_min_utilization,
        ri_sp_min_coverage=config.finops.ri_sp_min_coverage,
        nonprod_tags={k: tuple(v) for k, v in config.finops.nonprod_tags.items()},
        required_tags=tuple(config.finops.required_tags),
        agent_tag_keys=tuple(config.finops.agent_tag_keys),
        agent_idle_days=config.finops.agent_idle_days,
        allow_cost_explorer=config.finops.allow_cost_explorer,
        allow_cloudwatch_metrics=config.finops.allow_cloudwatch_metrics,
    )


def _k8s_sources(
    config: Config, providers: list[Provider], tuning: FinOpsTuning
) -> list[KubernetesSource]:
    """One source per cluster whose pricing provider came up, each one mapped at startup.

    The mapping is logged here because "how many of my nodes can clont price" is what an
    operator has to see *before* any report exists — a cluster that maps nothing is a
    `priced_by` pointing at the wrong site, and learning that from the first digest is a day
    late. One unreachable cluster is isolated the way one unreachable vcenter is.
    """
    by_alias = {provider.alias: provider for provider in providers}
    sources: list[KubernetesSource] = []
    for name, cluster in config.kubernetes.items():
        provider = by_alias.get(cluster.priced_by)
        if provider is None:
            # the alias is configured — the validator checked that — so it just did not come up
            log.warning("kubernetes %s: %s is not available, nothing prices it", name, cluster.priced_by)
            continue
        source = KubernetesSource(
            name, cluster, provider, tuning=tuning, pass_ttl_seconds=cluster.pass_ttl_seconds
        )
        attach = getattr(provider, "attach_guest", None)
        try:
            log.info("kubernetes %s", source.mapping().summary())
        except Exception as exc:  # noqa: BLE001 - isolate one bad cluster
            log.warning("skipping kubernetes cluster %s: %s", name, exc)
            if attach is not None:
                # its disks are on this iron all the same, the site has to know nobody can
                # say which
                attach(name, _unreachable(f"kubernetes cluster {name}"))
            continue
        # the site's storage gap counts this cluster's volumes as space no vm accounts for,
        # so the cluster has to be able to say "those are mine" before the waste pass runs
        if attach is not None:
            attach(name, source.guest_storage)
        sources.append(source)
    return sources


def _member_configs(payer: AWSProvider, aws: AWSConfig) -> list[tuple[str, AWSConfig]]:
    """One (alias, config) per org member account to fan out to.

    The role arn is derived from the member's account id and the shared role
    name. Members inherit the payer's regions and external id but never its
    `cur`: spend comes from the payer's report, so a member reading it as well
    would count every line twice.
    """
    members = aws.members
    if members is None:
        return []
    wanted = set(members.include)
    skip = set(members.exclude) | {payer.account_id or ""}
    out: list[tuple[str, AWSConfig]] = []
    for account in organizations.accounts(payer):
        if account.id in skip or (wanted and account.id not in wanted):
            continue
        if account.status != "ACTIVE":  # suspended or closing: nothing to read
            continue
        out.append(
            (
                account.alias,
                aws.model_copy(
                    update={
                        "role_arn": f"arn:aws:iam::{account.id}:role/{members.role_name}",
                        "cur": None,
                        "members": None,
                    }
                ),
            )
        )
    if not out:
        log.warning(
            "%s: members.role_name is set but no member account was discovered — "
            "the role needs organizations:ListAccounts on the payer",
            payer.alias,
        )
    return out


def _owners(config: Config, providers: list[Provider]) -> OwnerLookup | None:
    """aws owner tags, only read when some route matches on owner"""
    routing = config.channels.routing
    if not any("owner" in route.match for route in routing.routes):
        return None
    aws = [p for p in providers if p.cloud == Cloud.AWS]
    return OwnerLookup(aws, routing.owner_tags) if aws else None


def build_agent(config: Config) -> Agent:
    """Construct authenticated providers + channels.

    Each account is authenticated independently: a bad role is logged and
    skipped so one stale account can't take the whole fleet down. If accounts
    are configured but none authenticate, we abort rather than run blind.
    """
    providers: list[Provider] = []
    members: list[tuple[str, AWSConfig]] = []
    notices: list[Event] = []
    for alias, aws in config.aws.items():
        provider = _authenticate(alias, aws)
        if provider is None:
            continue
        notice = _find_cur(provider, config)
        if notice is not None:
            notices.append(notice)
        providers.append(provider)
        members.extend(_member_configs(provider, aws))

    # discovered accounts come second on purpose: an account also named in the
    # YAML keeps that entry, with its own alias and its own cur. aliases and ids
    # are tracked apart so an alias spelled like an id can't collide, and an
    # unknown id never stands in for another one
    aliases = {p.alias for p in providers}
    ids = {p.account_id for p in providers if p.account_id}
    for alias, aws in members:
        if alias in aliases:
            continue
        provider = _authenticate(alias, aws)
        if provider is None or (provider.account_id and provider.account_id in ids):
            continue
        log.info("member account %s (%s) discovered", alias, provider.account_id)
        providers.append(provider)
        aliases.add(alias)
        if provider.account_id:
            ids.add(provider.account_id)

    # an account picked up from the env is a guess, so it failing is a warning, not a stop
    if any(not aws.from_env for aws in config.aws.values()) and not providers:
        raise AuthError("no configured accounts could be authenticated")

    # after the aws check on purpose: a live vcenter must not make a floor of dead roles
    # look like a working fleet
    onprem = _onprem_providers(config.onprem)
    if not onprem and any(site.inventory is not None for site in config.onprem.values()):
        raise AuthError("no configured on-prem site could be reached")
    providers.extend(onprem)

    # nodes are placed on the iron above, so this runs last: the namespace split divides
    # what those providers collect, and it needs them up first
    finops_tuning = _tuning(config)
    k8s_sources = _k8s_sources(config, providers, finops_tuning)

    uplink = (
        ApiUplink(config.api.url, config.api.api_key, timeout=config.api.timeout_seconds)
        if config.api is not None
        else None
    )

    return Agent(
        providers,
        channels.build(config.channels),
        owners=_owners(config, providers),
        resolve_after_cycles=config.channels.resolve_after_cycles,
        interval_seconds=config.interval_seconds,
        lookback_days=config.lookback_days,
        spend_baseline_days=config.finops.spend_baseline_days,
        spend_spike_pct=config.finops.spend_spike_pct,
        spend_min_dollars=config.finops.spend_min_dollars,
        budgets=config.finops.budgets,
        budget_warn_pct=config.finops.budget_warn_pct,
        forecast_alpha=config.finops.forecast_alpha,
        finops_tuning=finops_tuning,
        showback_unattributed_pct=config.finops.showback_unattributed_pct,
        k8s_unrequested_pct=config.finops.k8s_unrequested_pct,
        k8s_sources=k8s_sources,
        transfer_spend_pct=config.finops.transfer_spend_pct,
        agent_floor_pct=config.finops.agent_floor_pct,
        agent_min_dollars=config.finops.agent_min_dollars,
        agent_cache_min_share_pct=config.finops.agent_cache_min_share_pct,
        anomaly_sigma=config.monitoring.anomaly_sigma,
        anomaly_min_points=config.monitoring.anomaly_min_points,
        free_storage_min_pct=config.monitoring.free_storage_min_pct,
        disk_used_max_pct=config.monitoring.disk_used_max_pct,
        cpu_credit_min_balance=config.monitoring.cpu_credit_min_balance,
        swap_usage_max_mb=config.monitoring.swap_usage_max_mb,
        disk_full_forecast_days=config.monitoring.disk_full_forecast_days,
        # only aws has these, a proxmox or vmware user never opted out of anything
        metrics=_build_metrics_policy(config.monitoring.metrics) if config.aws else None,
        metrics_interval_seconds=config.monitoring.metrics.collect_every_seconds,
        collect_interval_seconds=config.finops.collect_interval_seconds,
        recommend_interval_seconds=config.finops.recommend_interval_seconds,
        uplink=uplink,
        notices=notices,
        heartbeat=(
            Heartbeat(config.heartbeat.every_hours, config.heartbeat.ping_url)
            if config.heartbeat.every_hours or config.heartbeat.ping_url
            else None
        ),
    )
