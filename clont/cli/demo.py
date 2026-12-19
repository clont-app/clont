"""`clont demo` - the shareable report, on fake data"""

from __future__ import annotations

import logging

import typer

from clont.reporting.summary import SummaryFormat, render


def demo(
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="show clont's own warnings while the demo scans"
    ),
) -> None:
    """Scan a fake AWS account, vCenter and Proxmox cluster, print the waste report. Offline, no creds."""
    # imported here so a missing moto only costs this command
    from clont.demo import MARK, DemoUnavailable, scan

    typer.echo("scanning a fake aws account, vcenter and proxmox cluster ...", err=True)
    try:
        summary = scan(logging.WARNING if verbose else logging.ERROR)
    except DemoUnavailable as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"*** {MARK} ***")
    typer.echo(render(summary, SummaryFormat.REPORT), nl=False)
    typer.echo(f"*** {MARK} ***")
    typer.echo("run it on your own: clont run --once --summary report.txt", err=True)
