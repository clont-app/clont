"""Rate-card allocation: the operator's pool cost over the capacity we measured.

A datacenter sends no invoice, so clont never guesses a price. The operator gives the
monthly cost of one pool, the collector measures that pool's capacity, and the division
is the whole product:

    pool_monthly        = sum of the rate-card lines
    rate_vcpu_hour      = pool_monthly * weights.cpu     / (vcpu * hours)
    rate_ram_gib_hour   = pool_monthly * weights.ram     / (ram_gib * hours)
    rate_storage_gib_mo = pool_monthly * weights.storage / storage_gib

Each vm is then charged twice — on what it reserved and on what it actually used — and
the gap between the two is the waste report.

One pool per call, and a pool is a *cluster* (or a standalone host), never a site:
different clusters are different hardware generations and different licensing, so
averaging them hides the comparison the report exists for. Sharing a site card out over
its clusters and merging in what is a cluster's own happens in config, line by line; by
the time it arrives here it is one flat card.

Three things this module refuses to do, because each turns a missing measurement into a
number that reads as measured:

* a zero in `capacity` raises — that is a failed inventory pass, not a free datacenter
* an empty (or all-zero) rate card raises — a $0.00 report is worse than no report
* an unrecognised rate-card line or weight raises instead of being dropped — a typo
  would quietly lower the pool, and every number below it

Overcommit and headroom are *reported*, never clamped: 1.5x oversubscribed charges 1.5x
the pool and headroom goes negative, which is the single number a capacity conversation
needs. Money comes back unrounded; quantizing is the report's job.

**Mixed hardware.** One cluster often runs two generations side by side, and one rate
per core bills a vm on the old 16-core box the same as one on the new 128-core box. So
a payload may carry `nodes`, every host of the pool with its iron and the card of its
own (`{}` for a node with none). Then the pool card is the *shared* part — the switch,
the san, staff — spread over every core and GiB as above, and each node's own card is
spread over that node's cores and GiB alone. A vm pays its node's rate:

    rate_vcpu_hour(node) = shared * w.cpu / (vcpu * hours) + own * w.cpu / (node vcpu * hours)

Storage stays pool-wide, the datastores are the cluster's: the shared card plus every
node's, times weights.storage, over storage_gib. A node card with no iron to spread it
on (a node the pass could not read) goes to the shared part, so the pool still pays for
it. With no `nodes` this is the single-rate pool above, to the digit.

`node_weights` splits the nodes' own cards when `weights` isn't for them: a cluster's part
of a site card comes with weights worked out for that part alone.
"""

from __future__ import annotations

from decimal import Decimal

from clont.core.errors import ConfigError

HOURS_PER_MONTH = 730
DEFAULT_WEIGHTS = {"cpu": 0.5, "ram": 0.3, "storage": 0.2}

# what an operator may put on a card. hardware is either an amortization line or
# capex over a lifetime
COST_LINES = (
    "hardware_amortization",
    "power_and_cooling",
    "rack_and_network",
    "licenses",
    "support",
    "staff",
)
CAPEX_LINES = ("hardware_capex", "lifetime_months")

_CAPACITY = ("vcpu", "ram_gib", "storage_gib")
_WEIGHTS = ("cpu", "ram", "storage")
_USAGE = ("vcpu", "ram_gib", "disk_gib")

_WEIGHT_SUM_TOLERANCE = Decimal("0.000001")


