"""The on-prem collector: one inventory pass, one rate card per pool, `CostRecord`s out.

This is the join between the two halves that already exist — `inventory.py` measures a
pool, `config.py` prices it, `rates.allocate()` divides one by the other — and it emits
the same `CostRecord` the aws collectors do, so the digest, spike, forecast, budget and
showback detectors work on own iron with no changes at all.

Four decisions live here, and they are the ones that make the numbers add up:

* **a day's run-rate, stamped on one day**, like `public_ipv4`: the pass sees *now*, and
  the detectors key on `period.end`. A day is `24/730` of the monthly pool, never 1/30 or
  1/31 — the 730-hour month is what the printed $/vcpu-hour is derived from, so any other
  divisor would make the two disagree
* **one record per vm**, because showback over own iron is the whole point: the vm is the
  thing an operator can attribute, and `dimensions` carries its cluster and host
* **the leftover pool cost is emitted too**, as a `headroom` record. The operator pays for
  the whole cluster whether it is full or not, so without that line the site's total spend
  would be the sum of its vms and quietly under-report the real bill. An overcommitted
  pool has no leftover, so the money is zero — but the *signed* figure rides along as
  `headroom_monthly`, next to `allocated_ratio`, because a clamp that hides the overshoot
  is how a report ends up disagreeing with the invoice without saying so
* **a pool that cannot be priced is skipped, not fatal.** One cluster with no datastore
  mounted must not blank the spend for the rest of the site; but if *every* pool fails
  the collector raises, because a $0.00 report is worse than an error

**proxmox traffic is metered and priced only on ask**: each guest's bytes a day off the
rrd ride on its record (`net_in_gib`, `net_out_gib`), and with `network.price_*_gib` set
a `network` record per guest a day adds them as spend on top of the card.

**The cost of a record is always what the vm reserved**, never the p95 it ran at — that
is the money the operator's invoice is made of, and a spend line that quietly billed
measured usage would make the site total smaller than the bill. The measured half rides
along as dimensions (`used_daily`, `waste_daily`, `cpu_pct`, `ram_pct`, `samples`), which
is what lets the showback report split one unchanged number into used and wasted. A vm
with too little history carries `measured=no` and no usage keys at all — an absent
measurement is not zero usage.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from clont.core.errors import ConfigError
from clont.core.logging import get_logger
from clont.core.models import Cloud, CloudResource, Money, Period
from clont.core.registry import register
from clont.finops.models import CostRecord, Recommendation
from clont.finops.onprem import backups, subscription
from clont.finops.onprem.rates import HOURS_PER_MONTH, allocate, node_rates
from clont.providers.onprem.history import Rebuilt, Traffic
from clont.providers.onprem.inventory import Pool, SiteInventory, vm_place
from clont.providers.onprem.metrics import Usage
from clont.providers.onprem.pbs import BackupSite
from clont.providers.onprem.provider import OnPremProvider

log = get_logger("clont.finops.onprem")

_USD = "USD"
_SERVICE = "onprem"
_VM = "vm"
_HEADROOM = "headroom"
_NETWORK = "network"
_BACKUP = "backup"
# the month the rates are quoted against, so a day is this share of it
_DAY_SHARE = Decimal(24) / Decimal(HOURS_PER_MONTH)
_CENT = Decimal("0.01")


@register("finops", Cloud.ONPREM, _SERVICE)
class OnPremCostCollector:
    cloud = Cloud.ONPREM
    service = _SERVICE
    # a vcenter pass is free and cheap, but nothing in it moves by the minute
    collect_every_seconds = 3600
    recommend_every_seconds = 86400

    def __init__(self, provider: OnPremProvider, tuning=None) -> None:
        self._provider = provider
        self._required = tuple(getattr(tuning, "required_tags", None) or ())
        self._kept: BackupSite | None = None

    def collect(self, period: Period) -> list[CostRecord]:
        site = self._provider.inventory()
        built = self._history(period)
        traffic = built.traffic if built is not None else {}
        self._kept = self._read_backups()
        day = period.end
        records: list[CostRecord] = []
        failed: list[str] = []
        for pool in site.pools:
            try:
                records.extend(
                    self._pool_records(pool, day, site.usage, traffic=traffic.get(day))
                )
            except ConfigError as exc:
                # a pool with no capacity is a failed measurement, not free iron
                log.warning("%s: pool %s not priced: %s", self._provider.alias, pool.key, exc)
                failed.append(pool.key)
        if failed and not records:
            raise ConfigError(f"no pool could be priced: {', '.join(failed)}")
        records.extend(self._backup_records(site, day))
        self._log_leftovers(site)
        self._log_cpu_rule(site)
        return records + self._past(period, built)

    def _read_backups(self) -> BackupSite | None:
        ask = getattr(self._provider, "backups", None)
        return ask() if callable(ask) else None

    def _backup_config(self):
        return getattr(self._provider.site, "backup", None)

    def _backup_records(self, site: SiteInventory, day: date, source: str | None = None):
        """each group's share of the backup server's card that day, and each store's free
        part. nothing without a card: then the sizes ride on the guests' records only"""
        config = self._backup_config()
        kept = self._kept
        monthly = config.monthly() if config is not None else None
        if kept is None or monthly is None:
            return []
        until = backups.end_of(day)
        when = Period(start=day, end=day)
        placed = {vm.uid: (pool, vm) for pool in site.pools for vm in pool.vms}
        labels = {uid: label for pool in site.pools for uid, label in pool.labels().items()}
        records: list[CostRecord] = []
        for part in backups.split(kept, monthly, until):
            store = part.store
            for group in store.groups:
                share = part.groups.get(group.key)
                whose = (group, config.namespaces, kept.elsewhere)
                ours = backups.mine(*whose)
                if share is None or not (ours or backups.unpaid(*whose)):
                    continue
                # another cluster has a guest 100 too
                found = placed.get(group.guest_uid or "") if ours else None
                dims = {
                    "pool_kind": "backup",
                    "backup_server": kept.endpoint,
                    "backup_store": store.name,
                    "backup_group": f"{group.kind}/{group.id}",
                    "monthly": _num(share),
                } | _backup_dimensions([group], until)
                if group.ns:
                    dims["backup_ns"] = group.ns
                if source:
                    dims["source"] = source
                if found is not None:
                    pool, vm = found
                    resource = CloudResource(
                        cloud=Cloud.ONPREM, service=_BACKUP, resource_id=labels[vm.uid],
                        region=pool.key, alias=self._provider.alias, tags=vm.tags or (),
                        place=vm_place(vm, pool),
                    )
                    dims |= {"cluster": pool.key, "host": vm.host or "", "moref": vm.uid}
                    tags = record_tags(vm.tags, self._required)
                else:
                    resource = CloudResource(
                        cloud=Cloud.ONPREM, service=_BACKUP, resource_id=group.key,
                        region=f"pbs/{store.name}", alias=self._provider.alias,
                    )
                    # not a guest of this site: gone, or another site's. waste tells which
                    dims |= {
                        "cluster": f"pbs/{store.name}",
                        "guest": "not-here" if group.guest_uid else "host",
                    }
                    tags = record_tags(None, self._required)
                records.append(
                    CostRecord(
                        cloud=str(Cloud.ONPREM), service=_BACKUP, period=when,
                        alias=self._provider.alias, cost=self._day_cost(float(share)),
                        resource=resource, tags=tags, dimensions=dims,
                    )
                )
            if config.namespaces:
                # the free space is the box's owner's, the site without a namespace
                continue
            used = store.used_gib
            records.append(
                CostRecord(
                    cloud=str(Cloud.ONPREM), service=_HEADROOM, period=when,
                    alias=self._provider.alias, cost=self._day_cost(float(part.free_monthly)),
                    dimensions={
                        "cluster": f"pbs/{store.name}",
                        "pool_kind": "backup",
                        "backup_server": kept.endpoint,
                        "backup_store": store.name,
                        "pool_monthly": _num(part.monthly),
                        "headroom_monthly": _num(part.free_monthly),
                        "total_gib": _num(store.total_gib),
                        "used_gib": _num(used),
                        "avail_gib": _num(store.avail_gib),
                        "logical_gib": _num(part.logical_gib),
                        # what dedup and compression buy: logical over what it takes
                        "dedup": _num(part.logical_gib / used) if used > 0 else "",
                        "groups": str(len(part.groups)),
                        "full_on": store.full_on.isoformat() if store.full_on else "",
                    }
                    # its backups as last read, or none if they never were
                    | ({"listed": "no"} if store.name in kept.blind else {})
                    | ({"source": source} if source else {}),
                )
            )
        return records

    def _history(self, period: Period) -> Rebuilt | None:
        """the window off the rrd where the site keeps one: its days before the pass put
        back, and every day's traffic, the pass's own day too"""
        history = getattr(self._provider, "history", None)
        if history is None:
            return None
        days = [
            period.start + timedelta(days=i) for i in range((period.end - period.start).days + 1)
        ]
        return history(days)

    def _past(self, period: Period, built: Rebuilt | None) -> list[CostRecord]:
        """the window's days before the pass, off the rrd"""
        if built is None:
            return []
        past = {day: site for day, site in built.days.items() if day < period.end}
        unreached = [day for day in built.unreached if day < period.end]
        records: list[CostRecord] = []
        for day, site in sorted(past.items()):
            for pool in site.pools:
                try:
                    records.extend(
                        self._pool_records(
                            pool, day, site.usage, source="rrd", traffic=built.traffic.get(day)
                        )
                    )
                except ConfigError as exc:
                    log.debug("%s: pool %s on %s not priced: %s", self._provider.alias,
                              pool.key, day, exc)
            records.extend(self._backup_records(site, day, source="rrd"))
        if past:
            log.info(
                "%s: %d past day(s) priced off the rrd, %s to %s",
                self._provider.alias,
                len(past),
                min(past),
                max(past),
            )
        if unreached:
            log.info(
                "%s: %d day(s) before any node's rrd have no spend, %s to %s",
                self._provider.alias,
                len(unreached),
                min(unreached),
                max(unreached),
            )
        if built.unread:
            log.info(
                "%s: no rrd for %s, priced on every past day as they are now",
                self._provider.alias,
                ", ".join(built.unread[:5]) + (" ..." if len(built.unread) > 5 else ""),
            )
        return records

    def recommendations(self, period: Period) -> list[Recommendation]:
        # this collector only ever emits spend; every finding lives in `waste.py`
        return []

    def _pool_records(
        self,
        pool: Pool,
        day: date,
        usage: dict[str, Usage] | None = None,
        source: str | None = None,
        traffic: dict[str, Traffic] | None = None,
    ) -> list[CostRecord]:
        own = self._provider.site.card_for(pool.key, pool.name)
        prices = self._prices()
        card = subscription.card(own, pool, prices)
        measured = usage or {}
        result = allocate(pool.allocation_payload(card, measured))
        if source is None and (unplaced := pool.unplaced_node_cards(own)):
            # still paid: the shared part carries it, so the pool total stays whole
            log.warning(
                "%s: pool %s has a node card for %s, which it has no node of or could not "
                "read; spread over the cluster",
                self._provider.alias,
                pool.key,
                ", ".join(unplaced),
            )
        when = Period(start=day, end=day)
        shared = {"cluster": pool.key, "pool_kind": pool.kind}
        if source:
            # a past day put back, not seen by a pass
            shared["source"] = source
        labels = pool.labels()

        records = [
            CostRecord(
                cloud=str(Cloud.ONPREM),
                service=_VM,
                period=when,
                alias=self._provider.alias,
                cost=self._day_cost(result["vms"][vm.uid]["provisioned"]),
                resource=CloudResource(
                    cloud=Cloud.ONPREM,
                    service=_VM,
                    resource_id=labels[vm.uid],
                    region=pool.key,
                    alias=self._provider.alias,
                    tags=vm.tags or (),
                    place=vm_place(vm, pool),
                ),
                tags=record_tags(vm.tags, self._required),
                dimensions=shared
                | {
                    "host": vm.host or "",
                    "state": _state(vm),
                    "moref": vm.uid,
                    # the cost is a day of this in cents, a small guest's rounds to none
                    "monthly": _num(result["vms"][vm.uid]["provisioned"]),
                    "vcpu": str(vm.vcpu),
                    "ram_gib": _num(vm.ram_gib),
                    # what it occupies is what it is billed for; the promise sits next to
                    # it so the report can show the gap thin provisioning opened
                    "disk_gib": _num(vm.committed_gib),
                    "disk_promised_gib": _num(vm.disk_gib),
                }
                # proxmox: the nodes its replication copies sit on, in its disk figure
                | ({"replicated_to": ",".join(vm.replicas)} if vm.replicas else {})
                | _node_rate_dimensions(result, vm.host)
                | _traffic_dimensions((traffic or {}).get(vm.uid))
                | self._guest_backup_dimensions(vm.uid, day)
                | _measured_dimensions(measured.get(vm.uid), result["vms"][vm.uid])
                | _cpu_dimensions(vm, measured.get(vm.uid)),
            )
            for vm in pool.vms
        ]
        headroom = result["headroom"]
        if headroom < 0:
            # the vms reserve more than the pool costs, so there is nothing left to bill
            # for — the pool still bills card x allocated_ratio, and both are dimensions
            log.info(
                "%s: pool %s is %.2fx allocated, headroom %.2f",
                self._provider.alias,
                pool.key,
                result["allocated_ratio"],
                headroom,
            )
        records.append(
            CostRecord(
                cloud=str(Cloud.ONPREM),
                service=_HEADROOM,
                period=when,
                alias=self._provider.alias,
                cost=self._day_cost(max(headroom, 0.0)),
                # the signed figure travels as a dimension: clamping the money must not
                # make an overcommitted pool look merely full
                dimensions=shared
                | _pool_dimensions(pool, result, measured)
                | subscription.dimensions(pool, prices, own)
                | {"headroom_monthly": _num(headroom)},
            )
        )
        return records + self._network_records(pool, when, shared, traffic)

    def _guest_backup_dimensions(self, uid: str, day: date) -> dict[str, str]:
        """what this guest keeps on the backup server by the end of `day`, if anything"""
        kept = getattr(self, "_kept", None)
        config = self._backup_config()
        if kept is None or config is None:
            return {}
        groups = backups.guest_backups(kept, config.namespaces).get(uid)
        return _backup_dimensions(groups, backups.end_of(day)) if groups else {}

    def _network_records(
        self, pool: Pool, when: Period, shared: dict[str, str], traffic: dict[str, Traffic] | None
    ) -> list[CostRecord]:
        """a guest's traffic that day at the operator's price per GiB, when there is one.
        spend on top of the card, the card pays for the iron and not for transit"""
        prices = getattr(self._provider.site, "network", None)
        if not traffic or prices is None or not prices.priced:
            return []
        labels = pool.labels()
        out: list[CostRecord] = []
        for vm in pool.vms:
            moved = traffic.get(vm.uid)
            if moved is None:
                continue
            amount = moved.in_gib * prices.price_in_gib + moved.out_gib * prices.price_out_gib
            money = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
            if money <= 0:
                continue
            out.append(
                CostRecord(
                    cloud=str(Cloud.ONPREM),
                    service=_NETWORK,
                    period=when,
                    alias=self._provider.alias,
                    cost=Money(amount=money, currency=_USD),
                    resource=CloudResource(
                        cloud=Cloud.ONPREM,
                        service=_NETWORK,
                        resource_id=labels[vm.uid],
                        region=pool.key,
                        alias=self._provider.alias,
                        tags=vm.tags or (),
                        place=vm_place(vm, pool),
                    ),
                    tags=record_tags(vm.tags, self._required),
                    dimensions=shared
                    | {"host": vm.host or "", "moref": vm.uid}
                    | _traffic_dimensions(moved)
                    | {
                        "price_in_gib": _num(prices.price_in_gib),
                        "price_out_gib": _num(prices.price_out_gib),
                    },
                )
            )
        return out

    def _prices(self):
        return getattr(self._provider.site, "subscription", None)

    def _day_cost(self, monthly: float) -> Money:
        # allocate() hands back floats; money is Decimal, and str() keeps the float's
        # binary error out of it. cents, like every other derived figure here — the
        # division has 28 digits and a slack message should not carry them. the pool's
        # own total can land a cent or two off the sum of its lines; an invoice does too
        day = Decimal(str(monthly)) * _DAY_SHARE
        return Money(amount=day.quantize(_CENT, rounding=ROUND_HALF_UP), currency=_USD)

    def _log_cpu_rule(self, site: SiteInventory) -> None:
        """the lxc that hold no cores, and what they are billed on instead"""
        free = [vm for vm in site.vms() if vm.cpu_unbounded and vm.running]
        if not free:
            return
        measured = [vm.name for vm in free if vm.uid in site.usage]
        not_yet = [vm.name for vm in free if vm.uid not in site.usage]
        log.info(
            "%s: %d lxc with no core limit, billed on p95 cores: %s; on ram and disk only "
            "until measured: %s",
            self._provider.alias,
            len(free),
            ", ".join(measured) or "none",
            ", ".join(not_yet) or "none",
        )

    def _log_leftovers(self, site: SiteInventory) -> None:
        """What belongs to no pool. Findings later, a line in the log now."""
        if site.orphan_vms:
            log.info(
                "%s: %d vm(s) on no host: %s",
                self._provider.alias,
                len(site.orphan_vms),
                ", ".join(vm.name for vm in site.orphan_vms),
            )
        if site.unmounted_datastores:
            log.info(
                "%s: %d datastore(s) nothing mounts: %s",
                self._provider.alias,
                len(site.unmounted_datastores),
                ", ".join(ds.name for ds in site.unmounted_datastores),
            )


