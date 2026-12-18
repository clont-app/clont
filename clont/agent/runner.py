"""The agent loop: collect from RO providers, detect events, dispatch to channels."""

from __future__ import annotations

import time
from datetime import date, timedelta
from typing import Callable

from clont.agent.cadence import (
    DEFAULT_COLLECT_SECONDS,
    DEFAULT_RECOMMEND_SECONDS,
    Due,
    ttl_for,
)
from clont.agent.heartbeat import Heartbeat
from clont.api.uplink import ApiUplink, Batch
from clont.channels.base import Channel
from clont.channels.routing import Router
from clont.core import registry
from clont.core.logging import get_logger
from clont.core.config import BudgetRule
from clont.core.models import Period
from clont.events.detectors import (
    AgentSpendDetector,
    BudgetDetector,
    CapacityForecastDetector,
    DataTransferDetector,
    HealthDetector,
    MetricAnomalyDetector,
    NamespaceShowbackDetector,
    RecommendationDetector,
    ShowbackDetector,
    SpendDigestDetector,
    SpendForecastDetector,
    SpendSpikeDetector,
    ThresholdRuleDetector,
)
from clont.events.models import Event
from clont.finops.base import FinOpsTuning
from clont.finops.k8s.source import KubernetesSource
from clont.monitoring.base import MetricsPolicy
from clont.providers.aws.owners import OwnerLookup
from clont.providers.base import Provider

log = get_logger("clont.agent")


def _key(rec) -> tuple:
    return (rec.cloud, rec.service, rec.kind, rec.resource.resource_id, rec.resource.alias)


def _dedupe(recs: list, seen_in: list) -> list:
    """Drop recs already produced this cycle for the same resource.

    Two collectors can legitimately reach the same conclusion — Compute Optimizer
    and the CloudWatch fallback both report idle EC2 — and without this the
    operator gets the finding twice.
    """
    seen = {_key(r) for r in seen_in}
    out = []
    for rec in recs:
        k = _key(rec)
        if k in seen:
            continue
        seen.add(k)
        out.append(rec)
    return out