def allocate(payload: dict) -> dict:
    """Charge one pool's vms against its rate card.

    in : {hours_per_month, weights, rate_card, capacity, vms, nodes?, node_weights?}
         a vm may name its `node`, a node is {rate_card, capacity: {vcpu, ram_gib}}
    out: {pool_monthly, rates, vms: {name: {provisioned, used, waste}},
          total_provisioned, total_used, headroom, allocated_ratio, overcommit}
         plus, with nodes: shared_monthly, shared_rates, nodes: {name: {monthly, rates,
         overcommit}}, folded (node cards with no iron, paid by the shared part)
    """
    hours = _positive(payload.get("hours_per_month", HOURS_PER_MONTH), "hours_per_month")
    weights = _weights(payload.get("weights"))
    node_weights = _weights(payload["node_weights"]) if payload.get("node_weights") else weights
    capacity = _capacity(payload.get("capacity") or {})
    raw_nodes = payload.get("nodes")
    if not raw_nodes:
        shared = pool_monthly(payload.get("rate_card") or {})
        placed, folded = {}, []
    else:
        # the nodes may carry every line, so the shared card can be empty
        shared = card_total(payload.get("rate_card") or {})
        placed, folded, spread = _nodes(raw_nodes)
        shared += spread
    owned = sum((own for own, _ in placed.values()), Decimal(0))
    pool = shared + owned
    if pool <= 0:
        raise ConfigError("rate card totals 0, nothing to allocate")

    money = {key: shared * weights[key] + owned * node_weights[key] for key in _WEIGHTS}
    rates = {
        "vcpu_hour": money["cpu"] / (capacity["vcpu"] * hours),
        "ram_gib_hour": money["ram"] / (capacity["ram_gib"] * hours),
        "storage_gib_month": money["storage"] / capacity["storage_gib"],
    }
    shared_rates = {
        "vcpu_hour": shared * weights["cpu"] / (capacity["vcpu"] * hours),
        "ram_gib_hour": shared * weights["ram"] / (capacity["ram_gib"] * hours),
        "storage_gib_month": rates["storage_gib_month"],
    }
    per_node = {
        name: {
            "vcpu_hour": shared_rates["vcpu_hour"]
            + own * node_weights["cpu"] / (iron["vcpu"] * hours),
            "ram_gib_hour": shared_rates["ram_gib_hour"]
            + own * node_weights["ram"] / (iron["ram_gib"] * hours),
            "storage_gib_month": rates["storage_gib_month"],
        }
        for name, (own, iron) in placed.items()
    }

    vms: dict[str, dict[str, float]] = {}
    reserved = dict.fromkeys(_USAGE, Decimal(0))
    on_node = {name: dict.fromkeys(_USAGE, Decimal(0)) for name in placed}
    total_provisioned = Decimal(0)
    total_used = Decimal(0)
    for entry in payload.get("vms") or []:
        name = str(entry.get("name") or "").strip()
        if not name:
            raise ConfigError("a vm has no name")
        if name in vms:  # the result is keyed by name, a dup would eat a vm silently
            raise ConfigError(f"duplicate vm name {name!r}")
        provisioned = _usage(entry.get("provisioned"), f"{name}.provisioned")
        # nothing measured -> charge what was reserved, never invent waste
        measured = entry.get("used")
        used = _usage(measured, f"{name}.used") if measured is not None else provisioned

        node = entry.get("node")
        if not raw_nodes:
            billed_at = rates
        else:
            # a vm on no node it knows of pays the shared part alone
            billed_at = per_node.get(node, shared_rates)
        provisioned_cost = _cost(provisioned, billed_at, hours)
        used_cost = _cost(used, billed_at, hours)
        vms[name] = {
            "provisioned": float(provisioned_cost),
            "used": float(used_cost),
            "waste": float(provisioned_cost - used_cost),
        }
        for field in _USAGE:
            reserved[field] += provisioned[field]
            if node in on_node:
                on_node[node][field] += provisioned[field]
        total_provisioned += provisioned_cost
        total_used += used_cost

    result = {
        "pool_monthly": float(pool),
        "hours_per_month": float(hours),
        # printed in the report next to every number they produced, they're arguable
        "weights": {key: float(value / pool) for key, value in money.items()},
        "capacity": {key: float(value) for key, value in capacity.items()},
        "rates": {key: float(value) for key, value in rates.items()},
        "vms": vms,
        "total_provisioned": float(total_provisioned),
        "total_used": float(total_used),
        "headroom": float(pool - total_provisioned),
        "allocated_ratio": float(total_provisioned / pool),
        "overcommit": {
            "vcpu": float(reserved["vcpu"] / capacity["vcpu"]),
            "ram": float(reserved["ram_gib"] / capacity["ram_gib"]),
            "storage": float(reserved["disk_gib"] / capacity["storage_gib"]),
        },
    }
    if raw_nodes:
        result["shared_monthly"] = float(shared)
        result["shared_rates"] = {key: float(value) for key, value in shared_rates.items()}
        result["nodes"] = {
            name: {
                "monthly": float(own),
                "rates": {key: float(value) for key, value in per_node[name].items()},
                "overcommit": {
                    "vcpu": float(on_node[name]["vcpu"] / iron["vcpu"]),
                    "ram": float(on_node[name]["ram_gib"] / iron["ram_gib"]),
                },
            }
            for name, (own, iron) in placed.items()
        }
        result["folded"] = folded
    return result


def node_rates(priced: dict, node: str | None) -> tuple[dict[str, float], dict[str, float]]:
    """the rates a vm on `node` is billed at, and the overcommit that applies to it.
    a pool priced as one gives every vm the pool's"""
    nodes = priced.get("nodes")
    if nodes is None:
        return priced["rates"], priced["overcommit"]
    if node in nodes:
        return nodes[node]["rates"], nodes[node]["overcommit"]
    return priced["shared_rates"], priced["overcommit"]


def pool_monthly(card: dict) -> Decimal:
    """What one pool costs its owner per month. public so config can reject a dead card early."""
    if not card:
        raise ConfigError("rate card is empty, nothing to allocate")
    total = card_total(card)
    if total <= 0:
        raise ConfigError("rate card totals 0, nothing to allocate")
    return total