def _pool_dimensions(pool: Pool, result: dict, measured: dict[str, Usage]) -> dict[str, str]:
    """Everything the report needs to defend a number: the rates, and what produced them.

    The weights are arguable by design, so they travel next to the rates they split rather
    than living only in the operator's yaml.
    """
    rates = result["rates"]
    weights = result["weights"]
    overcommit = result["overcommit"]
    return {
        "pool_monthly": _num(result["pool_monthly"]),
        "rate_vcpu_hour": _num(rates["vcpu_hour"]),
        "rate_ram_gib_hour": _num(rates["ram_gib_hour"]),
        "rate_storage_gib_month": _num(rates["storage_gib_month"]),
        "weights": ",".join(f"{key}={_num(value)}" for key, value in weights.items()),
        "capacity_vcpu": _num(result["capacity"]["vcpu"]),
        "capacity_ram_gib": _num(result["capacity"]["ram_gib"]),
        "capacity_storage_gib": _num(result["capacity"]["storage_gib"]),
        "overcommit_vcpu": _num(overcommit["vcpu"]),
        "overcommit_ram": _num(overcommit["ram"]),
        # occupied vs promised: the first is what the pool bills, the second is what the
        # arrays would owe if every thin disk filled up
        "overcommit_storage": _num(overcommit["storage"]),
        "overcommit_storage_promised": _num(_promised_ratio(pool, result)),
        "allocated_ratio": _num(result["allocated_ratio"]),
        "hosts": str(len(pool.hosts)),
        "hosts_powered_off": ",".join(pool.hosts_powered_off),
        "vms": str(len(pool.vms)),
        "incomplete_vms": ",".join(pool.incomplete_vms),
        "shared_datastores": ",".join(pool.shared_datastores),
        # ceph: capacity is what is left after its copies, the raw disks are this many
        "storage_copies": ",".join(
            f"{ds.name}={ds.copies:g}" for ds in pool.datastores if ds.copies is not None
        ),
        "storage_raw_gib": ",".join(
            f"{ds.name}={_num(ds.raw_gib)}" for ds in pool.datastores if ds.raw_gib is not None
        ),
        # how much of the pool's spend is actually backed by a measurement. a report that
        # says "40% wasted" off three measured vms out of ninety is a lie with a number
        "measured_vms": str(sum(1 for vm in pool.vms if vm.uid in measured)),
        "total_used_monthly": _num(result["total_used"]),
        "total_provisioned_monthly": _num(result["total_provisioned"]),
    } | _node_dimensions(result)


