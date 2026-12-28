"""what each vm and container on own iron costs a month, off one cycle's cost records.

the collector emits a day of a guest's cost, rounded to cents. a home lab's guest costs
less than that a day, so the month comes from the `monthly` it carries, not from the days
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from clont.core.models import Cloud
from clont.finops.models import CostRecord
from clont.finops.onprem.rates import HOURS_PER_MONTH

_DAYS_PER_MONTH = Decimal(HOURS_PER_MONTH) / 24
_SERVICES = frozenset({"vm", "backup", "network", "headroom"})
# proxmox's uid -> what its ui calls the guest
_KINDS = {"qemu": "vm", "lxc": "ct"}


@dataclass(frozen=True, slots=True)
class GuestSpend:
    """one guest's month: its share of the card, of the backup server's, its traffic"""

    name: str
    # `vm 100`, `ct 200`, none on vsphere where nobody knows a moref
    number: str | None
    account: str
    cluster: str
    host: str
    state: str
    vcpu: Decimal
    ram_gib: Decimal
    disk_gib: Decimal
    currency: str
    amount: Decimal
    backup: Decimal = Decimal(0)
    network: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class GuestCosts:
    """every guest, biggest first, and what the same cards cost beside them"""

    guests: list[GuestSpend] = field(default_factory=list)
    currency: str = "USD"
    # capacity no guest reserves, paid for all the same
    free: Decimal = Decimal(0)
    # what the guests of an overcommitted cluster reserve beyond it. nobody pays it twice
    over: Decimal = Decimal(0)
    # backups of a host, or of a guest that isn't there any more
    other_backups: Decimal = Decimal(0)

    @property
    def total(self) -> Decimal:
        return sum((g.amount for g in self.guests), self.free + self.other_backups - self.over)


def guest_costs(records: Iterable[CostRecord]) -> GuestCosts:
    """the guests as the last pass saw them, past days only tell the traffic"""
    ours = [
        r for r in records
        if r.cloud == str(Cloud.ONPREM) and r.service in _SERVICES and r.dimensions
    ]
    vms = [r for r in ours if r.service == "vm"]
    last: dict[str | None, date] = {}
    days: dict[tuple[str | None, str], int] = defaultdict(int)
    for record in vms:
        last[record.alias] = max(last.get(record.alias, date.min), record.period.end)
        days[_key(record)] += 1

    traffic: dict[tuple[str | None, str], Decimal] = defaultdict(Decimal)
    backup: dict[tuple[str | None, str], Decimal] = defaultdict(Decimal)
    free = over = other = Decimal(0)
    for record in ours:
        if record.service == "network":
            traffic[_key(record)] += record.cost.amount
        if record.period.end != last.get(record.alias):
            continue
        if record.service == "headroom":
            left = _number(record, "headroom_monthly")
            free += max(left, Decimal(0))
            over += max(-left, Decimal(0))
        elif record.service == "backup":
            if record.dimensions.get("moref"):
                backup[_key(record)] += _number(record, "monthly")
            else:
                other += _number(record, "monthly")

    guests = []
    for record in vms:
        if record.period.end != last[record.alias]:
            continue
        key, dims = _key(record), record.dimensions
        moved = (traffic[key] / days[key] * _DAYS_PER_MONTH).quantize(Decimal("0.01"))
        guests.append(
            GuestSpend(
                name=record.resource.resource_id,
                number=_guest_number(dims.get("moref", "")),
                account=record.alias or "",
                cluster=dims.get("cluster", ""),
                host=dims.get("host", ""),
                state=dims.get("state", ""),
                # an lxc with no core limit is billed on what it runs at
                vcpu=_number(record, "billed_vcpu" if "billed_vcpu" in dims else "vcpu"),
                ram_gib=_number(record, "ram_gib"),
                disk_gib=_number(record, "disk_gib"),
                currency=record.cost.currency,
                amount=_number(record, "monthly") + backup[key] + moved,
                backup=backup[key],
                network=moved,
            )
        )
    guests.sort(key=lambda g: (-g.amount, g.account, g.name))
    currency = guests[0].currency if guests else "USD"
    return GuestCosts(guests=guests, currency=currency, free=free, over=over, other_backups=other)


def _key(record: CostRecord) -> tuple[str | None, str]:
    return record.alias, record.dimensions.get("moref", "")


def _number(record: CostRecord, key: str) -> Decimal:
    return Decimal(record.dimensions.get(key) or 0)


def _guest_number(uid: str) -> str | None:
    kind, _, vmid = uid.partition("/")
    return f"{_KINDS[kind]} {vmid}" if kind in _KINDS else None
