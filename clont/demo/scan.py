"""one real scan cycle over fake data: a made-up vcenter, a made-up proxmox cluster and,
with moto there, an aws account

everything the demo changes in the process is put back on the way out: the env (aws
creds, CLONT_CONFIG), logging, the socket module and the on-prem provider class. the
user's clont.yaml and ~/.aws are never read, and nothing leaves the box — moto passes an
unmocked service straight to the network, so sockets are shut for the duration
"""

from __future__ import annotations

import logging
import os
import socket
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

from clont.demo import aws as fake_aws
from clont.demo import proxmox as fake_proxmox
from clont.demo import vsphere as fake_vsphere
from clont.reporting.summary import ScanSummary, summarize


def has_aws() -> bool:
    """moto fakes the aws account. the docker image and a plain install don't have it"""
    try:
        from moto import mock_aws  # noqa: F401
    except ImportError:
        return False
    return True


def _no_network(*args, **kwargs):
    raise OSError("clont demo is offline, no network")


@contextmanager
def _offline() -> Iterator[None]:
    saved = (
        socket.socket.connect,
        socket.socket.connect_ex,
        socket.getaddrinfo,
        socket.create_connection,
    )
    socket.socket.connect = _no_network  # type: ignore[method-assign]
    socket.socket.connect_ex = _no_network  # type: ignore[method-assign]
    socket.getaddrinfo = _no_network  # type: ignore[assignment]
    socket.create_connection = _no_network  # type: ignore[assignment]
    try:
        yield
    finally:
        (
            socket.socket.connect,
            socket.socket.connect_ex,
            socket.getaddrinfo,
            socket.create_connection,
        ) = saved


@contextmanager
def _fake_env(scratch: Path) -> Iterator[None]:
    saved = dict(os.environ)
    for key in list(os.environ):
        if key.startswith(("AWS_", "CLONT_")):
            del os.environ[key]
    nowhere = str(scratch / "missing")
    os.environ.update(
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_SESSION_TOKEN="testing",
        AWS_DEFAULT_REGION="us-east-1",
        # never fall back to the user's ~/.aws or the instance metadata
        AWS_CONFIG_FILE=nowhere,
        AWS_SHARED_CREDENTIALS_FILE=nowhere,
        AWS_EC2_METADATA_DISABLED="true",
        # a refused socket is final here, botocore would back off ~10 s on it
        AWS_MAX_ATTEMPTS="1",
        # a config path with no file behind it: Config() then reads nothing but our args
        CLONT_CONFIG=str(scratch / "clont.yaml"),
        # moto's stock amis bring ~1000 snapshots that would bury the seeded ones
        MOTO_EC2_LOAD_DEFAULT_AMIS="false",
    )
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


@contextmanager
def _quiet(level: int) -> Iterator[None]:
    root = logging.getLogger()
    saved = root.level
    if not root.handlers:
        logging.basicConfig(format="%(levelname)-7s %(name)s: %(message)s")
    root.setLevel(level)
    try:
        yield
    finally:
        root.setLevel(saved)


def _demo_provider(alias: str, site, **kwargs):
    if site.inventory is not None and site.inventory.kind == "proxmox":
        return fake_proxmox.DemoProvider(alias, site, **kwargs)
    return fake_vsphere.DemoProvider(alias, site, **kwargs)


@contextmanager
def _fake_onprem() -> Iterator[None]:
    from clont.agent import bootstrap

    saved = bootstrap.OnPremProvider
    bootstrap.OnPremProvider = _demo_provider  # type: ignore[misc,assignment]
    try:
        yield
    finally:
        bootstrap.OnPremProvider = saved  # type: ignore[misc]


def _config(aws: bool):
    from clont.core.config import Config

    account = {"role_arn": fake_aws.ROLE_ARN, "regions": list(fake_aws.REGIONS)}
    return Config(
        log_level="error",
        aws={fake_aws.ALIAS: account} if aws else {},
        onprem={
            fake_vsphere.ALIAS: fake_vsphere.config(),
            fake_proxmox.ALIAS: fake_proxmox.config(),
        },
    )


def scan(log_level: int = logging.ERROR) -> ScanSummary:
    """seed, run one forced cycle, summarize it"""
    from clont.agent.bootstrap import build_agent

    aws = has_aws()
    if aws:
        from moto import mock_aws
    else:
        mock_aws = nullcontext
    started = time.monotonic()
    generated_at = datetime.now(UTC)
    with (
        tempfile.TemporaryDirectory(prefix="clont-demo-") as scratch,
        _fake_env(Path(scratch)),
        _offline(),
        _quiet(log_level),
        _fake_onprem(),
        mock_aws(),  # last in, first out: moto is gone before the env comes back
    ):
        if aws:
            fake_aws.seed()
        batch, _ = build_agent(_config(aws)).run_cycle(force=True)
    return summarize(
        batch,
        accounts=[*([fake_aws.ALIAS] if aws else []), fake_vsphere.ALIAS, fake_proxmox.ALIAS],
        clouds=["aws", "onprem"] if aws else ["onprem"],
        duration_seconds=time.monotonic() - started,
        generated_at=generated_at,
    )
