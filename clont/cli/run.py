"""`clont run` - start the agent (or run one cycle and summarize it)."""

from __future__ import annotations
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import typer

from clont.agent.bootstrap import build_agent
from clont.agent.runner import Agent
from clont.core import config as cfg
from clont.core.errors import ClontError
from clont.core.logging import configure, resolve_level, set_level
from clont.reporting.summary import SummaryFormat, render, summarize


# writing to a file usually means sending it to someone, so .txt gets the
# shareable rendering; stdout stays the terse operator dump
_BY_SUFFIX = {
    ".json": SummaryFormat.JSON,
    ".txt": SummaryFormat.REPORT,
    ".md": SummaryFormat.MARKDOWN,
    ".markdown": SummaryFormat.MARKDOWN,
}


def _resolve_format(fmt: str | None, output: str) -> SummaryFormat:
    """Explicit `--format` wins; otherwise infer from the output extension."""
    if fmt:
        try:
            return SummaryFormat(fmt.lower())
        except ValueError as exc:
            raise typer.BadParameter(f"unknown format {fmt!r} (json|text|report|markdown)") from exc
    if output != "-":
        return _BY_SUFFIX.get(Path(output).suffix.lower(), SummaryFormat.TEXT)
    return SummaryFormat.TEXT


DEFAULT_CARD_NOTE = "default rate-card prices, not your real costs"
CURRENT_CREDS_NOTE = "current aws credentials, no role"


NOT_SCANNED_NOTE = "login failed, not scanned"


def _aws_label(alias: str, account: cfg.AWSConfig, live: set[str] | None) -> str:
    # a dead login must not read as a clean account
    if live is not None and alias not in live:
        return f"{alias} ({NOT_SCANNED_NOTE})"
    return f"{alias} ({CURRENT_CREDS_NOTE})" if account.role_arn is None else alias


def _live(agent) -> set[str] | None:
    providers = getattr(agent, "providers", None)
    return None if providers is None else {p.alias for p in providers}


def _accounts(settings: cfg.Config, live: set[str] | None = None) -> list[str]:
    """aliases for the summary. a site on the built-in card says so next to its name"""
    onprem = [
        f"{alias} ({DEFAULT_CARD_NOTE})" if site.default_card else alias
        for alias, site in settings.onprem.items()
    ]
    aws = [_aws_label(alias, account, live) for alias, account in settings.aws.items()]
    # onprem sites count too, else an iron-only scan reports "no accounts"
    return [*aws, *onprem]


def _agent() -> tuple[cfg.Config, Agent]:
    """the config and the agent it makes, or one line on why there is none"""
    try:
        settings = cfg.load()
    except Exception as exc:  # noqa: BLE001 - the same words `config check` has for it
        typer.echo(f"config invalid: {exc}", err=True)
        raise typer.Exit(code=1) from None
    set_level(resolve_level(settings.log_level))
    try:
        return settings, build_agent(settings)
    except ClontError as exc:
        # which account or site it was is in the log above
        typer.echo(f"can't start: {exc}", err=True)
        raise typer.Exit(code=1) from None


def _write(output: str, text: str) -> None:
    """Write to `output` ('-' is stdout), atomically so a failure mid-write
    never leaves a half-written summary behind."""
    if output == "-":
        typer.echo(text, nl=False)
        return
    path = Path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def run(
    config: str = typer.Option(
        None,
        "--config",
        "-c",
        help="Path to config.yaml (overrides $CLONT_CONFIG; default ./clont.yaml).",
        envvar="CLONT_CONFIG",
    ),
    once: bool = typer.Option(
        False, "--once", help="Run a single cycle and exit (for cron/testing)."
    ),
    summary: str = typer.Option(
        None,
        "--summary",
        "-s",
        help="Run one cycle and write a summary of what it saw to this path "
        "('-' for stdout). Implies --once.",
    ),
    fmt: str = typer.Option(
        None,
        "--format",
        help="Summary format: json, text, report or markdown (default: from "
        "the output extension - .json is json, .txt is report, .md/.markdown "
        "is markdown).",
    ),
    fail_on_critical: bool = typer.Option(
        False,
        "--fail-on-critical",
        help="With --summary, exit 2 if the cycle produced a critical event.",
    ),
) -> None:
    """Collect from read-only cloud providers, detect events, dispatch to channels."""
    configure()
    if config:
        os.environ["CLONT_CONFIG"] = config
    cfg.ensure()                      # write a default config on first run
    settings, agent = _agent()

    if summary:
        summary_format = _resolve_format(fmt, summary)   # validate before collecting
        started = time.monotonic()
        generated_at = datetime.now(UTC)
        # the ad-hoc scan is the one caller that must see today's numbers, so it
        # pays for a full refresh instead of reusing the daemon's cadence cache
        batch, _delivered = agent.run_cycle(force=True)
        defaulted = [alias for alias, site in settings.onprem.items() if site.default_card]
        report = summarize(
            batch,
            accounts=_accounts(settings, _live(agent)),
            duration_seconds=time.monotonic() - started,
            generated_at=generated_at,
            default_card_sites=defaulted,
            permission_gaps={
                p.alias: p.denied for p in getattr(agent, "providers", []) if getattr(p, "denied", None)
            },
        )
        _write(summary, render(report, summary_format))
        if defaulted:
            # stderr, so a piped summary stays clean
            typer.echo(
                f"note: {', '.join(defaulted)} priced with {DEFAULT_CARD_NOTE}; "
                "write a rate_card in clont.yaml for real numbers",
                err=True,
            )
        if summary != "-":
            typer.echo(
                f"scanned {len(report.accounts)} account(s): {report.events} event(s) "
                f"({report.critical_events} critical) -> {summary}"
            )
        if fail_on_critical and report.critical_events:
            raise typer.Exit(code=2)
        return

    if once:
        agent.run_once()
    else:
        agent.run_forever()
