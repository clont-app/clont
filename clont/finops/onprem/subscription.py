"""proxmox ve support subscriptions, read off each node: what they cost at list, and what
an operator should know before the next invoice.

pve sells them per cpu socket per year, one level per node: community, basic, standard,
premium. a cluster is supported only when every node has the same level, so a mixed
cluster is flagged, and so is a node whose subscription lapsed or is due soon.

the money is proxmox's eur list price. it goes on a pool's card only when the operator
says what a euro is in the card's currency (`subscription.eur_rate`) and the card has no
`licenses` line of its own: clont never prices a line it guessed. a pool priced per node
puts each node's subscription on that node's card, so a premium node's vms pay for it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from clont.finops.onprem.config import SubscriptionConfig
    from clont.providers.onprem.inventory import Host, Pool, Subscription

LEVELS = ("community", "basic", "standard", "premium")
LAPSED = ("expired", "invalid", "suspended")
_MONTHS = Decimal(12)


@dataclass(frozen=True, slots=True)
class Notice:
    """a finding with no saving, the waste pass prices it at zero"""

    kind: str
    resource_id: str
    summary: str


def read(pool: Pool) -> list[tuple[Host, Subscription]]:
    """the nodes whose subscription was read. vsphere has none, a node that is down keeps
    the one last read"""
    return [(host, host.subscription) for host in pool.hosts if host.subscription is not None]


def sockets(host: Host, sub: Subscription) -> int:
    # what this node's subscription covers: the key's count, else the host's sockets
    return sub.sockets or host.sockets or 1


def yearly_eur(pool: Pool, prices: SubscriptionConfig) -> Decimal:
    """every active subscription in the pool at list, a year"""
    return sum(
        (
            prices.price(sub.level) * sockets(host, sub)
            for host, sub in read(pool)
            if sub.active and sub.level
        ),
        Decimal(0),
    )


def licenses_monthly(pool: Pool, prices: SubscriptionConfig | None) -> Decimal | None:
    """the pool's subscriptions a month in the card's currency, none unless the operator
    gave the exchange rate and some node has one"""
    if prices is None or prices.eur_rate is None:
        return None
    if not any(sub.active for _, sub in read(pool)):
        return None
    return yearly_eur(pool, prices) * prices.eur_rate / _MONTHS


def node_licenses_monthly(pool: Pool, prices: SubscriptionConfig | None) -> dict[str, Decimal]:
    """each node's active subscription a month in the card's currency, for a pool priced
    per node. empty unless the operator gave the exchange rate"""
    if prices is None or prices.eur_rate is None:
        return {}
    return {
        host.name: prices.price(sub.level) * sockets(host, sub) * prices.eur_rate / _MONTHS
        for host, sub in read(pool)
        if sub.active and sub.level
    }


def card(card: dict, pool: Pool, prices: SubscriptionConfig | None) -> dict:
    """the pool's card with its subscriptions as the `licenses` line, if it has none. priced
    per node, each node's goes on its own card, unless that card has a `licenses` line"""
    lines = card.get("rate_card") or {}
    if "licenses" in lines:
        return card
    nodes = card.get("node_cards")
    if nodes:
        per_node = node_licenses_monthly(pool, prices)
        added = {
            name: {**(nodes.get(name) or {}), "licenses": monthly}
            for name, monthly in per_node.items()
            if "licenses" not in (nodes.get(name) or {})
        }
        return {**card, "node_cards": {**nodes, **added}} if added else card
    monthly = licenses_monthly(pool, prices)
    if monthly is None:
        return card
    return {**card, "rate_card": {**lines, "licenses": monthly}}


