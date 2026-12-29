"""Roll one cycle's `Batch` up into a human- or machine-readable summary.

`clont run --summary` is the ad-hoc "did my read-only role actually work?"
path: run one cycle and report what the account looks like, rather than only
paging a channel when something is wrong. This module owns the rollup and its
renderings; it collects nothing itself.

Four renderings: `json` for machines, `text` for the operator who just ran it,
`report`/`markdown` for the person you send it to.

Money is summed as `Decimal` and grouped by currency — never floats, never a
cross-currency total.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

from clont import __version__
from clont.api.serialize import to_jsonable
from clont.api.uplink import Batch
from clont.core.models import Cloud
from clont.events.models import EventSeverity
from clont.finops.aws import pricing
from clont.monitoring.models import HealthStatus
from clont.reporting.guests import GuestCosts, GuestSpend, guest_costs

TOP_SPEND_LIMIT = 5
FINDING_EXAMPLE_LIMIT = 3
# the report is read and forwarded, the text dump scrolls by. json has them all
REPORT_GUEST_LIMIT = 50
TEXT_GUEST_LIMIT = 20
TEXT_FINDING_LIMIT = 10  # kinds, the report has every one
MONTHS_PER_YEAR = 12


class SummaryFormat(StrEnum):
    JSON = "json"
    TEXT = "text"
    REPORT = "report"
    MARKDOWN = "markdown"


@dataclass(frozen=True, slots=True)
class MoneyTotal:
    """A total for a single currency (amounts across currencies never mix)."""

    currency: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class ServiceSpend:
    service: str
    currency: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class FindingExample:
    """One resource behind a finding, so the report names names."""

    resource_id: str
    region: str | None
    amount: Decimal
    summary: str


@dataclass(frozen=True, slots=True)
class Finding:
    """Recommendations of one kind, on one service, in one currency."""

    kind: str
    service: str
    currency: str
    amount: Decimal
    count: int
    examples: list[FindingExample] = field(default_factory=list)


@dataclass(slots=True)
class ScanSummary:
    """What one cycle saw. Serializable via `to_jsonable`."""

    generated_at: datetime
    version: str
    accounts: list[str] = field(default_factory=list)
    # whose prices these are, `aws` and `onprem`. empty when the caller didn't say
    clouds: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0
    metrics: int = 0
    costs: int = 0
    recommendations: int = 0
    health_checks: int = 0
    events: int = 0
    events_by_severity: dict[str, int] = field(default_factory=dict)
    events_by_domain: dict[str, int] = field(default_factory=dict)
    health_by_status: dict[str, int] = field(default_factory=dict)
    unhealthy: list[str] = field(default_factory=list)
    estimated_savings: list[MoneyTotal] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    top_spend: list[ServiceSpend] = field(default_factory=list)
    # what each vm and container on own iron costs a month
    guest_costs: GuestCosts = field(default_factory=GuestCosts)
    errors: list[str] = field(default_factory=list)
    # at least one savings figure was priced outside its resource's region
    approximate_pricing: bool = False
    # onprem sites priced off the built-in per-host card, not the operator's numbers
    default_card_sites: list[str] = field(default_factory=list)
    # account -> actions its credentials were denied, so those checks never ran
    permission_gaps: dict[str, list[str]] = field(default_factory=dict)

    @property
    def critical_events(self) -> int:
        return self.events_by_severity.get(EventSeverity.CRITICAL.value, 0)


def summarize(
    batch: Batch,
    *,
    accounts: list[str] | None = None,
    clouds: list[str] | None = None,
    duration_seconds: float = 0.0,
    generated_at: datetime | None = None,
    default_card_sites: list[str] | None = None,
    permission_gaps: dict[str, list[str]] | None = None,
) -> ScanSummary:
    """Roll `batch` up into a `ScanSummary`."""
    severity: Counter[str] = Counter(e.severity.value for e in batch.events)
    domain: Counter[str] = Counter(e.domain for e in batch.events)
    status: Counter[str] = Counter(c.status.value for c in batch.health)

    savings: dict[str, Decimal] = defaultdict(Decimal)
    for rec in batch.recommendations:
        savings[rec.estimated_savings.currency] += rec.estimated_savings.amount
    # own iron has no region to be off by
    approximate = any(r.approximate and r.cloud != Cloud.ONPREM for r in batch.recommendations)

    grouped: dict[tuple[str, str, str], list] = defaultdict(list)
    for rec in batch.recommendations:
        grouped[(rec.kind, rec.service, rec.estimated_savings.currency)].append(rec)

    findings = []
    for (kind, service, currency), recs in grouped.items():
        # biggest offender first, so the truncated examples are the ones worth seeing
        recs.sort(key=lambda r: r.estimated_savings.amount, reverse=True)
        findings.append(
            Finding(
                kind=kind,
                service=service,
                currency=currency,
                amount=sum((r.estimated_savings.amount for r in recs), Decimal(0)),
                count=len(recs),
                examples=[
                    FindingExample(
                        resource_id=r.resource.resource_id,
                        region=r.resource.region,
                        amount=r.estimated_savings.amount,
                        summary=r.summary,
                    )
                    for r in recs[:FINDING_EXAMPLE_LIMIT]
                ],
            )
        )
    findings.sort(key=lambda f: (-f.amount, f.kind, f.service))

    spend: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for record in batch.costs:
        spend[(record.service, record.cost.currency)] += record.cost.amount
    top = sorted(spend.items(), key=lambda kv: kv[1], reverse=True)[:TOP_SPEND_LIMIT]

    return ScanSummary(
        generated_at=generated_at or datetime.now(UTC),
        version=__version__,
        accounts=list(accounts or []),
        clouds=list(clouds or []),
        duration_seconds=round(duration_seconds, 3),
        metrics=len(batch.metrics),
        costs=len(batch.costs),
        recommendations=len(batch.recommendations),
        health_checks=len(batch.health),
        events=len(batch.events),
        events_by_severity=dict(severity),
        events_by_domain=dict(domain),
        health_by_status=dict(status),
        unhealthy=[
            f"[{c.status.value}] {c.resource.resource_id}: {c.summary}"
            for c in batch.health
            if c.status is not HealthStatus.OK
        ],
        estimated_savings=[
            MoneyTotal(currency=cur, amount=amt) for cur, amt in sorted(savings.items())
        ],
        findings=findings,
        approximate_pricing=approximate,
        top_spend=[
            ServiceSpend(service=svc, currency=cur, amount=amt) for (svc, cur), amt in top
        ],
        guest_costs=guest_costs(batch.costs),
        errors=list(batch.errors),
        default_card_sites=list(default_card_sites or []),
        permission_gaps={k: list(v) for k, v in (permission_gaps or {}).items() if v},
    )


def render(summary: ScanSummary, fmt: SummaryFormat = SummaryFormat.TEXT) -> str:
    """Render `summary` in the requested format."""
    if fmt is SummaryFormat.JSON:
        return render_json(summary)
    if fmt is SummaryFormat.MARKDOWN:
        return render_markdown(summary)
    if fmt is SummaryFormat.REPORT:
        return render_report(summary)
    return render_text(summary)


def render_json(summary: ScanSummary) -> str:
    return json.dumps(to_jsonable(summary), indent=2)


def _counts_line(counts: dict[str, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"


def render_text(summary: ScanSummary) -> str:
    accounts = ", ".join(summary.accounts) or "none"
    lines = [
        f"clont scan summary ({summary.generated_at.isoformat()}, clont {summary.version})",
        f"accounts:   {accounts}",
        f"duration:   {summary.duration_seconds}s",
        "",
        "collected:",
        f"  metrics={summary.metrics} costs={summary.costs} "
        f"recommendations={summary.recommendations} health={summary.health_checks}",
        "",
        f"events:     {summary.events}",
        f"  by severity: {_counts_line(summary.events_by_severity)}",
        f"  by domain:   {_counts_line(summary.events_by_domain)}",
        "",
        f"health:     {_counts_line(summary.health_by_status)}",
    ]
    lines += [f"  {item}" for item in summary.unhealthy]

    lines += ["", "estimated monthly savings:"]
    lines += [f"  {t.amount} {t.currency}" for t in summary.estimated_savings] or ["  none"]

    if summary.findings:
        lines += ["", "findings, what each kind is worth a month:"]
        for block in _finding_blocks(summary.findings[:TEXT_FINDING_LIMIT]):
            lines += block
        if (hidden := len(summary.findings) - TEXT_FINDING_LIMIT) > 0:
            lines.append(f"  ... and {hidden} more kind(s), all of them in --summary report.txt")

    if summary.guest_costs.guests:
        lines += ["", "each vm and container, a month:"]
        lines += _guest_lines(summary.guest_costs, TEXT_GUEST_LIMIT)

    lines += ["", f"top spend (up to {TOP_SPEND_LIMIT} services):"]
    lines += [f"  {s.service}: {s.amount} {s.currency}" for s in summary.top_spend] or ["  none"]

    if summary.errors:
        lines += ["", f"errors: {len(summary.errors)} collector failure(s)"]
        lines += [f"  {e}" for e in summary.errors]
    if summary.default_card_sites:
        lines += [
            "",
            f"note: {', '.join(summary.default_card_sites)} priced with the default "
            "rate card, not your real costs",
        ]
    for alias, actions in summary.permission_gaps.items():
        lines += ["", f"note: {alias} lacks permission, these checks were skipped:"]
        lines += [f"  {a}" for a in actions]
    lines += ["", f"made with clont - {REPO_URL}"]
    return "\n".join(lines) + "\n"


REPO_URL = "https://github.com/clont-app/clont"  # every forwarded report says what made it

_WIDTH = 68
_RULE = "=" * _WIDTH
_THIN = "-" * _WIDTH
_CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}
_UNHEALTHY_LIMIT = 10


def _money(amount: Decimal, currency: str) -> str:
    """always 2dp with thousands separators, symbol when we know one"""
    rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    symbol = _CURRENCY_SYMBOLS.get(currency.upper())
    if not symbol:
        return f"{rounded:,.2f} {currency}"
    return f"{'-' if rounded < 0 else ''}{symbol}{abs(rounded):,.2f}"


def _finding_blocks(findings: list[Finding]) -> list[list[str]]:
    """a kind each: what it is worth, its biggest examples, how many more there are"""
    pad = max(len(_money(f.amount, f.currency)) for f in findings)
    blocks = []
    for finding in findings:
        amount = _money(finding.amount, finding.currency).rjust(pad)
        block = [f"  {amount}/mo   x{finding.count:<4} {finding.kind} ({finding.service})"]
        for example in finding.examples:
            region = f" [{example.region}]" if example.region else ""
            block.append(
                f"  {' ' * pad}        - {example.resource_id}{region}  "
                f"{_money(example.amount, finding.currency)}/mo  {example.summary}"
            )
        hidden = finding.count - len(finding.examples)
        if hidden > 0:
            block.append(f"  {' ' * pad}        ... and {hidden} more")
        blocks.append(block)
    return blocks


def _size(guest: GuestSpend) -> str:
    parts = [
        f"{amount.normalize():,f} {unit}"
        for amount, unit in (
            (guest.vcpu.quantize(Decimal("0.1")), "vcpu"),
            (guest.ram_gib.quantize(Decimal("0.1")), "GiB ram"),
            (guest.disk_gib.quantize(Decimal(1)), "GiB disk"),
        )
        if amount
    ]
    if guest.state != "running":
        parts.append(guest.state)
    return ", ".join(parts)


def _guest_rows(
    costs: GuestCosts, limit: int
) -> tuple[list[tuple[GuestSpend, str]], list[tuple[Decimal, str]]]:
    """the guests to show, each with the cluster it names, and what the same bill pays for
    beside them"""
    clusters = {(g.account, g.cluster) for g in costs.guests}
    # two standalone nodes are both called `pve`
    twins = len({cluster for _, cluster in clusters}) < len(clusters)
    shown = []
    for guest in costs.guests[:limit]:
        cluster = f"{guest.account}/{guest.cluster}" if twins else guest.cluster
        # a name is enough while there is one cluster
        shown.append((guest, cluster if len(clusters) > 1 else ""))
    beside = [
        (costs.other_backups, "backups of hosts and of guests that are gone"),
        (costs.free, "free capacity, paid for all the same"),
        (-costs.over, "overcommit, the guests reserve more than there is"),
    ]
    rest = [(amount, what) for amount, what in beside if amount]
    if hidden := costs.guests[limit:]:
        cut = sum((g.amount for g in hidden), Decimal(0))
        rest.insert(0, (cut, f"{len(hidden)} more, all of them in --summary x.json"))
    return shown, [*rest, (costs.total, "all together")]


def _guest_lines(costs: GuestCosts, limit: int) -> list[str]:
    """one line a guest, then the rest of the bill"""
    shown, rest = _guest_rows(costs, limit)
    amounts = (shown[0][0].amount, *(amount for amount, _ in rest))
    pad = max(len(_money(a, costs.currency)) for a in amounts)
    wide = max(len(g.name) for g, _ in shown)
    ids = max(len(g.number or "") for g, _ in shown)
    lines = []
    for guest, cluster in shown:
        number = f"{guest.number or '':<{ids}}  " if ids else ""
        where = f"[{cluster}]  " if cluster else ""
        lines.append(
            f"  {_money(guest.amount, guest.currency).rjust(pad)}   "
            f"{number}{guest.name:<{wide}}  {where}{_size(guest)}"
        )
    return lines + [f"  {_money(a, costs.currency).rjust(pad)}   {what}" for a, what in rest]


def _priced(summary: ScanSummary) -> tuple[bool, bool]:
    """whose prices are in it: a cloud's list, the site's own card"""
    own_iron = str(Cloud.ONPREM) in summary.clouds
    return str(Cloud.AWS) in summary.clouds or not own_iron, own_iron


def _nothing_wasted(summary: ScanSummary) -> str:
    """the headline when there is no money in it"""
    if summary.errors:
        # "no waste found" would read as an all-clear; the scan never ran
        nothing = "no recoverable waste found" if summary.recommendations else "nothing to report"
        return f"{nothing} - this scan did not complete"
    if not summary.accounts:
        return "no accounts configured - nothing was scanned"
    return "no recoverable waste found in this scan"


def _heading(title: str) -> list[str]:
    return ["", _THIN, f" {title.upper()}", _THIN, ""]


def render_report(summary: ScanSummary) -> str:
    """The shareable rendering: the dollar figure first, the evidence under it.

    `render_text` is a debug dump for whoever ran the scan; this one is meant to
    be sent to someone who wasn't there.
    """
    when = summary.generated_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    accounts = ", ".join(summary.accounts) or "none"

    listed, own_iron = _priced(summary)

    lines = [_RULE, " CLOUD WASTE REPORT" if listed else " WASTE REPORT", _RULE, ""]

    if any(total.amount for total in summary.estimated_savings):
        lines.append("  you're wasting")
        for total in summary.estimated_savings:
            lines.append(f"    {_money(total.amount, total.currency)} / month")
            lines.append(
                f"    {_money(total.amount * MONTHS_PER_YEAR, total.currency)} / year"
            )
    else:
        lines.append(f"  {_nothing_wasted(summary)}")

    lines += [
        "",
        f"  {summary.recommendations} finding(s) across "
        f"{len(summary.accounts)} account(s): {accounts}",
        f"  scanned {when}  |  clont {summary.version}  |  {summary.duration_seconds}s",
    ]

    # say this next to the number, not in a footnote - it decides whether to trust it
    if summary.errors:
        lines += [
            "",
            f"  !! {len(summary.errors)} collector(s) failed - treat the above as a",
            "     floor, not a total. see COLLECTOR ERRORS below.",
        ]

    if summary.findings:
        lines += _heading("where the money goes")
        for block in _finding_blocks(summary.findings):
            lines += [*block, ""]
        lines.pop()

    if summary.guest_costs.guests:
        lines += _heading("what each vm and container costs a month")
        lines += _guest_lines(summary.guest_costs, REPORT_GUEST_LIMIT)

    if summary.top_spend:
        lines += _heading("top spend this window")
        pad = max(len(_money(s.amount, s.currency)) for s in summary.top_spend)
        lines += [
            f"  {_money(s.amount, s.currency).rjust(pad)}   {s.service}"
            for s in summary.top_spend
        ]

    if summary.events or summary.unhealthy:
        lines += _heading("also seen")
        lines.append(
            f"  {summary.events} event(s), {summary.critical_events} critical"
        )
        lines.append(f"  health: {_counts_line(summary.health_by_status)}")
        lines += [f"    {item}" for item in summary.unhealthy[:_UNHEALTHY_LIMIT]]
        hidden = len(summary.unhealthy) - _UNHEALTHY_LIMIT
        if hidden > 0:
            lines.append(f"    ... and {hidden} more")

    if summary.errors:
        lines += _heading("collector errors")
        lines += [f"  {e}" for e in summary.errors]

    lines += ["", _THIN]
    if listed:
        lines += [
            "  estimates use public on-demand list prices over this scan's window;",
            "  real savings depend on commitments and negotiated rates.",
        ]
    if summary.approximate_pricing:
        lines.append(f"  some rates are {pricing.BASE_REGION} approximations, not the resource's region.")
    if own_iron:
        lines += [
            "  vms and containers are priced off the site's rate card. what they give",
            "  back is capacity, it is money once you buy less iron for it.",
        ]
    if summary.default_card_sites:
        lines.append(f"  {', '.join(summary.default_card_sites)}: default rate-card prices, not your")
        lines.append("  real costs - write a rate_card in clont.yaml for real numbers.")
    for alias, actions in summary.permission_gaps.items():
        lines.append(f"  {alias}: no permission for {len(actions)} check(s), skipped:")
        lines += [f"    {a}" for a in actions]
    lines += [
        "  reproduce: clont run --summary report.txt",
        f"  made with clont - {REPO_URL}",
        _THIN,
    ]
    return "\n".join(lines) + "\n"


def _md_code(value: object) -> str:
    """a code span. markdown has no escapes in one, a backtick takes a longer fence"""
    text = " ".join(str(value).split())
    fence = "`" * (max((len(run) for run in re.findall("`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _md_cell(value: object) -> str:
    # ids and error text come from the scanned account, they must not break out of a
    # table cell or start a markdown block of their own
    text = str(value).replace("\r", " ").replace("\n", " ")
    for char in ("\\", "|", "<", "[", "!", "`"):
        text = text.replace(char, f"\\{char}")
    return text


def _md_guests(costs: GuestCosts) -> list[str]:
    shown, rest = _guest_rows(costs, REPORT_GUEST_LIMIT)
    lines = ["| Monthly | Guest | Cluster | Size |", "| ---: | --- | --- | --- |"]
    for guest, cluster in shown:
        name = f"{guest.number} {guest.name}" if guest.number else guest.name
        lines.append(
            f"| {_money(guest.amount, guest.currency)} | {_md_cell(name)} "
            f"| {_md_cell(cluster or guest.cluster)} | {_size(guest)} |"
        )
    *beside, (total, all_together) = rest
    lines += [f"| {_money(a, costs.currency)} | {what} | | |" for a, what in beside]
    return [*lines, f"| **{_money(total, costs.currency)}** | **{all_together}** | | |"]


def render_markdown(summary: ScanSummary) -> str:
    """`render_report` as markdown, for `--summary out.md` / PR comments."""
    when = summary.generated_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    accounts = ", ".join(_md_cell(a) for a in summary.accounts) or "none"
    listed, own_iron = _priced(summary)
    lines = ["# Cloud waste report" if listed else "# Waste report", ""]
    if any(total.amount for total in summary.estimated_savings):
        lines.append("You're wasting:")
        for total in summary.estimated_savings:
            lines.append(
                f"- **{_money(total.amount, total.currency)} / month** "
                f"({_money(total.amount * MONTHS_PER_YEAR, total.currency)} / year)"
            )
    else:
        nothing = _nothing_wasted(summary)
        lines.append(f"{nothing[0].upper()}{nothing[1:]}.")
    lines += [
        "",
        f"{summary.recommendations} finding(s) across {len(summary.accounts)} "
        f"account(s): {accounts}",
        f"Scanned {when} | clont {summary.version} | {summary.duration_seconds}s",
    ]
    if summary.errors:
        lines += [
            "",
            f"> {len(summary.errors)} collector(s) failed - treat the above as a "
            "floor, not a total. See collector errors below.",
        ]
    if summary.findings:
        lines += ["", "## Where the money goes", "", "| Monthly | Count | Finding | Service |", "| ---: | ---: | --- | --- |"]
        for finding in summary.findings:
            lines.append(
                f"| {_money(finding.amount, finding.currency)} | {finding.count} "
                f"| {_md_cell(finding.kind)} | {_md_cell(finding.service)} |"
            )
        examples = [
            (finding, example)
            for finding in summary.findings
            for example in finding.examples
        ]
        if examples:
            lines += ["", "Examples:", ""]
            for finding, example in examples:
                region = f" [{_md_cell(example.region)}]" if example.region else ""
                lines.append(
                    f"- {_md_cell(finding.kind)}: {_md_code(example.resource_id)}{region} - "
                    f"{_money(example.amount, finding.currency)}/mo {_md_cell(example.summary)}"
                )
            for finding in summary.findings:
                hidden = finding.count - len(finding.examples)
                if hidden > 0:
                    lines.append(f"- {_md_cell(finding.kind)}: ... and {hidden} more")
    if summary.guest_costs.guests:
        lines += ["", "## What each VM and container costs a month", ""]
        lines += _md_guests(summary.guest_costs)
    if summary.top_spend:
        lines += ["", "## Top spend this window", "", "| Amount | Service |", "| ---: | --- |"]
        lines += [
            f"| {_money(s.amount, s.currency)} | {_md_cell(s.service)} |" for s in summary.top_spend
        ]
    if summary.events or summary.unhealthy:
        lines += ["", "## Also seen", ""]
        lines.append(f"{summary.events} event(s), {summary.critical_events} critical")
        lines.append(f"Health: {_md_cell(_counts_line(summary.health_by_status))}")
        lines += [f"- {_md_cell(item)}" for item in summary.unhealthy[:_UNHEALTHY_LIMIT]]
        hidden = len(summary.unhealthy) - _UNHEALTHY_LIMIT
        if hidden > 0:
            lines.append(f"- ... and {hidden} more")
    if summary.errors:
        lines += ["", "## Collector errors", ""]
        lines += [f"- {_md_cell(e)}" for e in summary.errors]
    lines += ["", "---", ""]
    if listed:
        lines.append(
            "Estimates use public on-demand list prices over this scan's window; "
            "real savings depend on commitments and negotiated rates."
        )
    if own_iron:
        lines.append(
            "VMs and containers are priced off the site's rate card. What they give back is "
            "capacity, it is money once you buy less iron for it."
        )
    if summary.approximate_pricing:
        lines.append(
            f"Some rates are {pricing.BASE_REGION} approximations, not the resource's region."
        )
    if summary.default_card_sites:
        lines.append(
            f"{', '.join(_md_cell(s) for s in summary.default_card_sites)}: default "
            "rate-card prices, not your real costs - write a rate_card in clont.yaml "
            "for real numbers."
        )
    for alias, actions in summary.permission_gaps.items():
        lines.append(f"{_md_cell(alias)}: no permission for {len(actions)} check(s), skipped:")
        lines += [f"- {_md_cell(a)}" for a in actions]
    lines += [
        "",
        "Reproduce: `clont run --summary report.md`",
        f"Made with [clont]({REPO_URL})",
        "",
    ]
    return "\n".join(lines)