def card_total(card: dict) -> Decimal:
    """the card's lines summed, zero allowed: a mixed-hardware pool's shared part may be.
    public so config checks a shared card by the allocator's own rule"""
    unknown = sorted(set(card) - set(COST_LINES) - set(CAPEX_LINES))
    if unknown:
        raise ConfigError(f"unknown rate-card line(s): {', '.join(unknown)}")

    total = sum((_non_negative(card[key], key) for key in COST_LINES if key in card), Decimal(0))
    if (capex := card.get("hardware_capex")) is not None:
        lifetime = card.get("lifetime_months")
        if lifetime is None:
            raise ConfigError("hardware_capex needs lifetime_months to amortize over")
        total += _non_negative(capex, "hardware_capex") / _positive(lifetime, "lifetime_months")
    # a lifetime with no capex comes from the site card and has nothing to divide
    return total


_Placed = dict[str, tuple[Decimal, dict[str, Decimal]]]


def _nodes(raw: object) -> tuple[_Placed, list[str], Decimal]:
    """node -> (its own monthly, its iron), the cards with no iron, and what those cost"""
    if not isinstance(raw, dict):
        raise ConfigError("nodes is not a mapping")
    placed: _Placed = {}
    folded: list[str] = []
    spread = Decimal(0)
    for name, entry in raw.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"node {name!r} is not a mapping")
        own = card_total(entry.get("rate_card") or {})
        iron = entry.get("capacity") or {}
        vcpu = _non_negative(iron.get("vcpu", 0), f"nodes.{name}.vcpu")
        ram = _non_negative(iron.get("ram_gib", 0), f"nodes.{name}.ram_gib")
        if vcpu == 0 or ram == 0:
            # nothing to put a vm on, but the iron is still paid for
            if own > 0:
                folded.append(str(name))
            spread += own
            continue
        placed[str(name)] = (own, {"vcpu": vcpu, "ram_gib": ram})
    return placed, folded, spread


def _capacity(raw: dict) -> dict[str, Decimal]:
    # unknown keys are fine here: capacity is ours, not the operator's, and a collector
    # may well carry sockets/cores alongside
    capacity = {}
    for key in _CAPACITY:
        if key not in raw:
            raise ConfigError(f"capacity.{key} is missing")
        value = _non_negative(raw[key], f"capacity.{key}")
        if value == 0:
            raise ConfigError(f"capacity.{key} is zero, inventory failed")
        capacity[key] = value
    return capacity


def _weights(raw: dict | None) -> dict[str, Decimal]:
    raw = DEFAULT_WEIGHTS if raw is None else raw
    if missing := [key for key in _WEIGHTS if key not in raw]:
        raise ConfigError(f"weights missing: {', '.join(missing)}")
    if unknown := sorted(set(raw) - set(_WEIGHTS)):
        raise ConfigError(f"unknown weight(s): {', '.join(unknown)}")
    weights = {key: _non_negative(raw[key], f"weights.{key}") for key in _WEIGHTS}
    # they split one pool between them, so they have to add up to it
    if abs(sum(weights.values()) - 1) > _WEIGHT_SUM_TOLERANCE:
        raise ConfigError(f"weights must sum to 1.0, got {sum(weights.values())}")
    return weights


def _usage(raw: object, where: str) -> dict[str, Decimal]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} is missing")
    # a field left out is zero, a vm with no disk of its own is normal
    return {key: _non_negative(raw.get(key, 0), f"{where}.{key}") for key in _USAGE}


def _cost(usage: dict[str, Decimal], rates: dict[str, Decimal], hours: Decimal) -> Decimal:
    return (
        usage["vcpu"] * hours * rates["vcpu_hour"]
        + usage["ram_gib"] * hours * rates["ram_gib_hour"]
        + usage["disk_gib"] * rates["storage_gib_month"]
    )


def _number(value: object, where: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        raise ConfigError(f"{where} is not a number: {value!r}")
    try:
        # str() first, Decimal(0.1) would carry the float's binary error into money
        number = Decimal(str(value))
    except ArithmeticError:
        raise ConfigError(f"{where} is not a number: {value!r}") from None
    if not number.is_finite():
        raise ConfigError(f"{where} is not finite: {value!r}")
    return number


def _non_negative(value: object, where: str) -> Decimal:
    number = _number(value, where)
    if number < 0:
        raise ConfigError(f"{where} is negative: {value!r}")
    return number


def _positive(value: object, where: str) -> Decimal:
    number = _number(value, where)
    if number <= 0:
        raise ConfigError(f"{where} must be above zero, got {value!r}")
    return number