def _node_dimensions(result: dict) -> dict[str, str]:
    """a pool priced per node: what each node costs of its own, and its rates"""
    nodes = result.get("nodes")
    if nodes is None:
        return {}

    def each(pick) -> str:
        return ",".join(f"{name}={_num(pick(node))}" for name, node in sorted(nodes.items()))

    return {
        "shared_monthly": _num(result["shared_monthly"]),
        "node_monthly": each(lambda node: node["monthly"]),
        "node_rate_vcpu_hour": each(lambda node: node["rates"]["vcpu_hour"]),
        "node_rate_ram_gib_hour": each(lambda node: node["rates"]["ram_gib_hour"]),
        "node_overcommit_vcpu": each(lambda node: node["overcommit"]["vcpu"]),
        "node_cards_unplaced": ",".join(result["folded"]),
    }


def _backup_dimensions(groups, until) -> dict[str, str]:
    """a guest's backups by `until`: how many, their logical size, the newest"""
    kept = [snap for group in groups for snap in group.kept(until)]
    if not kept:
        return {}
    return {
        "backup_snapshots": str(len(kept)),
        "backup_logical_gib": _num(sum((g.logical_gib(until) for g in groups), Decimal(0))),
        "backup_newest": max(snap.time for snap in kept).date().isoformat(),
    }


