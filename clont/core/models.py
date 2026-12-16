"""Shared value types used by both finops and monitoring domains.

These are deliberately cloud-agnostic so that `reporting/` can render results
from any provider uniformly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum


class Cloud(StrEnum):
    AWS = "aws"
    GCP = "gcp"
    AZURE = "azure"
    ONPREM = "onprem"  # own iron: vsphere, proxmox, bare metal. alias = site, dimensions carry the cluster


@dataclass(frozen=True, slots=True)
class Money:
    """A monetary amount in a given currency."""

    amount: Decimal
    currency: str = "USD"


@dataclass(frozen=True, slots=True)
class Period:
    """A closed date range [start, end] used to scope queries."""

    start: date
    end: date


@dataclass(frozen=True, slots=True)
class CloudResource:
    """Identity of a single cloud resource, used to correlate finops + monitoring."""

    cloud: Cloud
    service: str          # e.g. "ec2", "s3"
    resource_id: str      # e.g. instance id, bucket name
    region: str | None = None
    alias: str | None = None      # account alias (e.g. "prod") for attribution
    # owner hints for alert routing. tags are sorted (key, value) pairs so it stays hashable,
    # place is where it lives on own iron, e.g. ("/dc1/vm/payments", "cluster-a")
    tags: tuple[tuple[str, str], ...] = ()
    place: tuple[str, ...] = ()