def dimensions(pool: Pool, prices: SubscriptionConfig | None, own: dict) -> dict[str, str]:
    """what the pool record says of them. `own` is the card before `card()` touched it"""
    rows = read(pool)
    if not rows or prices is None:
        return {}
    states = Counter(sub.level if sub.active else sub.status for _, sub in rows)
    active = [(host, sub) for host, sub in rows if sub.active]
    out = {
        "subscription": ",".join(f"{state}={n}" for state, n in sorted(states.items())),
        "subscription_sockets": str(sum(sockets(host, sub) for host, sub in active)),
        "subscription_list_eur_year": f"{yearly_eur(pool, prices):f}",
    }
    due = [sub.next_due for _, sub in active if sub.next_due is not None]
    if due:
        out["subscription_next_due"] = min(due).isoformat()
    if "licenses" in (own.get("rate_card") or {}):
        out["licenses_from"] = "card"
    elif own.get("node_cards"):
        nodes = own["node_cards"]
        priced = node_licenses_monthly(pool, prices)
        froms = {"card" for card in nodes.values() if "licenses" in card}
        if any("licenses" not in (nodes.get(name) or {}) for name in priced):
            froms.add("subscription")
        if froms:
            out["licenses_from"] = ",".join(sorted(froms))
    elif licenses_monthly(pool, prices) is not None:
        out["licenses_from"] = "subscription"
    return out


def notices(pool: Pool, prices: SubscriptionConfig, today: date) -> list[Notice]:
    """a mixed cluster, a lapsed node, a renewal inside `renew_days`"""
    rows = read(pool)
    out: list[Notice] = []
    # active with no level is a token without Sys.Audit on the node: unknown, not none
    known = [(host, sub) for host, sub in rows if sub.active or sub.status != "active"]
    level = {host.name: sub.level if sub.active else None for host, sub in known}
    held = {lvl for lvl in level.values() if lvl}
    if len(known) > 1 and held and len(set(level.values())) > 1:
        out.append(_mixed(pool, known, level, held, prices))
    for host, sub in rows:
        if sub.status in LAPSED:
            reason = f" ({sub.message})" if sub.message else ""
            out.append(
                Notice(
                    "subscription-lapsed",
                    host.name,
                    f"{host.name}'s subscription is {sub.status}{reason}: an inactive "
                    "subscription gets no enterprise repository updates and no support",
                )
            )
        elif sub.active and sub.level and sub.next_due is not None:
            days = (sub.next_due - today).days
            if days > prices.renew_days:
                continue
            when = f"in {days} days" if days >= 0 else f"{-days} days ago"
            n = sockets(host, sub)
            out.append(
                Notice(
                    "subscription-renewal",
                    host.name,
                    f"{host.name}'s {sub.level} subscription is due "
                    f"{sub.next_due.isoformat()}, {when}: "
                    f"{_eur(prices.price(sub.level) * n)} a year at list for {n} socket(s)",
                )
            )
    return out


def _mixed(
    pool: Pool,
    rows: list[tuple[Host, Subscription]],
    level: dict[str, str | None],
    held: set[str],
    prices: SubscriptionConfig,
) -> Notice:
    top = max(held, key=LEVELS.index)
    groups: dict[str, list[str]] = {}
    for host, sub in rows:
        groups.setdefault(sub.level if sub.active else f"none ({sub.status})", []).append(
            host.name
        )
    shown = "; ".join(f"{state} on {', '.join(names)}" for state, names in groups.items())
    behind = [(host, sub) for host, sub in rows if level[host.name] != top]
    cost = sum(
        (
            (prices.price(top) - (prices.price(sub.level) if sub.active and sub.level else 0))
            * sockets(host, sub)
            for host, sub in behind
        ),
        Decimal(0),
    )
    names = ", ".join(host.name for host, _ in behind)
    return Notice(
        "subscription-mixed",
        pool.name,
        f"{pool.name} runs mixed subscriptions: {shown}. proxmox supports a cluster only "
        f"when every node has the same level: {names} at {top} is {_eur(cost)} more a "
        "year at list",
    )


def _eur(value: Decimal) -> str:
    return f"€{value:,.0f}"