def _traffic_dimensions(moved: Traffic | None) -> dict[str, str]:
    """what the guest's nics moved that day, off its rrd. absent when it wasn't read"""
    if moved is None:
        return {}
    return {"net_in_gib": _num(moved.in_gib), "net_out_gib": _num(moved.out_gib)}


def _node_rate_dimensions(result: dict, host: str | None) -> dict[str, str]:
    """the rates this vm was billed at, when they are its node's and not the pool's"""
    if result.get("nodes") is None:
        return {}
    rates, _ = node_rates(result, host)
    return {
        "rate_vcpu_hour": _num(rates["vcpu_hour"]),
        "rate_ram_gib_hour": _num(rates["ram_gib_hour"]),
    }


def _measured_dimensions(row: Usage | None, priced: dict) -> dict[str, str]:
    """The measured half of one vm's line, or nothing at all.

    No row means no history, not idleness, so the keys are absent rather than zero —
    a `0` here would read as a perfectly idle vm to every detector downstream.
    """
    if row is None:
        return {"measured": "no"}
    return {
        "measured": "yes",
        "used_vcpu": _num(row.vcpu),
        "used_ram_gib": _num(row.ram_gib),
        "cpu_pct": _num(row.cpu_pct),
        "ram_pct": _num(row.ram_pct),
        "samples": str(row.samples),
        # the same monthly figures the cost is derived from, so the split is checkable
        "used_monthly": _num(priced["used"]),
        "waste_monthly": _num(priced["waste"]),
    }


