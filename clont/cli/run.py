"""`clont run` - start the agent (or run one cycle and summarize it)."""

from __future__ import annotations

import logging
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
from clont.core.models import Cloud
from clont.reporting.summary import REPO_URL, SummaryFormat, render, summarize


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
_CARD_GUIDES = {
    "proxmox": "docs/setup-proxmox.md#3-write-the-rate-card",
    "vsphere": "docs/setup-onprem.md#3-write-the-rate-card",
}
CURRENT_CREDS_NOTE = "current aws credentials, no role"


NOT_SCANNED_NOTE = "login failed, not scanned"
NO_INVENTORY_NOTE = "no inventory block, not scanned"


def _aws_label(alias: str, account: cfg.AWSConfig, live: set[str] | None) -> str:
    # a dead login must not read as a clean account
    if live is not None and alias not in live:
        return f"{alias} ({NOT_SCANNED_NOTE})"
    return f"{alias} ({CURRENT_CREDS_NOTE})" if account.role_arn is None else alias


def _live(agent) -> set[str] | None:
    providers = getattr(agent, "providers", None)
    return None if providers is None else {p.alias for p in providers}


def _site_live(alias: str, live: set[str] | None) -> bool:
    # through pdm a site is its remotes, `<site>/<remote>` each
    return live is None or any(name == alias or name.startswith(f"{alias}/") for name in live)


def _site_label(alias: str, site: cfg.OnPremSite, live: set[str] | None) -> str:
    if site.inventory is None:
        return f"{alias} ({NO_INVENTORY_NOTE})"
    if not _site_live(alias, live):
        return f"{alias} ({NOT_SCANNED_NOTE})"
    return f"{alias} ({DEFAULT_CARD_NOTE})" if site.default_card else alias


def _accounts(settings: cfg.Config, live: set[str] | None = None) -> list[str]:
    """aliases for the summary. a site on the built-in card says so next to its name"""
    onprem = [_site_label(alias, site, live) for alias, site in settings.onprem.items()]
    aws = [_aws_label(alias, account, live) for alias, account in settings.aws.items()]
    # onprem sites count too, else an iron-only scan reports "no accounts"
    return [*aws, *onprem]


def _clouds(settings: cfg.Config) -> list[str]:
    there = ((Cloud.AWS, settings.aws), (Cloud.ONPREM, settings.onprem))
    return [str(cloud) for cloud, configured in there if configured]


def _card_guides(settings: cfg.Config, sites: list[str]) -> str:
    """where writing a rate card is explained, for the kinds of site that need one"""
    kinds = {settings.onprem[alias].inventory.kind for alias in sites}
    return " and ".join(f"{REPO_URL}/blob/master/{_CARD_GUIDES[kind]}" for kind in sorted(kinds))


def _agent(quiet: bool = False) -> tuple[cfg.Config, Agent]:
    """the config and the agent it makes, or one line on why there is none"""
    try:
        settings = cfg.load()
    except Exception as exc:  # noqa: BLE001 - the same words `config check` has for it
        typer.echo(f"config invalid: {exc}", err=True)
        raise typer.Exit(code=1) from None
    level = resolve_level(settings.log_level)
    set_level(max(level, logging.WARNING) if quiet and level > logging.DEBUG else level)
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
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="With --summary, show clont's own log too."
    ),
) -> None:
    """Collect from read-only cloud providers, detect events, dispatch to channels."""
    # a scan someone waits for: the report is the output, the log only when it's a problem
    quiet = bool(summary) and not verbose
    configure(logging.WARNING if quiet else logging.INFO)
    if config:
        os.environ["CLONT_CONFIG"] = config
    existed = cfg.config_path().is_file()
    path = cfg.ensure()               # write a default config on first run
    if quiet and not existed and path.is_file():
        # a typo in --config ends up here too
        typer.echo(f"no config at {path}, wrote one with defaults", err=True)
    settings, agent = _agent(quiet)

    if summary:
        summary_format = _resolve_format(fmt, summary)   # validate before collecting
        started = time.monotonic()
        generated_at = datetime.now(UTC)
        # stderr, a scan can take minutes and says nothing else
        names = ", ".join([*settings.aws, *settings.onprem, *settings.kubernetes])
        if names:
            typer.echo(f"scanning {names}, this can take a few minutes ...", err=True)
        # the ad-hoc scan is the one caller that must see today's numbers, so it
        # pays for a full refresh instead of reusing the daemon's cadence cache
        batch, _delivered = agent.run_cycle(force=True)
        live = _live(agent)
        defaulted = [
            alias for alias, site in settings.onprem.items()
            if site.default_card and _site_live(alias, live)
        ]
        report = summarize(
            batch,
            accounts=_accounts(settings, live),
            clouds=_clouds(settings),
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
                f"note: {', '.join(defaulted)} priced with {DEFAULT_CARD_NOTE}. for real "
                f"numbers write a clont.yaml with a rate_card: {_card_guides(settings, defaulted)}",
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
