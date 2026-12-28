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
    """Scan a fake vCenter, Proxmox cluster and AWS account, print the waste report. Offline, no creds."""
    # imported here so the fakes only cost this command
    from clont.demo import MARK, has_aws, scan

    if has_aws():
        typer.echo("scanning a fake vcenter, proxmox cluster and aws account ...", err=True)
    else:
        typer.echo(
            "scanning a fake vcenter and proxmox cluster ... "
            "(pip install 'clont[demo]' adds an aws account)",
            err=True,
        )
    summary = scan(logging.WARNING if verbose else logging.ERROR)
    typer.echo(f"*** {MARK} ***")
    typer.echo(render(summary, SummaryFormat.REPORT), nl=False)
    typer.echo(f"*** {MARK} ***")
    typer.echo("run it on your own: clont run --once --summary report.txt", err=True)