def _cpu_dimensions(vm, row: Usage | None) -> dict[str, str]:
    """an lxc not billed on whole vcpu says how it is: its cpulimit, its p95 cores, or
    ram and disk only while it has no history. nothing for every other vm"""
    rule = vm.cpu_rule(row is not None)
    if rule is None:
        return {}
    return {
        "cpu_rule": rule,
        "billed_vcpu": _num(vm.billed_vcpu(row.vcpu if row is not None else None)),
    }


def _promised_ratio(pool: Pool, result: dict) -> Decimal:
    """What every thin disk in the pool could grow to, over the arrays it sits on."""
    promised = sum((vm.disk_gib for vm in pool.vms), Decimal(0))
    return promised / Decimal(str(result["capacity"]["storage_gib"]))


def _state(vm) -> str:
    if vm.template:
        return "template"
    if vm.node_down:
        return "unknown"
    return "running" if vm.powered_on else "stopped"


def _num(value: float | Decimal) -> str:
    # dimensions are strings; keep them readable, they end up in a slack message
    return f"{float(value):.6g}"


def record_tags(
    tags: tuple[tuple[str, str], ...] | None, required: tuple[str, ...]
) -> dict[str, str] | None:
    """the showback dict for one vm. none when the collector reads no tags, so vsphere
    spend is skipped instead of counted as untagged. hypervisor keys are lowercase and a
    `required_tags` key keeps the operator's spelling, so `Owner` finds `owner`"""
    if tags is None:
        return None
    out = {key: value for key, value in tags if value}
    low = {key.lower(): value for key, value in out.items()}
    for key in required:
        if key not in out and key.lower() in low:
            out[key] = low[key.lower()]
    return out