class Agent:
    """Ties providers, detectors and channels together into a cycle.

    One cycle: for every provider, run each registered collector, feed its
    output through the detectors, and hand every event to its routed channels — each
    channel decides whether to deliver based on its own severity gate and
    repeat throttle. A failing collector or channel is logged and skipped — it
    must not take down the loop.
    """

    def __init__(
        self,
        providers: list[Provider],
        channels: list[Channel] | Router,
        *,
        interval_seconds: int = 300,
        lookback_days: int = 1,
        spend_baseline_days: int = 28,
        spend_spike_pct: float = 50.0,
        spend_min_dollars: float = 1.0,
        budgets: list[BudgetRule] | None = None,
        budget_warn_pct: float = 80.0,
        forecast_alpha: float = 0.5,
        finops_tuning: FinOpsTuning | None = None,
        showback_unattributed_pct: float = 20.0,
        k8s_unrequested_pct: float = 50.0,
        k8s_sources: list[KubernetesSource] | None = None,
        transfer_spend_pct: float = 15.0,
        agent_floor_pct: float = 40.0,
        agent_min_dollars: float = 1.0,
        agent_cache_min_share_pct: float = 10.0,
        anomaly_sigma: float = 3.0,
        anomaly_min_points: int = 6,
        free_storage_min_pct: float = 10.0,
        disk_used_max_pct: float = 90.0,
        cpu_credit_min_balance: float = 20.0,
        swap_usage_max_mb: float = 50.0,
        disk_full_forecast_days: float = 14.0,
        metrics: MetricsPolicy | None = None,
        metrics_interval_seconds: int | None = None,
        collect_interval_seconds: int = DEFAULT_COLLECT_SECONDS,
        recommend_interval_seconds: int = DEFAULT_RECOMMEND_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        uplink: ApiUplink | None = None,
        notices: list[Event] | None = None,
        heartbeat: Heartbeat | None = None,
        resolve_after_cycles: int = 2,
        owners: OwnerLookup | None = None,
    ) -> None:
        self._providers = providers
        # only the daemon loop beats, a one-off scan is not a sign of life
        self._heartbeat = heartbeat
        # a plain list is a router with no routes: every channel gets every event
        self._router = channels if isinstance(channels, Router) else Router(channels)
        # aws owner tags for routing, none unless a route matches on owner
        self._owners = owners
        # setup hints found at startup, sent with the first cycle and never again
        self._notices = list(notices or [])
        # one-shot by design, their absence next cycle is not a fix
        self._notice_keys = {n.key for n in self._notices}
        self._resolve_after = resolve_after_cycles
        self._uplink = uplink
        # None = CloudWatch metric collection is off, so the metric detectors
        # below never see a point. Health checks are unaffected (they're free).
        self._metrics = metrics
        self._interval = interval_seconds
        # collectors are polled far less often than the loop ticks; see cadence.py
        self._due = Due(clock)
        self._collect_interval = collect_interval_seconds
        self._recommend_interval = recommend_interval_seconds
        self._metrics_interval = metrics_interval_seconds
        self._lookback = lookback_days
        self._spend_baseline_days = spend_baseline_days
        self._finops_tuning = finops_tuning or FinOpsTuning()
        self._finops_detectors = [RecommendationDetector()]
        self._finops_cost_detectors = [
            SpendDigestDetector(),
            SpendSpikeDetector(spend_spike_pct, spend_min_dollars),
            SpendForecastDetector(forecast_alpha),
            BudgetDetector(budgets or [], budget_warn_pct, forecast_alpha),
            # same keys tag hygiene mandates: what must be tagged is what gets shown back
            ShowbackDetector(self._finops_tuning.required_tags, showback_unattributed_pct),
            DataTransferDetector(transfer_spend_pct, spend_min_dollars),
            # no agent tag keys -> emits nothing
            AgentSpendDetector(
                self._finops_tuning.agent_tag_keys,
                agent_floor_pct,
                agent_min_dollars,
                agent_cache_min_share_pct,
            ),
        ]
        self._k8s_sources = k8s_sources or []
        # same keys as the tag showback: a namespace label `team` answers the question an
        # aws `team` tag answers, and the operator reads one table
        self._k8s_detector = NamespaceShowbackDetector(
            k8s_unrequested_pct, self._finops_tuning.required_tags
        )
        self._monitoring_detectors = [HealthDetector()]
        self._monitoring_metric_detectors = [
            MetricAnomalyDetector(anomaly_sigma, anomaly_min_points),
            ThresholdRuleDetector(
                free_storage_min_pct,
                disk_used_max_pct,
                cpu_credit_min_balance,
                swap_usage_max_mb,
            ),
            CapacityForecastDetector(disk_full_forecast_days),
        ]


    @property
    def providers(self) -> list[Provider]:
        return list(self._providers)

    def _period(self) -> Period:
        today = date.today()
        return Period(start=today - timedelta(days=self._lookback), end=today)

    def _cost_period(self) -> Period:
        # End at *yesterday*, the last complete day: today's billing data is
        # partial/estimated and would under-report the digest and mask spikes.
        # Window is `spend_baseline_days` prior days + that anchor day, but always
        # reaches back to the 1st so the same single pull covers the full
        # month-to-date the forecast + budget detectors need (late in the month
        # the trailing window alone would miss the first days).
        end = date.today() - timedelta(days=1)
        start = min(end - timedelta(days=self._spend_baseline_days), end.replace(day=1))
        return Period(start=start, end=end)

    def collect_events(self) -> list[Event]:
        return self._collect_batch().events

    def _collect_batch(self, force: bool = False) -> Batch:
        """Run every collector once per provider, gathering the cycle's raw data
        and the events its detectors fire into a single `Batch`.

        The raw data (metrics/costs/recommendations/health) is what the API
        uplink ships.
        """
        period = self._period()
        batch = Batch()
        if self._metrics is not None:
            self._metrics.reset()  # fresh CloudWatch budget for this cycle
        for provider in self._providers:
            self._finops_collect(provider, period, batch, force)
            self._monitoring_collect(provider, period, batch, force)
        self._k8s_showback(batch)
        return batch

    def _k8s_showback(self, batch: Batch) -> None:
        """Split this cycle's spend by namespace, per cluster, and find what it over-holds.

        Last on purpose: every half divides `batch.costs`, so every pricing provider has to
        have collected first. None of them adds a cost record of its own — a namespace table
        that contributed spend would double-count the vms it is made of.

        The split and the findings are isolated from each other: a cluster with no metrics
        source still gets its namespace table, and a failed findings pass must not cost the
        operator the split.
        """
        reports = []
        for source in self._k8s_sources:
            try:
                reports.append(source.namespaces(batch.costs))
            except Exception as exc:  # noqa: BLE001 - one cluster must not kill the cycle
                self._record_error(batch, f"kubernetes {source.name} namespaces", exc)
            try:
                recs = _dedupe(source.recommendations(batch.costs), batch.recommendations)
            except Exception as exc:  # noqa: BLE001
                self._record_error(batch, f"kubernetes {source.name} findings", exc)
                continue
            batch.recommendations.extend(recs)
            for detector in self._finops_detectors:
                batch.events.extend(detector.detect(recs))
        batch.events.extend(self._k8s_detector.detect(reports))

    @staticmethod
    def _record_error(batch: Batch, what: str, exc: Exception) -> None:
        """Log a swallowed collector failure and keep it on the batch."""
        log.warning("%s failed: %s", what, exc)
        batch.errors.append(f"{what} failed: {exc}")

    def _finops_collect(
        self, provider: Provider, period: Period, batch: Batch, force: bool = False
    ) -> None:
        cost_period = self._cost_period()
        for cls in registry.collectors_for("finops", provider.cloud):
            collector = cls(provider, self._finops_tuning)
            # Spend (cost records -> digest + spike) and recommendations are
            # collected independently so one failing can't drop the other.
            cost_key = (provider.alias, cls.__name__, "collect")
            try:
                records = self._due.get_or_reuse(
                    cost_key,
                    ttl_for(cls, "collect_every_seconds", self._collect_interval),
                    lambda: collector.collect(cost_period),
                    force=force,
                )
            except Exception as exc:  # noqa: BLE001 - one collector must not kill the loop
                self._record_error(batch, f"finops {cls.__name__} collect", exc)
                # one throttled call must not blank the spend for the rest of the day
                records = self._due.last(cost_key)
            if records is not None:
                batch.costs.extend(records)
            # an estimate alone would read as real spend, and with a cur its
            # digest would clobber the real one (same event key)
            if records is not None and not getattr(cls, "estimate", False):
                for detector in self._finops_cost_detectors:
                    batch.events.extend(detector.detect(records))
            rec_key = (provider.alias, cls.__name__, "recommendations")
            try:
                recs = self._due.get_or_reuse(
                    rec_key,
                    ttl_for(cls, "recommend_every_seconds", self._recommend_interval),
                    lambda: collector.recommendations(period),
                    force=force,
                )
            except Exception as exc:  # noqa: BLE001
                self._record_error(batch, f"finops {cls.__name__} recommendations", exc)
                recs = self._due.last(rec_key)
            if recs is not None:
                recs = _dedupe(recs, batch.recommendations)
                batch.recommendations.extend(recs)
                for detector in self._finops_detectors:
                    batch.events.extend(detector.detect(recs))

    def _monitoring_collect(
        self, provider: Provider, period: Period, batch: Batch, force: bool = False
    ) -> None:
        for cls in registry.collectors_for("monitoring", provider.cloud):
            collector = cls(provider, self._metrics)
            # Health checks and metric-anomaly detection are independent: a
            # collector may do one, the other, or both, and one failing must not
            # drop the other.
            try:
                checks = collector.health()
            except Exception as exc:  # noqa: BLE001
                self._record_error(batch, f"monitoring {cls.__name__} health", exc)
            else:
                batch.health.extend(checks)
                for detector in self._monitoring_detectors:
                    batch.events.extend(detector.detect(checks))
            # Only some collectors expose metric series (e.g. EC2 CPU/network),
            # and those cost money — skipped entirely unless the operator opted
            # in and allowlisted this service.
            if (
                self._metrics is not None
                and self._metrics.allows(collector.service)
                and hasattr(collector, "collect")
            ):
                # a reused series costs nothing, so it must not spend the cycle's
                # metric budget either - that only moves on a real refresh
                key = (provider.alias, cls.__name__, "metrics")
                try:
                    if self._metrics_interval is None:
                        points = collector.collect(period)  # unthrottled, as before
                    else:
                        points = self._due.get_or_reuse(
                            key,
                            self._metrics_interval,
                            lambda: collector.collect(period),
                            force=force,
                        )
                except Exception as exc:  # noqa: BLE001
                    self._record_error(batch, f"monitoring {cls.__name__} collect", exc)
                    points = None if self._metrics_interval is None else self._due.last(key)
                if points is not None:
                    batch.metrics.extend(points)
                    for detector in self._monitoring_metric_detectors:
                        batch.events.extend(detector.detect(points))

    def _with_owners(self, events: list[Event]) -> list[Event]:
        if self._owners is None:
            return events
        try:
            return self._owners.enrich(events)
        except Exception as exc:  # noqa: BLE001 - owners only steer routing
            log.warning("owner lookup failed: %s", exc)
            return events

    def dispatch(self, events: list[Event]) -> int:
        """Hand every event to the channels its route picks, see channels/routing.py

        Returns the number of (event, channel) deliveries that actually went
        out this cycle.
        """
        delivered = 0
        for event in events:
            for channel in self._router.channels_for(event):
                try:
                    if channel.send(event):
                        delivered += 1
                except Exception as exc:  # noqa: BLE001 - one channel must not block others
                    log.warning("channel %s failed: %s", channel.name, exc)
        return delivered

    def _resolve(self, present: set[str]) -> int:
        resolved = 0
        # every channel, each one only resolves what it delivered itself
        for channel in self._router:
            resolve = getattr(channel, "resolve_absent", None)
            if resolve is None:
                continue
            try:
                resolved += resolve(present, self._resolve_after)
            except Exception as exc:  # noqa: BLE001 - one channel must not block others
                log.warning("channel %s resolve failed: %s", channel.name, exc)
        return resolved

    def run_once(self, force: bool = False) -> int:
        """Run a single cycle, returning the number of deliveries."""
        return self.run_cycle(force=force)[1]

    def run_cycle(self, force: bool = False) -> tuple[Batch, int]:
        """Run a single collect -> detect -> (ship) -> dispatch cycle.

        When an API uplink is configured, the cycle's full batch is shipped to
        the server and any events it returns (server-side forecasts/recommen-
        dations) are dispatched alongside the local ones.

        `force` bypasses the collector cadence cache — the ad-hoc scan must see
        today's numbers, the daemon loop must not pay for them every cycle.

        Returns the cycle's batch (so callers can summarize it) and the number
        of (event, channel) deliveries that went out.
        """
        batch = self._collect_batch(force)
        events = [*self._notices, *batch.events]
        self._notices = []
        complete = not batch.errors
        if self._uplink is not None:
            try:
                events.extend(self._uplink.ship(batch))
            except Exception as exc:  # noqa: BLE001 - the server must not break local dispatch
                log.warning("api uplink failed: %s", exc)
                complete = False
        events = self._with_owners(events)
        delivered = self.dispatch(events)
        # a failed collector says nothing about what cleared, so no resolve that cycle
        if complete:
            delivered += self._resolve({e.key for e in events} | self._notice_keys)
        log.info(
            "cycle complete: %d event(s) evaluated, %d deliver(ies)",
            len(events),
            delivered,
        )
        # The server's reply rides home on the batch too, so a summary built
        # from it sees exactly the events that were dispatched.
        batch.events = events
        return batch, delivered

    def run_forever(self) -> None:
        log.info("agent starting: interval=%ds, providers=%d", self._interval, len(self._providers))
        while True:
            try:
                batch, _ = self.run_cycle()
            except Exception as exc:  # keep the daemon alive across cycles
                log.exception("cycle failed: %s", exc)
                if self._heartbeat is not None:
                    self._heartbeat.cycle_failed()
            else:
                if self._heartbeat is not None:
                    self._heartbeat.cycle_ok(batch.errors, len(batch.events))
            self._beat()
            time.sleep(self._interval)

    def _beat(self) -> None:
        if self._heartbeat is None:
            return
        try:
            event = self._heartbeat.due()
        except Exception as exc:  # noqa: BLE001 - the pulse must not stop the loop
            log.warning("heartbeat failed: %s", exc)
            return
        if event is not None:
            self.dispatch([event])
