"""Rollup of a cycle's `Batch` into a summary, and its two renderings.

Pure unit tests — no CLI, no cloud. The money assertions are the point: totals
must stay exact `Decimal` and never mix currencies.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from clont.api.uplink import Batch
from clont.core.models import Cloud, CloudResource, Money, Period
from clont.events.models import Event, EventSeverity
from clont.finops.models import CostRecord, Recommendation
from clont.monitoring.models import HealthCheck, HealthStatus, MetricPoint
from clont.reporting.summary import (
    SummaryFormat,
    render,
    render_json,
    render_report,
    render_text,
    summarize,
)


def _resource(rid: str = "i-1") -> CloudResource:
    return CloudResource(cloud=Cloud.AWS, service="ec2", resource_id=rid, region="eu-west-1")


def _event(key: str, severity: EventSeverity, domain: str = "monitoring") -> Event:
    return Event(
        key=key,
        severity=severity,
        domain=domain,
        cloud=Cloud.AWS,
        title=f"title {key}",
        message=f"message {key}",
    )


def _cost(service: str, amount: str, currency: str = "USD") -> CostRecord:
    period = Period(start=datetime(2026, 1, 1, tzinfo=UTC).date(), end=datetime(2026, 1, 2, tzinfo=UTC).date())
    return CostRecord(
        cloud="aws",
        service=service,
        period=period,
        cost=Money(amount=Decimal(amount), currency=currency),
    )


def _batch() -> Batch:
    return Batch(
        metrics=[MetricPoint(name="CPUUtilization", value=1.0, unit="Percent",
                             timestamp=datetime.now(UTC))],
        costs=[_cost("ec2", "10.50"), _cost("s3", "2.25"), _cost("ec2", "0.25")],
        recommendations=[
            Recommendation(cloud="aws", service="ec2", resource=_resource(),
                           summary="idle", estimated_savings=Money(amount=Decimal("0.10"))),
            Recommendation(cloud="aws", service="ec2", resource=_resource("i-2"),
                           summary="idle", estimated_savings=Money(amount=Decimal("0.20"))),
        ],
        health=[
            HealthCheck(resource=_resource("i-1"), status=HealthStatus.OK, summary="fine"),
            HealthCheck(resource=_resource("i-2"), status=HealthStatus.CRITICAL, summary="down"),
        ],
        events=[
            _event("a", EventSeverity.INFO),
            _event("b", EventSeverity.CRITICAL),
            _event("c", EventSeverity.CRITICAL, domain="finops"),
        ],
    )


def test_summarize_counts_and_groupings():
    s = summarize(_batch(), accounts=["prod"], duration_seconds=1.2345)

    assert s.accounts == ["prod"]
    assert s.duration_seconds == round(1.2345, 3)          # rounded to ms
    assert (s.metrics, s.costs, s.recommendations, s.health_checks, s.events) == (1, 3, 2, 2, 3)
    assert s.events_by_severity == {"info": 1, "critical": 2}
    assert s.events_by_domain == {"monitoring": 2, "finops": 1}
    assert s.critical_events == 2
    assert s.health_by_status == {"ok": 1, "critical": 1}


def test_summarize_lists_only_unhealthy_checks():
    s = summarize(_batch())
    assert len(s.unhealthy) == 1
    assert "i-2" in s.unhealthy[0]
    assert "down" in s.unhealthy[0]


def test_savings_total_is_exact_decimal():
    s = summarize(_batch())
    total = s.estimated_savings[0]
    assert total.currency == "USD"
    # 0.10 + 0.20 as floats would be 0.30000000000000004.
    assert total.amount == Decimal("0.30")
    assert isinstance(total.amount, Decimal)


def test_savings_grouped_per_currency_never_summed_across():
    batch = Batch(recommendations=[
        Recommendation(cloud="aws", service="ec2", resource=_resource(), summary="idle",
                       estimated_savings=Money(amount=Decimal("1"), currency="USD")),
        Recommendation(cloud="aws", service="ec2", resource=_resource(), summary="idle",
                       estimated_savings=Money(amount=Decimal("2"), currency="EUR")),
    ])
    s = summarize(batch)
    assert [(t.currency, t.amount) for t in s.estimated_savings] == [
        ("EUR", Decimal("2")), ("USD", Decimal("1")),
    ]


def test_top_spend_aggregates_per_service_and_sorts_desc():
    s = summarize(_batch())
    assert [(x.service, x.amount) for x in s.top_spend] == [
        ("ec2", Decimal("10.75")),      # 10.50 + 0.25
        ("s3", Decimal("2.25")),
    ]


def test_errors_are_surfaced():
    s = summarize(Batch(errors=["finops X collect failed: boom"]))
    assert s.errors == ["finops X collect failed: boom"]
    assert "boom" in render_text(s)


def test_empty_batch_summarizes_without_crashing():
    s = summarize(Batch())
    assert s.events == 0
    assert s.events_by_severity == {}
    assert s.estimated_savings == []
    assert s.top_spend == []
    assert "none" in render_text(s)


def test_render_json_round_trips():
    data = json.loads(render_json(summarize(_batch(), accounts=["prod"])))
    assert data["accounts"] == ["prod"]
    assert data["events"] == 3
    assert data["events_by_severity"] == {"info": 1, "critical": 2}
    # Money stays a string so precision survives the JSON round trip.
    assert data["estimated_savings"] == [{"currency": "USD", "amount": "0.30"}]
    assert data["version"]


def test_render_text_has_headline_counts():
    text = render_text(summarize(_batch(), accounts=["prod"]))
    assert "accounts:   prod" in text
    assert "events:     3" in text
    assert "critical=2" in text
    assert "ec2: 10.75 USD" in text


def test_render_dispatches_on_format():
    s = summarize(Batch())
    assert render(s, SummaryFormat.JSON).lstrip().startswith("{")
    assert render(s, SummaryFormat.TEXT).startswith("clont scan summary")
    assert "CLOUD WASTE REPORT" in render(s, SummaryFormat.REPORT)


def _rec(kind: str, rid: str, amount: str, service: str = "ec2") -> Recommendation:
    return Recommendation(
        cloud="aws", service=service, resource=_resource(rid), summary=f"{kind} finding",
        estimated_savings=Money(amount=Decimal(amount)), kind=kind,
    )


def test_findings_group_by_kind_and_sort_by_money():
    batch = Batch(recommendations=[
        _rec("waste", "eip-1", "3.60"),
        _rec("idle_nat", "nat-1", "97.20"),
        _rec("idle_nat", "nat-2", "97.20"),
    ])
    findings = summarize(batch).findings

    assert [(f.kind, f.count, f.amount) for f in findings] == [
        ("idle_nat", 2, Decimal("194.40")),        # biggest first
        ("waste", 1, Decimal("3.60")),
    ]


def test_findings_never_group_across_currencies():
    batch = Batch(recommendations=[
        Recommendation(cloud="aws", service="ec2", resource=_resource(), summary="idle",
                       estimated_savings=Money(amount=Decimal("1"), currency="USD"), kind="idle"),
        Recommendation(cloud="aws", service="ec2", resource=_resource(), summary="idle",
                       estimated_savings=Money(amount=Decimal("2"), currency="EUR"), kind="idle"),
    ])
    findings = summarize(batch).findings

    assert len(findings) == 2
    assert {(f.currency, f.amount) for f in findings} == {
        ("USD", Decimal("1")), ("EUR", Decimal("2")),
    }


def test_finding_examples_are_capped_at_the_biggest():
    batch = Batch(recommendations=[_rec("idle_nat", f"nat-{i}", str(i)) for i in range(1, 8)])
    finding = summarize(batch).findings[0]

    assert finding.count == 7
    assert [e.resource_id for e in finding.examples] == ["nat-7", "nat-6", "nat-5"]


def test_report_leads_with_monthly_and_annual_money():
    batch = Batch(recommendations=[_rec("idle_nat", "nat-1", "1229.75")])
    report = render_report(summarize(batch, accounts=["prod"]))

    assert "you're wasting" in report
    assert "$1,229.75 / month" in report                 # thousands separator, 2dp
    assert "$14,757.00 / year" in report                 # x12


def test_report_names_the_resources():
    report = render_report(summarize(Batch(recommendations=[_rec("idle_nat", "nat-0a1b", "97.20")])))

    assert "idle_nat (ec2)" in report
    assert "nat-0a1b" in report
    assert "eu-west-1" in report


def test_report_truncates_long_finding_lists():
    batch = Batch(recommendations=[_rec("idle_nat", f"nat-{i}", "10") for i in range(9)])

    assert "... and 6 more" in render_report(summarize(batch))   # 9 total, 3 shown


def test_the_text_names_what_the_savings_are():
    batch = Batch(recommendations=[_rec("idle_nat", f"nat-{i}", str(90 + i)) for i in range(5)])
    text = render_text(summarize(batch))

    assert "  $460.00/mo   x5    idle_nat (ec2)" in text
    assert "- nat-4 [eu-west-1]  $94.00/mo  idle_nat finding" in text
    assert "... and 2 more\n" in text                    # 5 total, 3 shown
    # right under the total it explains
    places = [text.index(part) for part in ("monthly savings", "idle_nat", "top spend")]
    assert places == sorted(places)
    assert "findings" not in render_text(summarize(Batch()))


def test_the_text_stops_at_ten_kinds_and_says_where_the_rest_is():
    batch = Batch(recommendations=[_rec(f"kind-{i:02}", "x", str(20 - i)) for i in range(12)])
    summary = summarize(batch)
    text = render_text(summary)

    assert "kind-09" in text and "kind-10" not in text
    assert "... and 2 more kind(s), all of them in --summary report.txt" in text
    assert "kind-11" in render_report(summary)


def test_report_flags_partial_scans_next_to_the_number():
    batch = Batch(recommendations=[_rec("idle_nat", "nat-1", "10")],
                  errors=["ce:GetCostAndUsage AccessDenied"])

    headline, _, rest = render_report(summarize(batch)).partition("WHERE THE MONEY GOES")

    assert "floor, not a total" in headline              # warning sits above the detail
    assert "AccessDenied" in rest


def test_report_does_not_claim_all_clear_when_the_scan_failed():
    report = render_report(summarize(Batch(errors=["boom"])))

    assert "did not complete" in report
    assert "no recoverable waste" not in report


def test_report_handles_an_empty_batch():
    report = render_report(summarize(Batch(), accounts=["prod"]))

    assert "no recoverable waste found" in report
    assert "WHERE THE MONEY GOES" not in report          # no empty section headers


def test_report_says_so_when_nothing_was_configured():
    report = render_report(summarize(Batch()))

    assert "no accounts configured" in report
    assert "no recoverable waste" not in report


def test_text_and_report_link_the_repo():
    # a forwarded report should say what made it
    s = summarize(_batch())
    for out in (render_text(s), render_report(s)):
        assert "made with clont - https://github.com/clont-app/clont" in out


# --- words by what was scanned -----------------------------------------------


def _title(**kwargs):
    return render_report(summarize(Batch(), accounts=["a"], **kwargs))


def test_own_iron_alone_has_no_cloud_words():
    text = _title(clouds=["onprem"])
    assert " WASTE REPORT" in text and "CLOUD" not in text
    assert "on-demand" not in text and "rate card" in text


@pytest.mark.parametrize("clouds", [None, [], ["aws"]])
def test_aws_or_nobody_said_reads_as_it_did(clouds):
    text = _title(clouds=clouds)
    assert "CLOUD WASTE REPORT" in text and "on-demand list prices" in text
    assert "rate card" not in text


def test_both_say_both():
    text = _title(clouds=["aws", "onprem"])
    assert "CLOUD WASTE REPORT" in text
    assert "on-demand list prices" in text and "rate card" in text


def test_only_a_cloud_price_can_be_another_regions():
    def approximate(cloud):
        rec = Recommendation(
            cloud=str(cloud), service="waste",
            resource=CloudResource(cloud=cloud, service="waste", resource_id="x"),
            summary="s", estimated_savings=Money(amount=Decimal(1), currency="USD"),
            approximate=True,
        )
        return summarize(Batch(recommendations=[rec])).approximate_pricing

    assert approximate(Cloud.AWS) and not approximate(Cloud.ONPREM)


def test_findings_worth_nothing_are_not_money_wasted():
    rec = _rec("old-vm-snapshot", "web", "0.00")
    text = render_report(summarize(Batch(recommendations=[rec]), accounts=["a"]))
    assert "you're wasting" not in text and "$0.00 / month" not in text
    assert "no recoverable waste found" in text and "1 finding(s)" in text


def test_a_scan_that_broke_off_with_a_finding_worth_nothing_says_both():
    rec = Recommendation(cloud="aws", service="ec2", resource=_resource(), summary="idle",
                         estimated_savings=Money(amount=Decimal(0)))
    text = render(summarize(Batch(recommendations=[rec], errors=["cost: x"])), SummaryFormat.REPORT)
    assert "no recoverable waste found - this scan did not complete" in text
    assert "nothing to report" not in text


# --- markdown ----------------------------------------------------------------


def test_markdown_report_has_tables_and_footer() -> None:
    out = render(summarize(_batch(), accounts=["prod"]), SummaryFormat.MARKDOWN)
    assert out.startswith("# Cloud waste report")
    assert "**$0.30 / month**" in out
    assert "| Monthly | Count | Finding | Service |" in out
    assert "## Top spend this window" in out
    assert "Reproduce: `clont run --summary report.md`" in out
    assert "Made with [clont](https://github.com/clont-app/clont)" in out


def test_markdown_escapes_pipes_and_newlines_from_the_account() -> None:
    out = render(
        summarize(Batch(errors=["<urlopen error timed out> | ![x](y) `code`\nnext"])),
        SummaryFormat.MARKDOWN,
    )
    assert "did not complete" in out
    assert "\\<urlopen error timed out> \\| \\!\\[x](y) \\`code\\` next" in out


def test_markdown_finding_examples_follow_the_table() -> None:
    batch = Batch(recommendations=[
        _rec("idle_nat", "nat-1", "97.20"),
        _rec("waste", "eip-1", "3.60"),
    ])
    lines = render(summarize(batch), SummaryFormat.MARKDOWN).splitlines()
    header = lines.index("| Monthly | Count | Finding | Service |")
    assert lines[header + 2].startswith("| $97.20 | 1 | idle_nat |")
    assert lines[header + 3].startswith("| $3.60 | 1 | waste |")
    assert lines.index("Examples:") > header + 3
    assert any(line.startswith("- idle_nat: `nat-1`") for line in lines)
    assert any(line.startswith("- waste: `eip-1`") for line in lines)


def test_markdown_no_accounts_is_not_a_clean_bill() -> None:
    out = render(summarize(Batch()), SummaryFormat.MARKDOWN)
    assert "No accounts configured" in out


def test_md_suffix_and_explicit_format_resolve_to_markdown() -> None:
    from clont.cli.run import _resolve_format

    assert _resolve_format(None, "out.md") is SummaryFormat.MARKDOWN
    assert _resolve_format(None, "out.markdown") is SummaryFormat.MARKDOWN
    assert _resolve_format("markdown", "-") is SummaryFormat.MARKDOWN


@pytest.mark.parametrize(
    ("name", "span"),
    [
        # a datastore path. a code span shows a backslash as one
        ("[san-01] old/old.vmdk", "`[san-01] old/old.vmdk`"),
        ("a|b", "`a|b`"),
        ("a`b", "``a`b``"),
        ("`b`", "`` `b` ``"),
        ("a\nb", "`a b`"),
    ],
)
def test_a_markdown_id_is_shown_as_it_is(name, span) -> None:
    out = render(summarize(Batch(recommendations=[_rec("waste", name, "1.00")])),
                 SummaryFormat.MARKDOWN)
    assert f"- waste: {span}" in out


def _both(batch, **kwargs) -> tuple[str, str]:
    s = summarize(batch, accounts=["a"], **kwargs)
    return render(s, SummaryFormat.REPORT), render(s, SummaryFormat.MARKDOWN)


@pytest.mark.parametrize("clouds", [[], ["aws"], ["onprem"], ["aws", "onprem"]])
def test_markdown_talks_about_what_the_report_does(clouds) -> None:
    text, md = (" ".join(out.lower().split()) for out in _both(Batch(), clouds=clouds))
    for words in ("cloud waste report", "on-demand list prices", "the site's rate card"):
        assert (words in text) is (words in md), words


def test_markdown_never_says_nothing_is_money_wasted() -> None:
    free = [_rec("old-vm-snapshot", "web", "0.00")]
    _, md = _both(Batch(recommendations=free))
    assert "wasting" not in md and "No recoverable waste found in this scan." in md
    _, md = _both(Batch(recommendations=free, errors=["cost: x"]))
    assert "No recoverable waste found - this scan did not complete." in md
