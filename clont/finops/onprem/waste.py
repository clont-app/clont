"""What one inventory pass is paying for and not using.

Most of it holds on a single snapshot and needs no metrics at all. Two kinds do —
`idle-vm` and `rightsize-vm` — and they are only emitted for the vms the perf pass could
measure (`providers/onprem/metrics.py`): with no measurement a provisioned-only finding
is a list of every vm, so a vm with too little history is simply not advised about.

What the snapshot alone proves:

* **a powered-off vm** still owns its disk, and nothing else: its ram went back to the
  pool. the saving is the space it *occupies* — deleting a thin disk gives back the blocks
  it wrote, not the size it was promised
* **a template** is a powered-off vm nobody is going to boot, so it is its own line — an
  operator who keeps a golden image on purpose can ignore the kind wholesale. on a
  vcenter the clone events add when it was last cloned, or that it never was over the
  history the server still holds. a template younger than that history, a host agent
  (no history) or a failed read get no verdict at all
* **a zombie host** is powered on, in the cluster, running nothing. its share of the pool
  is what the operator pays for iron that carries no load
* **a powered-off host** is the same bill minus the power, and it is *not* a discount:
  capacity counts installed iron, so the cluster's rates already charge for it
* **storage no vm accounts for** — datastore used space minus what every vm claims. this
  is the read-only twin of aws's unattached volume: clont runs under the vsphere
  Read-Only role, which cannot browse a datastore, so we can prove the *size* of the
  leftovers (isos, orphaned vmdks, dead folders) but never list the files. a kubernetes
  cluster on this iron holds volumes that look exactly like that from the hypervisor, and
  it *can* name them — so whatever the clusters own up to comes off this gap and is
  reported against their claims instead
* **thin overcommit** is a risk, not a saving: it reports $0 and says what the promises
  add up to
* **an old vm snapshot** holds a delta that only grows, and slows every write. priced at
  the pool's storage rate on the size of its deltas, approximate because `layoutEx` sizes
  are what the files hold now. the advice is the snapshot manager, never the delta files:
  removing those by hand breaks the chain. a powered-off vm's or a template's committed
  already holds its deltas, so there the snapshot line is $0 and the disk line has the money.
  on proxmox it is priced on what the storage says a snapshot holds: its ram state's
  volume, and a sparse zfs disk's used minus refer. that space is in no committed, so it
  keeps its price next to a stopped-vm line, and it comes off `unaccounted-storage`.
  lvm-thin, rbd and qcow2 don't say, so the summary names them and prices nothing there
* **consolidation needed** is vcenter saying a delete left deltas behind. a risk, $0
* **an orphaned vmdk / an unregistered vm** is the file list behind the storage gap, when
  the role has `Datastore.Browse` (`gc.py`). priced at the datastore's pool storage rate,
  approximate. whatever gc lists comes off `unaccounted-storage`, so the same GiB is never
  priced twice, and the gap that's left is logs, isos and other files. the summary names
  the files it judged and what gc could not rule out, never a folder to remove
* **a cns leftover** is a vsphere csi volume whose cluster clont reads and whose pv is
  gone (`cns.py`), vcenter only. priced like an orphaned vmdk off its on-disk size, and
  it comes off `unaccounted-storage` the same way: a detached volume no pv claims is in
  that gap and in no cluster's claim, so without it the GiB would be priced twice

And what the measured window adds:

* **an idle vm** is powered on and ran at nothing over the whole window — on cpu *and*
  ram, because a cache does 2% cpu at 90% ram and switching it off is not advice. The
  saving is its cpu and ram share only: its disk survives a shutdown
* **an oversized vm** is busy enough to keep, with more vcpu or ram than its p95 ever
  needed. The saving is what it hands back after `onprem_rightsize_target_pct` of
  headroom is left on top of the peak — so a vm already running near that target yields
  nothing and emits no finding, which is the gate rather than a second threshold

Three rules about the money:

* **per-pool findings are priced on the operator's own card**, so they are exact, not a
  ballpark — `approximate=False`, which is unusual for a clont recommendation and is the
  point of the on-prem model
* **site-wide findings have no pool** (an unmounted array is in no cluster, an orphan vm
  is on no host), so they are priced at the site's mean $/GiB-month — total storage money
  over total capacity — and they say so with `approximate=True`
* **what a vm hands back is divided by the pool's oversubscription.** The rates split the
  pool over *capacity*, so one allocated vcpu is priced as if the cluster were exactly
  full; at 4:1 — an ordinary vmware ratio — switching off a 4-vcpu vm frees one physical
  core, not four. Measured on 1250 real vms (test layer 3), the unscaled sum advised
  $142k/month of savings on a cluster that costs $108k, and a report cannot offer back
  more than the whole bill. A host finding is *not* scaled: a host is the iron
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from clont.core.errors import ConfigError
from clont.core.logging import get_logger
from clont.core.models import Cloud, CloudResource, Money, Period
from clont.core.registry import register
from clont.finops.base import FinOpsTuning
from clont.finops.guests import GuestStorage
from clont.finops.models import CostRecord, Recommendation
from clont.finops.onprem import backups, cns, gc, subscription, volumes
from clont.finops.onprem.rates import allocate, node_rates
from clont.providers.onprem.inventory import (
    CloneHistory,
    Datastore,
    Pool,
    SiteInventory,
    Snapshot,
    Vm,
    storage_capacity,
    vm_place,
)
from clont.providers.onprem.metrics import Usage
from clont.providers.onprem.provider import OnPremProvider

log = get_logger("clont.finops.onprem.waste")

_USD = "USD"
_SERVICE = "waste"
_SITE = "site"  # the "region" of a finding that belongs to no pool
_CENT = Decimal("0.01")
_HUNDRED = Decimal(100)
# a thin volume no guest runs on: lvs prints no data% for it, its size is the whole lv
_NOT_ACTIVE = "it isn't active, so pve prints no fill level for it and it counts $0"
# less event history than this proves nothing about a template, so no "never cloned"
CLONE_MIN_WINDOW_DAYS = 7
# findings priced on a vm's whole committed storage, snapshot deltas included
_WHOLE_DISK = ("stopped-vm", "template-disk", "orphan-vm")
OLD_SNAPSHOT = "old-vm-snapshot"
ORPHAN_BACKUP = "orphan-backup"

# what common backup tools name the snapshot they take, upper-cased. one left behind is a
# job that failed to clean up, and the operator should hear which tool
_BACKUP_SNAPSHOTS = (
    ("VEEAM BACKUP TEMPORARY SNAPSHOT", "veeam"),
    ("_VCB-BACKUP_", "vcb"),
    ("__GX_BACKUP__", "commvault"),
    ("NBU_SNAPSHOT", "netbackup"),
    ("NAKIVO", "nakivo"),
    ("RUBRIK", "rubrik"),
    ("COHESITY", "cohesity"),
    ("AVAMAR", "avamar"),
    ("CONSOLIDATE HELPER", "a failed consolidation"),
)


@dataclass(frozen=True, slots=True)
class Finding:
    """One thing likely unused or oversized, priced per month."""

    kind: str
    resource_id: str
    region: str       # the pool it was found in, or "site"
    summary: str
    monthly: Decimal  # usd, 0 for a risk that has no saving
    approximate: bool = False
    # what makes it the same thing twice — a moref, never the shown name. vcenter happily
    # holds two `web-01` and two `LocalDS_0`, and `_once` would drop one of them
    uid: str = ""
    # the guest it belongs to when `uid` is not one (a volume), for its owner and place
    vm: str = ""
    # its gib are in no vm's committed (a proxmox snapshot), so a whole-disk finding of
    # the same vm doesn't already price them
    uncommitted: bool = False


@register("finops", Cloud.ONPREM, _SERVICE)
class OnPremWasteCollector:
    cloud = Cloud.ONPREM
    service = _SERVICE
    # `collect()` is empty: the spend lines are `finops/onprem/costs.py`'s job, this one
    # only ever advises. nothing it looks at moves by the hour
    collect_every_seconds = 86400
    recommend_every_seconds = 86400

    def __init__(self, provider: OnPremProvider, tuning: FinOpsTuning | None = None) -> None:
        self._provider = provider
        self._tuning = tuning or FinOpsTuning()
        inventory = getattr(getattr(provider, "site", None), "inventory", None)
        self._hypervisor = str(getattr(inventory, "kind", None) or "vsphere")

    def collect(self, period: Period) -> list[CostRecord]:
        return []

    def recommendations(self, period: Period) -> list[Recommendation]:
        site = self._site()
        now = datetime.now(UTC)
        findings: list[Finding] = []
        priced: list[tuple[Pool, dict]] = []
        ds_rates: dict[str, tuple[str, Decimal]] = {}
        peers = self._peers()
        # what the clusters on this iron own up to holding: their disks are no leftovers,
        # and the storage gap is not offered back twice, see `_unaccounted_gib`
        guests = self._guests()
        verdict = volumes.judge(
            site,
            self._tuning,
            now,
            getattr(self._provider, "volume_seen", None),
            peers=peers,
            declared=self._shared_storages(),
            claimed=frozenset().union(*(g.pve_volumes for g in guests)),
            unread=self._unread_clusters(guests),
        )
        prices = self._prices()
        for pool in site.pools:
            if prices is not None:
                findings.extend(_subscription_findings(pool, prices, now.date()))
            try:
                result = allocate(pool.allocation_payload(self._card(pool), site.usage))
            except ConfigError as exc:
                # same rule as the cost pass: one unpriceable cluster is not the floor
                log.warning("%s: pool %s not priced: %s", self._provider.alias, pool.key, exc)
                continue
            priced.append((pool, result))
            for datastore in pool.datastores:
                # a shared array goes to the first pool that prices it, as in `_once`
                ds_rates.setdefault(
                    datastore.uid,
                    (pool.key, _handback_rate(result, "storage_gib_month", "storage")),
                )
            findings.extend(
                pool_findings(
                    pool, result, self._tuning, site.clones, hypervisor=self._hypervisor
                )
            )
            findings.extend(usage_findings(pool, result, site.usage, self._tuning))
            findings.extend(
                snapshot_findings(
                    pool.vms,
                    pool.key,
                    _handback_rate(result, "storage_gib_month", "storage"),
                    self._tuning,
                    now,
                    pool.labels(),
                    hypervisor=self._hypervisor,
                )
            )
            findings.extend(
                unused_findings(
                    verdict,
                    pool,
                    _handback_rate(result, "storage_gib_month", "storage"),
                    self._tuning,
                )
            )

        findings.extend(self._backup_findings(site, peers, now))

        rate = site_storage_rate(priced)
        if rate is None:
            # nothing to price the leftovers with, and a GiB figure with no dollars on it
            # would just read as a bug in the report
            log.warning("%s: no pool priced, site-wide findings skipped", self._provider.alias)
        else:
            findings.extend(
                site_findings(
                    site,
                    rate,
                    self._tuning,
                    guests,
                    now=now,
                    ds_rates=ds_rates,
                    cns_clusters=self._cns_clusters(),
                    peers=peers,
                    leftovers=verdict,
                    hypervisor=self._hypervisor,
                )
            )
        places = _places(site)
        tags = {vm.uid: vm.tags for vm in site.vms() if vm.tags}
        return [
            self._rec(
                finding,
                places.get(finding.vm or finding.uid) or places.get(finding.region, ()),
                tags.get(finding.vm or finding.uid, ()),
            )
            for finding in _count_once(_once(findings))
        ]

    def _backup_findings(
        self, site: SiteInventory, peers: list[gc.Peer], now: datetime
    ) -> list[Finding]:
        """backup groups on the site's pbs that no guest here or at a peer is"""
        ask = getattr(self._provider, "backups", None)
        config = getattr(self._provider.site, "backup", None)
        kept = ask() if callable(ask) else None
        if kept is None or config is None:
            return []
        vms = {vm.uid: vm for vm in site.vms()}
        peer_uids = {vm.uid for peer in peers if peer.site is not None for vm in peer.site.vms()}
        unread = sorted(peer.alias for peer in peers if peer.site is None)
        found = backups.gone(
            kept, vms, peer_uids, config.namespaces, now, int(self._tuning.onprem_backup_orphan_days)
        )
        found = self._seen_gone(found)
        monthly = config.monthly()
        shares = (
            {k: v for part in backups.split(kept, monthly) for k, v in part.groups.items()}
            if monthly is not None
            else {}
        )
        return [
            orphan_backup_finding(
                g, shares.get(g.group.key), self._provider.alias, bool(peers), unread
            )
            for g in found
        ]

    def _seen_gone(self, found: list[backups.Gone]) -> list[backups.Gone]:
        """drop the groups whose vmid this token couldn't see a guest of: a guest hidden
        from it would read as gone"""
        lost = {_vmid(g) for g in found if g.reused_by is None}
        ask = getattr(self._provider, "hidden_guests", None)
        if not lost or not callable(ask):
            return found
        hidden = ask(lost)
        if hidden is None:
            hidden = lost
        kept = [g for g in found if g.reused_by is not None or _vmid(g) not in hidden]
        if len(kept) < len(found):
            log.warning(
                "%s: %d backup group(s) not called orphans, the token may not see their guests",
                self._provider.alias,
                len(found) - len(kept),
            )
        return kept

    def _site(self) -> SiteInventory:
        # the browsed pass when the provider has one, gc needs the file list
        ask = getattr(self._provider, "browsed_inventory", None)
        if not callable(ask):
            return self._provider.inventory()
        return ask(layout_lag_minutes=self._tuning.onprem_layout_max_lag_minutes)

    def _guests(self) -> list[GuestStorage]:
        """What the clusters on this site hold, or nothing when none is attached.

        Duck-typed: the collector is handed a provider and a backend with no guests to ask
        simply has none, which is the state every site was in before kubernetes was read.
        """
        ask = getattr(self._provider, "guest_storage", None)
        return list(ask()) if callable(ask) else []

    def _unread_clusters(self, guests: list[GuestStorage]) -> set[str]:
        """the clusters on this iron whose pv list didn't come back"""
        failed = set(getattr(self._provider, "guests_unread", ()))
        return failed | {g.source for g in guests if g.handles is None}

    def _peers(self) -> list[gc.Peer]:
        ask = getattr(self._provider, "peer_sites", None)
        return [gc.Peer(alias, inv) for alias, inv in ask()] if callable(ask) else []

    def _shared_storages(self) -> list[str]:
        inventory = getattr(self._provider.site, "inventory", None)
        return list(getattr(inventory, "shared_storages", None) or [])

    def _cns_clusters(self) -> dict[str, str]:
        inventory = getattr(self._provider.site, "inventory", None)
        return dict(getattr(inventory, "cns_clusters", None) or {})

    def _card(self, pool: Pool) -> dict:
        own = self._provider.site.card_for(pool.key, pool.name)
        return subscription.card(own, pool, self._prices())

    def _prices(self):
        return getattr(self._provider.site, "subscription", None)

    def _rec(
        self,
        finding: Finding,
        place: tuple[str, ...] = (),
        tags: tuple[tuple[str, str], ...] = (),
    ) -> Recommendation:
        return Recommendation(
            cloud=str(Cloud.ONPREM),
            service=_SERVICE,
            kind=finding.kind,
            resource=CloudResource(
                cloud=Cloud.ONPREM,
                service=_SERVICE,
                resource_id=finding.resource_id,
                region=finding.region,
                alias=self._provider.alias,
                tags=tags,
                place=place,
            ),
            summary=finding.summary,
            estimated_savings=Money(
                amount=finding.monthly.quantize(_CENT, rounding=ROUND_HALF_UP), currency=_USD
            ),
            priced_region=finding.region,
            approximate=finding.approximate,
        )


def _places(site: SiteInventory) -> dict[str, tuple[str, ...]]:
    """finding uid (a vm moref) or region (a pool key) -> its place"""
    out: dict[str, tuple[str, ...]] = {}
    for pool in site.pools:
        if pool.kind == "cluster":
            out[pool.key] = (pool.name,)
        for vm in pool.vms:
            out[vm.uid] = vm_place(vm, pool)
    for vm in site.orphan_vms:
        out[vm.uid] = vm_place(vm, None)
    return out


def _once(findings: Iterable[Finding]) -> list[Finding]:
    """One finding per thing. A shared san is in every pool that mounts it, and a cluster
    cannot fix it twice — the first pool keeps it, so the report says the array, not the
    mount count.

    Keyed on the moref and not on the shown name: two datacenters each hold a `LocalDS_0`
    and a `web-01`, and a name key called them one thing and silently dropped a real
    finding — the second cluster's stopped vm, its dead array, its thin risk.
    """
    seen: set[tuple[str, str]] = set()
    out: list[Finding] = []
    for finding in findings:
        key = (finding.kind, finding.uid or finding.resource_id)
        if key in seen:
            continue
        seen.add(key)
        out.append(finding)
    return out


def _count_once(findings: list[Finding]) -> list[Finding]:
    """each byte priced once. a stopped vm, a template or an orphan vm is priced on its
    whole committed, its snapshot deltas included, so an old snapshot of the same vm keeps
    its line as a risk at $0"""
    whole = {f.uid: f.kind for f in findings if f.kind in _WHOLE_DISK and f.uid}
    out: list[Finding] = []
    for f in findings:
        # an unused disk is in its guest's committed too, so the same rule holds
        owner = f.vm if f.kind == volumes.UNUSED_DISK else f.uid
        held = f.kind in (OLD_SNAPSHOT, volumes.UNUSED_DISK) and not f.uncommitted
        if held and owner in whole and f.monthly > 0:
            f = replace(
                f,
                monthly=Decimal(0),
                summary=f"{f.summary}. its space is already priced in the {whole[owner]} "
                "finding, so this one counts $0",
            )
        out.append(f)
    return out


def pool_findings(
    pool: Pool,
    priced: dict,
    tuning: FinOpsTuning,
    clones: CloneHistory | None = None,
    *,
    hypervisor: str = "vsphere",
) -> list[Finding]:
    """What one priced pool is paying for and not using. `priced` is `allocate()`'s answer."""
    storage_rate = _handback_rate(priced, "storage_gib_month", "storage")
    floor = Decimal(str(tuning.onprem_min_savings_usd))
    out: list[Finding] = []

    labels = pool.labels()
    for vm in pool.vms:
        if vm.powered_on or vm.node_down or vm.committed_gib <= 0 or vm.volume_owner:
            continue
        if vm.linked_clones:
            # its disk is under every clone's, pve won't remove it
            continue
        # deleting it gives back the blocks it wrote, never the thin promise
        monthly = vm.committed_gib * storage_rate
        if monthly < floor:
            continue
        out.append(
            Finding(
                kind="template-disk" if vm.template else "stopped-vm",
                resource_id=labels[vm.uid],
                region=pool.key,
                summary=_disk_summary(vm, clones),
                monthly=monthly,
                approximate=vm.guessed_gib > 0,
                uid=vm.uid,
            )
        )

    out.extend(_host_findings(pool, priced, floor, hypervisor))
    out.extend(_thin_findings(pool, tuning))
    return out


def usage_findings(
    pool: Pool, priced: dict, usage: dict[str, Usage], tuning: FinOpsTuning
) -> list[Finding]:
    """Idle and oversized vms, for the vms the perf pass measured and nobody else.

    One vm produces at most one of the two: an idle vm is advised to be switched off, and
    telling an operator to shrink a machine they are about to delete is noise.
    """
    hours = Decimal(str(priced["hours_per_month"]))
    floor = Decimal(str(tuning.onprem_min_savings_usd))
    idle_cpu = Decimal(str(tuning.idle_cpu_pct))
    idle_ram = Decimal(str(tuning.onprem_idle_ram_pct))
    target = Decimal(str(tuning.onprem_rightsize_target_pct)) / _HUNDRED

    labels = pool.labels()
    out: list[Finding] = []
    for vm in pool.vms:
        row = usage.get(vm.uid)
        if row is None or not vm.running:
            continue
        # a pool priced per node gives back what the vm's own node charges
        cpu_rate = _handback_rate(priced, "vcpu_hour", "vcpu", vm.host) * hours
        ram_rate = _handback_rate(priced, "ram_gib_hour", "ram", vm.host) * hours
        billed = vm.billed_vcpu(row.vcpu)
        monthly = billed * cpu_rate + vm.ram_gib * ram_rate
        if _cpu_pct(vm, row) <= idle_cpu and row.ram_pct <= idle_ram:
            if monthly < floor:
                continue
            out.append(
                Finding(
                    kind="idle-vm",
                    resource_id=labels[vm.uid],
                    region=pool.key,
                    summary=(
                        f"{vm.name} ran at {_cpu_seen(vm, row)} and {row.ram_pct:.1f}% ram "
                        f"(p95 over {row.samples} samples) — switching it off returns "
                        f"{_vcpu(vm, billed)} and {_gib(vm.ram_gib)} GiB to the pool. its "
                        f"{_gib(vm.committed_gib)} GiB of disk stays, so that part is not in "
                        "the saving"
                    ),
                    monthly=monthly,
                    uid=vm.uid,
                )
            )
            continue
        fit = _rightsize(vm, row, target)
        if fit is None:
            continue
        vcpu, ram_gib = fit
        saving = (billed - vcpu) * cpu_rate + (vm.ram_gib - ram_gib) * ram_rate
        # a zero floor must not let a $0 shrink through
        if saving <= 0 or saving < floor:
            continue
        out.append(
            Finding(
                kind="rightsize-vm",
                resource_id=labels[vm.uid],
                region=pool.key,
                summary=(
                    f"{vm.name} peaked at {_gib(row.vcpu)} vcpu and {_gib(row.ram_gib)} GiB "
                    f"(p95 over {row.samples} samples) on {_size(vm, billed, vm.ram_gib)} — "
                    f"{_size(vm, vcpu, ram_gib)} leaves the peak at "
                    f"{tuning.onprem_rightsize_target_pct:.0f}% of the new size"
                ),
                monthly=saving,
                uid=vm.uid,
            )
        )
    return out


def _rightsize(vm: Vm, row: Usage, target: Decimal) -> tuple[Decimal, Decimal] | None:
    """The smallest whole vcpu / whole GiB that leaves the p95 at `target` of it.

    Rounded up, and never below one vcpu or one GiB: a vm that fits in nothing is still a
    vm. None when neither number moves — then there is nothing to advise. an lxc with no
    core limit is billed on its p95 already, so only its ram can move
    """
    billed = vm.billed_vcpu(row.vcpu)
    vcpu = max(Decimal(1), _ceil_decimal(row.vcpu / target))
    ram_gib = max(Decimal(1), _ceil_decimal(row.ram_gib / target))
    vcpu = billed if vm.cpu_unbounded else min(vcpu, billed)
    ram_gib = min(ram_gib, vm.ram_gib)
    if vcpu == billed and ram_gib == vm.ram_gib:
        return None
    return vcpu, ram_gib


def _cpu_pct(vm: Vm, row: Usage) -> Decimal:
    """the cpu % idle is judged on. an lxc with no core limit is measured against its
    whole node, so 0.5 cores of 64 would read as idle: there it is the % of one core"""
    if vm.cpu_unbounded:
        return min(row.vcpu * _HUNDRED, _HUNDRED)
    return row.cpu_pct


def _cpu_seen(vm: Vm, row: Usage) -> str:
    if vm.cpu_unbounded:
        return f"{_cores(row.vcpu)} cores (no core limit)"
    return f"{row.cpu_pct:.1f}% cpu"


def _vcpu(vm: Vm, billed: Decimal) -> str:
    if vm.cpu_unbounded:
        return f"the {_cores(billed)} cores it is billed for (its p95, no core limit)"
    return f"{_cores(billed)} vcpu" if vm.cpu_limit is not None else f"{vm.vcpu} vcpu"


def _size(vm: Vm, vcpu: Decimal, ram_gib: Decimal) -> str:
    if vm.cpu_unbounded:
        return f"{_gib(ram_gib)} GiB (no core limit)"
    cores = _cores(vcpu) if vm.cpu_limit is not None else f"{vcpu:f}"
    return f"{cores} vcpu / {_gib(ram_gib)} GiB"


def _cores(value: Decimal) -> str:
    # a container's p95 is often a fraction of a core
    return f"{float(value):.2f}".rstrip("0").rstrip(".") or "0"


def _ceil_decimal(value: Decimal) -> Decimal:
    return value.to_integral_value(rounding=ROUND_CEILING)


def _handback_rate(priced: dict, rate: str, dimension: str, node: str | None = None) -> Decimal:
    """What one unit a *vm* gives back is worth, on a pool that may be oversubscribed.

    `allocate()` divides the pool over capacity, so the rate assumes the cluster is
    exactly full. Dividing by the oversubscription turns an allocated unit back into the
    iron it really occupies; a pool with slack has a ratio under 1 and is left alone,
    because the empty half is headroom and not a discount. a pool priced per node uses
    the node's rate and the node's oversubscription. storage is pool-wide either way
    """
    rates, overcommit = node_rates(priced, node)
    oversubscribed = max(Decimal(str(overcommit[dimension])), Decimal(1))
    return Decimal(str(rates[rate])) / oversubscribed


def site_findings(
    site: SiteInventory,
    storage_rate: Decimal,
    tuning: FinOpsTuning,
    guests: Iterable[GuestStorage] = (),
    *,
    now: datetime | None = None,
    ds_rates: dict[str, tuple[str, Decimal]] | None = None,
    cns_clusters: dict[str, str] | None = None,
    peers: Iterable[gc.Peer] = (),
    leftovers: volumes.Verdict | None = None,
    hypervisor: str = "vsphere",
) -> list[Finding]:
    """The leftovers that belong to no pool, priced at the site's mean storage rate.

    `ds_rates` is datastore moref -> (pool key, $/GiB-month) for the gc, cns and
    proxmox volume rows; a datastore no priced pool mounts falls back to the site rate.
    `cns_clusters` is `inventory.cns_clusters`, `peers` the other sites clont reads,
    `leftovers` proxmox's leftover volumes (`volumes.judge`).
    """
    floor = Decimal(str(tuning.onprem_min_savings_usd))
    now = now or datetime.now(UTC)
    guests = list(guests)
    out: list[Finding] = snapshot_findings(
        site.orphan_vms, _SITE, storage_rate, tuning, now, hypervisor=hypervisor
    )

    # a proxmox guest is always on a node. one here is on a node nobody could size
    for vm in site.orphan_vms if hypervisor == "vsphere" else ():
        monthly = vm.committed_gib * storage_rate
        if monthly < floor:
            continue
        out.append(
            Finding(
                kind="orphan-vm",
                resource_id=vm.name,
                region=_SITE,
                summary=(
                    f"vcenter lists {vm.name} on no host, holding "
                    f"{_gib(vm.committed_gib)} GiB — check it is not a leftover of a "
                    "failed migration"
                ),
                monthly=monthly,
                approximate=True,
                uid=vm.uid,
            )
        )

    for datastore in site.unmounted_datastores:
        monthly = datastore.capacity_gib * storage_rate
        if monthly < floor:
            continue
        out.append(
            Finding(
                kind="unmounted-datastore",
                resource_id=datastore.name,
                region=_SITE,
                summary=(
                    f"{datastore.name} is likely unused: no host in this vcenter mounts it, "
                    f"so none of its {_gib(datastore.capacity_gib)} GiB can be used here. "
                    "check that no host outside this vcenter mounts it before unmounting "
                    "it or giving it to a cluster"
                ),
                monthly=monthly,
                approximate=True,
                uid=datastore.uid,
            )
        )

    swept = gc.sweep(site, tuning, now, keep=[p for g in guests for p in g.paths], peers=peers)
    if swept is not None:
        out.extend(gc_findings(swept, ds_rates or {}, storage_rate, now, floor=floor))

    verdict = cns.judge(site, guests, tuning, now, mapping=cns_clusters, swept=swept)
    if verdict is not None:
        _cns_log(verdict)
        out.extend(cns_findings(verdict, ds_rates or {}, storage_rate, now))

    if leftovers is not None:
        out.extend(volume_findings(leftovers, ds_rates or {}, storage_rate, now, floor=floor))

    gap = _unaccounted_gib(
        site, tuning, guests, swept, verdict, leftovers, hypervisor=hypervisor
    )
    if gap is not None and gap.unexplained * storage_rate >= floor:
        if site.volumes is not None:
            what = (
                "and no listed volume explains — isos, backups, templates, and whatever "
                "sits on storages whose volume list clont could not judge"
            )
        elif hypervisor == "proxmox":
            what = (
                "— isos, backups, templates or leftover volumes. inventory.browse is off, so "
                "this is the size, not the list"
            )
        elif swept is None:
            what = (
                "— isos, orphaned vmdks or dead vm folders. clont reads vcenter under the "
                "Read-Only role and cannot browse a datastore, so this is the size, "
                "not the file list"
            )
        else:
            what = (
                "and no listed vmdk or vm folder explains — logs, isos, other files, and "
                "whatever sits on datastores gc could not judge"
            )
        out.append(
            Finding(
                kind="unaccounted-storage",
                resource_id="datastore-leftovers",
                region=_SITE,
                summary=(
                    f"{_gib(gap.unexplained)} GiB of datastore space no vm accounts for "
                    f"{what}{gap.credit}{gap.kept_credit}{gap.listed_credit}"
                    f"{gap.unsized_note}{gap.skipped_note}"
                ),
                monthly=gap.unexplained * storage_rate,
                approximate=True,
            )
        )
    return out


def gc_findings(
    swept: gc.Sweep,
    ds_rates: dict[str, tuple[str, Decimal]],
    storage_rate: Decimal,
    now: datetime,
    floor: Decimal = Decimal(0),
) -> list[Finding]:
    """One finding per unowned disk or unregistered folder, the path in the summary.

    Nothing is dropped under the savings floor, the gap they come off is priced in full
    either way. two or more orphaned disks under it on one datastore fold into one
    `small-orphans` row instead, so a pile of tiny leftovers is one line, not fifty.
    """
    out: list[Finding] = []
    small: dict[str, list[gc.Garbage]] = {}
    rows: list[gc.Garbage] = []
    for row in swept.garbage:
        rate = ds_rates.get(row.datastore.uid, (_SITE, storage_rate))[1]
        if row.kind == gc.ORPHANED_VMDK and row.size_gib * rate < floor:
            small.setdefault(row.datastore.uid, []).append(row)
        else:
            rows.append(row)
    for group in small.values():
        if len(group) == 1:
            rows.extend(group)
            continue
        ds = group[0].datastore
        region, rate = ds_rates.get(ds.uid, (_SITE, storage_rate))
        size = sum((g.size_gib for g in group), Decimal(0))
        shown = ", ".join(g.path for g in group[:5])
        more = f" and {len(group) - 5} more" if len(group) > 5 else ""
        doubts = tuple(dict.fromkeys(d for g in group for d in g.doubts))
        out.append(
            Finding(
                kind=gc.ORPHANED_VMDK,
                resource_id=f"[{ds.name}] small-orphans",
                region=region,
                summary=(
                    f"{len(group)} small disks on {ds.name} are likely unused: no vm clont "
                    f"can see lists them in its layout or devices, ~{_gib_fine(size)} GiB "
                    f"together: {shown}{more}. {_doubt(doubts)}before removing them, "
                    "check that no vm in another vcenter or outside clont's view uses them"
                ),
                monthly=size * rate,
                approximate=True,
                uid=f"{ds.uid}:small-orphans",
            )
        )
    for row in rows:
        region, rate = ds_rates.get(row.datastore.uid, (_SITE, storage_rate))
        size = row.size_gib
        age = _age(now - row.modified)
        names = ", ".join(f.path.rsplit("/", 1)[-1] for f in row.files)
        if row.kind == gc.UNREGISTERED_VM:
            vmx = next(f.path for f in row.files if f.path.lower().endswith(".vmx"))
            summary = (
                f"{vmx} is likely an unregistered vm: no vm clont can see points at it. "
                f"checked {len(row.files)} file(s) in {row.path}/, ~{_gib_fine(size)} GiB, "
                f"last written {age} ago: {names}. {_doubt(row.doubts)}before removing "
                f"them, check it isn't registered in another vcenter that shares "
                f"{row.datastore.name}, or re-register it if it's needed. only these "
                ".vmx / .vmdk files were checked, the folder's other files (isos, logs, "
                "nvram) were not, so leave the folder itself alone"
            )
        else:
            summary = (
                f"{row.path} is likely unused: no vm clont can see lists it in its layout "
                f"or devices ({names}), ~{_gib_fine(size)} GiB, last written {age} ago. "
                f"{_doubt(row.doubts)}before removing it, check that no vm in another "
                "vcenter or outside clont's view uses it"
            )
        out.append(
            Finding(
                kind=row.kind,
                resource_id=row.path,
                region=region,
                summary=summary,
                monthly=size * rate,
                approximate=True,
                uid=f"{row.datastore.uid}:{row.path}",
            )
        )
    return out


def unused_findings(
    verdict: volumes.Verdict | None, pool: Pool, storage_rate: Decimal, tuning: FinOpsTuning
) -> list[Finding]:
    """one finding per `unusedN` of a guest in this pool, priced at the pool's storage
    rate. one the volume list hid is still a finding: detached is a fact, the size isn't"""
    if verdict is None:
        return []
    floor = Decimal(str(tuning.onprem_min_savings_usd))
    labels = pool.labels()
    mine = {vm.uid for vm in pool.vms}
    out = []
    for row in verdict.unused:
        if row.vm is None or row.vm.uid not in mine:
            continue
        where = f" on {row.datastore.name}" if row.datastore else ""
        if row.size_gib is None:
            monthly = Decimal(0)
            held = (
                "its size isn't readable with a read-only token on that storage, so it "
                "counts $0"
            )
        elif not row.exact:
            monthly = Decimal(0)
            held = f"up to ~{_gib_fine(row.size_gib)} GiB{where}, {_NOT_ACTIVE}"
        else:
            monthly = row.size_gib * storage_rate
            if monthly < floor:
                continue
            held = f"~{_gib_fine(row.size_gib)} GiB still held{where}"
        if row.snapshots:
            # pve refuses the removal: "volume is still in use (snapshot?)"
            names = ", ".join(row.snapshots)
            how = (
                f"snapshot {names} still holds it, so pve frees it only once "
                f"{'that snapshot is' if len(row.snapshots) == 1 else 'those are'} removed"
            )
        else:
            how = "if its data isn't needed, it is reclaimed from the guest's hardware tab"
        out.append(
            Finding(
                kind=volumes.UNUSED_DISK,
                resource_id=f"{labels.get(row.vm.uid, row.vm.name)}:{row.slot}",
                region=pool.key,
                summary=(
                    f"{row.vm.name} keeps {row.volid} as {row.slot}: detached from the guest "
                    f"and likely unused, {held}. check nobody means to reattach it; {how}"
                ),
                monthly=monthly,
                approximate=True,
                uid=f"{row.vm.uid}:{row.slot}",
                vm=row.vm.uid,
            )
        )
    return out


def volume_findings(
    verdict: volumes.Verdict,
    ds_rates: dict[str, tuple[str, Decimal]],
    storage_rate: Decimal,
    now: datetime,
    floor: Decimal = Decimal(0),
) -> list[Finding]:
    """one finding per orphan or stray volume, the volid in the summary. like gc, nothing
    is dropped under the floor: two or more small orphans on one storage fold into one row.
    a stray keeps its own, it has a guest to go to"""
    out: list[Finding] = []
    small: dict[str, list[volumes.Leftover]] = {}
    rows: list[volumes.Leftover] = []
    for row in verdict.leftovers:
        if row.datastore is None or row.size_gib is None:
            continue
        rate = ds_rates.get(row.datastore.uid, (_SITE, storage_rate))[1]
        if row.kind == volumes.ORPHAN_VOLUME and row.size_gib * rate < floor:
            small.setdefault(row.datastore.uid, []).append(row)
        else:
            rows.append(row)
    for group in small.values():
        if len(group) == 1:
            rows.extend(group)
            continue
        ds = group[0].datastore
        region, rate = ds_rates.get(ds.uid, (_SITE, storage_rate))
        size = sum((g.size_gib for g in group), Decimal(0))
        held = sum((g.size_gib for g in group if g.exact), Decimal(0))
        together = (
            f"~{_gib_fine(size)} GiB together"
            if held == size
            else f"up to ~{_gib_fine(size)} GiB together (some aren't active, so pve prints "
            "no fill level for them and they count $0)"
        )
        shown = ", ".join(g.volid for g in group[:5])
        more = f" and {len(group) - 5} more" if len(group) > 5 else ""
        doubts = tuple(dict.fromkeys(d for g in group for d in g.doubts))
        out.append(
            Finding(
                kind=volumes.ORPHAN_VOLUME,
                resource_id=f"{ds.name}:small-leftovers",
                region=region,
                summary=(
                    f"{len(group)} small volumes on {ds.name} are likely leftovers: no guest "
                    f"points at them, {together}: {shown}{more}. "
                    f"{_doubt(doubts)}before reclaiming them, check no guest outside this "
                    "cluster uses them"
                ),
                monthly=held * rate,
                approximate=True,
                uid=f"{ds.uid}:small-leftovers",
            )
        )
    for row in rows:
        ds = row.datastore
        region, rate = ds_rates.get(ds.uid, (_SITE, storage_rate))
        age = _age(now - row.created) if row.created else "an unknown time"
        size = (
            f"~{_gib_fine(row.size_gib)} GiB"
            if row.exact
            else f"up to ~{_gib_fine(row.size_gib)} GiB ({_NOT_ACTIVE})"
        )
        if row.seen:
            held = (
                f"{size}, unreferenced since clont first saw it "
                f"{age} ago (no create time is readable on {ds.name})"
            )
        else:
            held = f"{size}, created {age} ago"
        if row.vm is None:
            summary = (
                f"{row.volid} on {ds.name} is likely a leftover: it is named for guest "
                f"{row.vmid}, and no guest {row.vmid} exists in this cluster. {held}. "
                f"{_doubt(row.doubts)}before reclaiming it, check no guest outside this "
                f"cluster uses {ds.name}"
            )
        else:
            vm = row.vm
            summary = (
                f"{row.volid} on {ds.name} is likely a leftover of {vm.name} "
                f"({row.vmid}, on {vm.host}): no disk, unused entry, "
                f"snapshot or pending change of it points at it — a failed disk move, "
                f"migration or import leaves these. {held}. {_doubt(row.doubts)}check it "
                "isn't a disk someone meant to attach before reclaiming it"
            )
        out.append(
            Finding(
                kind=row.kind,
                resource_id=f"{ds.name}:{row.volid.split(':', 1)[-1]}",
                region=region,
                summary=summary,
                monthly=row.size_gib * rate if row.exact else Decimal(0),
                approximate=True,
                uid=row.key,
                vm=row.vm.uid if row.vm else "",
            )
        )
    return out


def _doubt(doubts: Iterable[str]) -> str:
    doubts = list(doubts)
    return f"low confidence: {'; '.join(doubts)}. " if doubts else ""


def cns_findings(
    verdict: cns.Verdict,
    ds_rates: dict[str, tuple[str, Decimal]],
    storage_rate: Decimal,
    now: datetime,
) -> list[Finding]:
    """One finding per cns volume a known cluster dropped. no savings floor: the gap
    they come off is priced in full either way, and each one is someone's data."""
    out: list[Finding] = []
    for row in verdict.leftovers:
        volume = row.volume
        region, rate = ds_rates.get(row.datastore.uid, (_SITE, storage_rate))
        how = "mapped in inventory.cns_clusters" + (
            ", and its pvs hold most of the id's volumes" if row.learned else ""
        )
        recorded = [
            f"pv {', '.join(volume.named(cns.PV))}" if volume.named(cns.PV) else "",
            f"pvc {', '.join(volume.named(cns.PVC))}" if volume.named(cns.PVC) else "",
        ]
        said = " and ".join(part for part in recorded if part) or "no pv or pvc"
        name = f" ({volume.name})" if volume.name and volume.name != volume.id else ""
        out.append(
            Finding(
                kind=cns.CNS_LEFTOVER,
                resource_id=volume.id,
                region=region,
                summary=(
                    f"cns volume {volume.id}{name} on {row.datastore.name} is likely "
                    f"unused: ~{_gib_fine(row.size_gib)} GiB on disk of "
                    f"{_gib_fine(volume.capacity_gib)} GiB, container cluster "
                    f"{row.cluster} ({', '.join(row.owners)}, {how}) and no pv there "
                    f"points at it any more. cns still records {said}, last written "
                    f"{_age(now - row.modified)} ago. before removing it, check no other "
                    "cluster runs with the same csi cluster-id and nothing else mounts it, "
                    "then remove it through the cluster or in the vsphere client (cloud "
                    "native storage > container volumes). never remove the vmdk by hand, "
                    "cns keeps its own record of it"
                ),
                monthly=row.size_gib * rate,
                approximate=True,
                uid=f"cns:{volume.id}",
            )
        )
    return out


def _cns_log(verdict: cns.Verdict) -> None:
    """At most two lines: the cluster ids nobody owns, and why the rest got no verdict."""
    if verdict.unmapped:
        ids = sorted(verdict.unmapped)
        count = sum(n for n, _ in verdict.unmapped.values())
        gib = sum((g for _, g in verdict.unmapped.values()), Decimal(0))
        hint = "".join(
            f". {cid} looks like {', '.join(names)}'s, its pvs hold most of it"
            for cid, names in sorted(verdict.learned.items())
        )
        log.warning(
            "cns: %d volume(s), %s GiB, of container cluster id(s) %s not mapped in "
            "inventory.cns_clusters — not judged. map them if they are yours and no "
            "other cluster runs with the same csi cluster-id%s",
            count,
            _gib(gib),
            _names(tuple(ids)),
            hint,
        )
    if verdict.skipped:
        log.info(
            "cns: no verdict for %s",
            ", ".join(f"{n} ({why})" for why, n in sorted(verdict.skipped.items())),
        )


def snapshot_findings(
    vms: Iterable[Vm],
    region: str,
    storage_rate: Decimal,
    tuning: FinOpsTuning,
    now: datetime,
    labels: dict[str, str] | None = None,
    *,
    hypervisor: str = "vsphere",
) -> list[Finding]:
    """Old snapshots and pending consolidations, one finding of each kind per vm at most.

    Both are risks before they are savings, so neither is held to the savings floor: a
    two-week-old snapshot of a quiet vm is small and still the thing that breaks a restore.
    A snapshot with no create time is never called old.
    """
    if hypervisor == "proxmox":
        return _pve_snapshot_findings(vms, region, storage_rate, tuning, now, labels)
    limit = timedelta(days=float(tuning.onprem_snapshot_max_days))
    out: list[Finding] = []
    for vm in vms:
        label = (labels or {}).get(vm.uid, vm.name)
        old = [
            snap
            for snap in vm.snapshots
            if snap.created is not None and now - snap.created > limit
        ]
        if old:
            size = sum((snap.size_gib for snap in old), Decimal(0))
            out.append(
                Finding(
                    kind="old-vm-snapshot",
                    resource_id=label,
                    region=region,
                    summary=_snapshot_summary(vm, old, size, now, tuning),
                    monthly=size * storage_rate,
                    approximate=True,
                    uid=vm.uid,
                )
            )
        if vm.consolidation_needed:
            out.append(
                Finding(
                    kind="consolidation-needed",
                    resource_id=label,
                    region=region,
                    summary=(
                        f"{vm.name} needs its disks consolidated — a snapshot delete left "
                        "delta files in the chain, they keep growing and every write is "
                        "slower for it. run snapshots > consolidate on the vm"
                    ),
                    monthly=Decimal(0),
                    uid=vm.uid,
                )
            )
    return out


def _snapshot_summary(
    vm: Vm, old: list[Snapshot], size: Decimal, now: datetime, tuning: FinOpsTuning
) -> str:
    parts = []
    for snap in old:
        part = f"'{snap.path}' {_age(now - snap.created)}"
        tool = _backup_tool(snap.name)
        if tool:
            part += f" (left behind by {tool}, the backup job did not clean up)"
        parts.append(part)
    held = f"~{_gib_fine(size)} GiB of delta" if size > 0 else "deltas of unknown size"
    return (
        f"{vm.name} has {len(old)} snapshot(s) older than "
        f"{tuning.onprem_snapshot_max_days:g} days: {', '.join(parts)}, holding {held} — "
        "they are likely no longer needed. check no backup or change still relies on them, "
        "then remove them in the snapshot manager so vsphere consolidates the chain. never "
        "remove the delta files by hand, that breaks the disk"
    )


def _pve_snapshot_findings(
    vms: Iterable[Vm],
    region: str,
    storage_rate: Decimal,
    tuning: FinOpsTuning,
    now: datetime,
    labels: dict[str, str] | None,
) -> list[Finding]:
    """old proxmox snapshots, priced only on what the storage says they hold: the ram
    states and lvm chain volumes of the old ones, and the zfs space of the disks'
    snapshots once every snapshot is old. with a newer one left the zfs blocks are shared
    with it, so they aren't offered back"""
    limit = timedelta(days=float(tuning.onprem_snapshot_max_days))
    out: list[Finding] = []
    for vm in vms:
        old = [s for s in vm.snapshots if s.created is not None and now - s.created > limit]
        if not old:
            continue
        own = sum((s.own_gib for s in old), Decimal(0))
        disk = vm.snapshot_disk_gib if len(old) == len(vm.snapshots) else None
        size = own + (disk or Decimal(0))
        out.append(
            Finding(
                kind=OLD_SNAPSHOT,
                resource_id=(labels or {}).get(vm.uid, vm.name),
                region=region,
                summary=_pve_snapshot_summary(vm, old, size, disk, now, tuning),
                monthly=size * storage_rate,
                approximate=True,
                uid=vm.uid,
                uncommitted=True,
            )
        )
    return out


def _pve_snapshot_summary(
    vm: Vm,
    old: list[Snapshot],
    size: Decimal,
    disk: Decimal | None,
    now: datetime,
    tuning: FinOpsTuning,
) -> str:
    parts = []
    for snap in old:
        part = f"'{snap.path}' {_age(now - snap.created)}"
        if snap.ram_state:
            where = f" on {snap.state_storage}" if snap.state_storage else ""
            part += (
                f" (ram state ~{_fine_size(snap.state_gib)})"
                if snap.state_gib is not None
                else f" (ram state{where}, size not reported)"
            )
        tool = _backup_tool(snap.name)
        if tool:
            part += f" (left behind by {tool}, the backup job did not clean up)"
        parts.append(part)
    held = f"holding ~{_fine_size(size)}" if size > 0 else "of unknown size"
    notes = []
    if disk is None and vm.snapshot_disk_gib is not None and vm.snapshot_disk_gib > 0:
        newer = len(vm.snapshots) - len(old)
        notes.append(
            f"their disk blocks, ~{_fine_size(vm.snapshot_disk_gib)} on zfs, are shared "
            f"with {newer} newer snapshot(s), so they aren't counted"
        )
    if vm.snapshot_unsized:
        notes.append(
            f"what they hold on {', '.join(vm.snapshot_unsized)} isn't priced, pve doesn't "
            "report a snapshot's size there"
        )
    return (
        f"{vm.name} has {len(old)} of {len(vm.snapshots)} snapshot(s) older than "
        f"{tuning.onprem_snapshot_max_days:g} days: {', '.join(parts)}, {held}"
        + "".join(f". {note}" for note in notes)
        + " — they are likely no longer needed. check no backup or change still relies on "
        "them; they are removed on the guest's snapshots tab. never remove the zfs, lvm or "
        "rbd snapshot underneath by hand, the guest config still names it"
    )


def _vmid(gone: backups.Gone) -> str:
    return (gone.group.guest_uid or "").split("/", 1)[-1]


def _backup_tool(name: str) -> str | None:
    upper = name.upper()
    return next((tool for mark, tool in _BACKUP_SNAPSHOTS if mark in upper), None)


def _age(delta: timedelta) -> str:
    days = int(delta.total_seconds() // 86400)
    if days >= 1:
        return f"{days} day{'s' if days != 1 else ''}"
    hours = int(delta.total_seconds() // 3600)
    return f"{hours} hour{'s' if hours != 1 else ''}"


def _gib_fine(value: Decimal) -> str:
    # a snapshot delta is often a few gib, where `_gib` rounds to nothing useful
    return f"{float(value):,.1f}" if value < 10 else _gib(value)


def _fine_size(gib: Decimal) -> str:
    # an idle guest's ram state is a few mib, where `~0.0 GiB` says nothing
    if gib >= 1:
        return f"{_gib_fine(gib)} GiB"
    mib = gib * 1024
    return f"{max(mib, Decimal(1)) if mib > 0 else 0:,.0f} MiB"


def site_storage_rate(priced: Iterable[tuple[Pool, dict]]) -> Decimal | None:
    """The site's mean $/GiB-month: all the pools' storage money over the GiB it buys.

    Weighted by capacity rather than averaged over pools, so a 10 TiB array is never
    priced by a tiny cluster's rate. The divisor counts each array **once, by moref**: a
    san mounted by three clusters sits in three pools, and summing the pools' capacity
    would count it three times and leave the rate a third of the real one. Arrays nobody
    mounts stay out of it — no pool's card is paying for their GiB. None when no pool
    could be priced at all.
    """
    money = Decimal(0)
    arrays: dict[str, Datastore] = {}
    for pool, result in priced:
        gib = Decimal(str(result["capacity"]["storage_gib"]))
        money += Decimal(str(result["rates"]["storage_gib_month"])) * gib
        for datastore in pool.datastores:
            arrays[datastore.uid] = datastore
    capacity = storage_capacity(arrays.values())
    return money / capacity if capacity > 0 else None


def _host_findings(
    pool: Pool, priced: dict, floor: Decimal, hypervisor: str = "vsphere"
) -> list[Finding]:
    """Iron carrying no load. Its share of the pool is cpu + ram, never storage.

    The datastores stay whether the host does or not, so charging a host for them would
    double-count the arrays the rest of the cluster still mounts. A proxmox node with no
    guest that holds ceph's disks or replica copies has a job, so it isn't one.
    """
    capacity = priced["capacity"]
    weights = priced["weights"]
    pool_monthly = Decimal(str(priced["pool_monthly"]))
    busy = {vm.host for vm in pool.vms if vm.running}

    nodes = priced.get("nodes") or {}
    hours = Decimal(str(priced["hours_per_month"]))
    out: list[Finding] = []
    for host in pool.hosts:
        if (host.powered_on and host.name in busy) or host.serves:
            continue
        if host.name in nodes:
            # priced per node: its own card plus its share of the shared part
            rates = nodes[host.name]["rates"]
            monthly = (
                Decimal(str(rates["vcpu_hour"])) * Decimal(host.cores)
                + Decimal(str(rates["ram_gib_hour"])) * host.ram_gib
            ) * hours
        else:
            share = Decimal(str(weights["cpu"])) * Decimal(host.cores) / Decimal(
                str(capacity["vcpu"])
            ) + Decimal(str(weights["ram"])) * host.ram_gib / Decimal(str(capacity["ram_gib"]))
            monthly = pool_monthly * share
        if monthly < floor:
            continue
        iron = f"{host.cores} cores / {_gib(host.ram_gib)} GiB in {pool.name}"
        if not host.powered_on:
            state = (
                f"is switched off but still in the cluster — {iron}, "
                "still in the capex and still licensed"
            )
        elif hypervisor == "proxmox":
            state = (
                f"is powered on with no guest running on it — {iron}. before it goes, check "
                "it isn't there for quorum, shared storage or backups"
            )
        else:
            state = (
                f"is powered on with no vm running on it — {iron}, burning power for nothing"
            )
        out.append(
            Finding(
                kind="zombie-host" if host.powered_on else "powered-off-host",
                resource_id=host.name,
                region=pool.key,
                summary=f"{host.name} {state}",
                monthly=monthly,
                uid=f"{pool.key}/{host.name}",
            )
        )
    return out


def orphan_backup_finding(
    gone: backups.Gone,
    monthly: Decimal | None,
    alias: str,
    peers: bool,
    unread: list[str] | None = None,
) -> Finding:
    """a backup group whose guest is gone. its share of the card is the most removing it
    gives back: gc frees only the chunks no other backup shares"""
    group = gone.group
    newest = group.newest
    where = f"{group.store}/{group.ns}" if group.ns else group.store
    count = len(group.snapshots)
    named = f" ({newest.comment!r})" if newest is not None and newest.comment else ""
    if gone.reused_by is not None:
        vm = gone.reused_by
        why = (
            f"guest {group.id} is {vm.name!r} now, made after the newest of them, so the "
            "vmid was likely reused and these are a gone guest's"
        )
    else:
        where_else = f"{alias} or its peer sites" if peers else alias
        why = f"no guest {group.id} is in {where_else}"
        if unread:
            why += f" (peer {', '.join(unread)} wasn't read, a guest there isn't ruled out)"
    held = f"~{_fine_size(group.logical_gib())} logical"
    if group.protected:
        held += f", {group.protected} protected (pbs keeps those until unprotected)"
    priced = (
        "its share of the backup server's card is what it can give back at most"
        if monthly is not None
        else "the backup server has no card, so nothing is priced"
    )
    return Finding(
        kind=ORPHAN_BACKUP,
        resource_id=group.key,
        region=f"pbs/{group.store}",
        summary=(
            f"{where} keeps {count} backup(s) of {group.kind}/{group.id}{named}, the newest "
            f"{gone.age_days} days old — {why}. {held}. if no restore needs them, remove "
            "the group on the datastore's content tab in pbs; its gc then frees the chunks "
            f"no other backup shares. {priced}"
        ),
        monthly=monthly if monthly is not None else Decimal(0),
        approximate=True,
        uid=f"pbs/{group.key}",
    )


def _subscription_findings(pool: Pool, prices, today) -> list[Finding]:
    """proxmox subscriptions: mixed in one cluster, lapsed, due soon. risks, priced at 0"""
    return [
        Finding(
            kind=notice.kind,
            resource_id=notice.resource_id,
            region=pool.key,
            summary=notice.summary,
            monthly=Decimal(0),
            uid=f"{pool.key}/{notice.kind}/{notice.resource_id}",
        )
        for notice in subscription.notices(pool, prices, today)
    ]


def _thin_findings(pool: Pool, tuning: FinOpsTuning) -> list[Finding]:
    """Thin provisioning promising more than the array has. A risk, so it prices at zero."""
    limit = Decimal(str(tuning.onprem_thin_overcommit_ratio))
    return [
        Finding(
            kind="thin-overcommit",
            resource_id=datastore.name,
            region=pool.key,
            summary=(
                f"{datastore.name} is thin-provisioned {datastore.overcommit:.2f}x: "
                f"{_gib(datastore.provisioned_gib)} GiB promised on "
                f"{_gib(datastore.capacity_gib)} GiB{_copies(datastore)}, "
                f"{_gib(datastore.free_gib)} GiB free — it fills before the vms notice"
            ),
            monthly=Decimal(0),
            uid=datastore.uid,
        )
        for datastore in pool.datastores
        if datastore.overcommit >= limit and datastore.within is None
    ]


def _copies(datastore) -> str:
    # ceph: capacity is after replication, say so or the raw disks look missing
    if datastore.copies is None:
        return ""
    raw = f" of {_gib(datastore.raw_gib)} GiB raw" if datastore.raw_gib else ""
    return f" usable ({datastore.copies:g} copies{raw})"


@dataclass(frozen=True, slots=True)
class _Gap:
    """The storage gap, and how much of it a guest platform owned up to."""

    raw: Decimal
    explained: Decimal = Decimal(0)
    volumes: int = 0
    sources: tuple[str, ...] = ()
    listed: Decimal = Decimal(0)  # what gc named file by file
    rows: int = 0
    kinds: tuple[str, ...] = ()  # of those rows
    # proxmox volumes no guest uses that a csi driver or somebody made, `Verdict.kept`
    kept: Decimal = Decimal(0)
    kept_rows: int = 0
    kept_names: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()  # datastore names left out, a running vm's layout lags
    # proxmox: the guests they were left out for, no config of theirs came back
    unread: tuple[str, ...] = ()
    # ...and the storages nobody answered for, known as last seen only
    silent: tuple[str, ...] = ()
    # guests whose snapshots are on a storage that doesn't say what they hold
    unsized: tuple[str, ...] = ()

    @property
    def unexplained(self) -> Decimal:
        return self.raw - self.explained - self.kept - self.listed

    @property
    def kept_credit(self) -> str:
        if self.kept <= 0:
            return ""
        return (
            f". a further {_gib(self.kept)} GiB is {self.kept_rows} volume(s) no guest uses "
            "that most likely belong to a kubernetes cluster or another tool "
            f"({_names(self.kept_names, 2)}) — ask there before touching them, they are not "
            "counted here"
        )

    @property
    def listed_credit(self) -> str:
        if self.listed <= 0:
            return ""
        return (
            f". another {_gib(self.listed)} GiB is listed file by file in {self.rows} "
            f"{' / '.join(self.kinds)} finding(s) and is not counted here"
        )

    @property
    def skipped_note(self) -> str:
        if not self.skipped:
            return ""
        if self.unread:
            return (
                f". {_names(self.skipped)} left out: the config of {_names(self.unread)} "
                "didn't come back (a node down?), so its disks there would read as nobody's"
            )
        if self.silent:
            return (
                f". {_names(self.skipped)} left out: nobody answered for "
                f"{_names(self.silent)} this time, what is on it is as last seen"
            )
        return (
            f". {_names(self.skipped)} left out: a running vm's layout there is older "
            "than the free-space reading, so its growth would read as nobody's"
        )

    @property
    def unsized_note(self) -> str:
        if not self.unsized:
            return ""
        return (
            f". snapshots of {_names(self.unsized)} may be part of it, their storage "
            "doesn't say what they hold"
        )

    @property
    def credit(self) -> str:
        """The sentence that says the gap is partly somebody's, and whose."""
        if self.explained <= 0:
            return ""
        return (
            f". a further {_gib(self.explained)} GiB of the gap is {self.volumes} "
            f"kubernetes volume(s) no vm holds in {', '.join(self.sources)} — ask the "
            "cluster about those, it accounts for them and this figure does not count "
            "them twice"
        )


def _unaccounted_gib(
    site: SiteInventory,
    tuning: FinOpsTuning,
    guests: Iterable[GuestStorage] = (),
    swept: gc.Sweep | None = None,
    verdict: cns.Verdict | None = None,
    leftovers: volumes.Verdict | None = None,
    *,
    hypervisor: str = "vsphere",
) -> _Gap | None:
    """Used datastore space minus what every vm claims, once both thresholds are passed.

    Summed over the site's flat datastore list on purpose: a shared array sits in every
    pool that mounts it, so a per-pool subtraction would charge one cluster for another
    cluster's vms. A negative gap is normal on an array that dedupes or compresses — the
    vms claim more than the disks hold — and is not a finding.

    An array nobody mounts is left out: `unmounted-datastore` already offers its whole
    capacity back, so counting the space on it again would price the same gib twice and
    bury the real leftovers on the live arrays under it.

    **A kubernetes volume no vm holds is part of this gap and is already reported as a
    claim**, so what the clusters own up to (`finops/k8s/datastores.py`) comes off the top:
    without that the same blocks are offered back twice, once as a pvc and once as
    "orphaned vmdks". A cluster that admits to more than the gap holds leaves nothing to
    report rather than a negative one, and the thresholds are applied to what is left —
    the whole point is that the remainder is the part nobody has accounted for.

    Same for what datastore gc listed and the cns leftovers: those GiB are their own
    findings now, so they come off too, never below zero. a cns leftover is detached (not
    in any vm layout) and in no cluster's claim, so it sits in exactly this gap.

    **A running vm's committed can lag the datastore's free space** by many minutes (seen
    live: 25 GiB grown, `summary.storage` 25 minutes behind), and the difference reads as
    space nobody holds. so the datastores of such a vm are left out of the gap — their
    used space and every claim on them, see `_lagging` — and the summary says which. the
    same for the storages of a proxmox guest whose config didn't come back: its node is
    down, its disks on the shared ones are not nobody's. and for a storage nobody
    answered for, known as last seen: what is on it wasn't listed this time.
    """
    dead = {ds.uid for ds in site.unmounted_datastores}
    unread = [vm for vm in site.vms() if vm.incomplete] if hypervisor == "proxmox" else []
    left_out, vms = _lagging(site, tuning, unread)
    live = [ds for ds in site.datastores if ds.uid not in dead and ds.uid not in left_out]
    skipped = tuple(sorted(ds.name for ds in site.datastores if ds.uid in left_out - dead))
    silent = tuple(sorted(ds.name for ds in site.datastores if ds.stale))
    if skipped and unread:
        log.warning(
            "unaccounted storage: %s left out of the gap, the config of %s didn't come back",
            _names(skipped),
            _names(tuple(vm.name for vm in unread)),
        )
    elif skipped and silent:
        log.warning(
            "unaccounted storage: %s left out of the gap, nobody answered for %s",
            _names(skipped),
            _names(silent),
        )
    elif skipped:
        log.warning(
            "unaccounted storage: %s left out of the gap, a running vm's layout doesn't "
            "match the disk — wait a few minutes and rerun",
            _names(skipped),
        )
    if skipped and not live:
        return None
    used = sum((ds.capacity_gib - ds.free_gib for ds in live if ds.within is None), Decimal(0))
    # a proxmox snapshot's space is in no committed. what the node reports show of it is
    # accounted for, also where it can't be told which snapshot holds it
    claimed = sum(
        (vm.committed_gib + max(vm.snapshot_gib, vm.snapshot_seen_gib) for vm in vms), Decimal(0)
    )
    raw = used - claimed
    owned = [guest for guest in guests if guest.detached_gib > 0]
    explained = min(sum((g.detached_gib for g in owned), Decimal(0)), max(raw, Decimal(0)))
    listed = Decimal(0)
    garbage = [] if swept is None else [g for g in swept.garbage if g.datastore.uid not in left_out]
    cns_rows = [] if verdict is None else [
        row for row in verdict.leftovers
        if row.datastore.uid not in left_out and row.datastore.uid not in dead
    ]
    # a proxmox leftover volume is in no guest's committed, so it sits in this gap too
    pve_rows = [] if leftovers is None else [
        row for row in leftovers.leftovers
        if row.datastore is not None and row.datastore.uid not in left_out | dead
    ]
    # a csi driver's volumes no guest holds are in the gap too, and they aren't nobody's
    others = [] if leftovers is None else [
        v for v in leftovers.kept if v.datastore not in left_out | dead
    ]
    kept = min(
        sum((v.size_gib for v in others), Decimal(0)), max(raw - explained, Decimal(0))
    )
    if garbage or cns_rows or pve_rows:
        held = (
            sum((g.size_gib for g in garbage), Decimal(0))
            + sum((row.size_gib for row in cns_rows), Decimal(0))
            + sum((row.size_gib or Decimal(0) for row in pve_rows), Decimal(0))
        )
        listed = min(held, max(raw - explained - kept, Decimal(0)))
    gap = _Gap(
        raw=raw,
        explained=explained,
        volumes=sum(g.volumes for g in owned),
        sources=tuple(sorted(g.source for g in owned)),
        listed=listed,
        rows=len(garbage) + len(cns_rows) + len(pve_rows),
        kinds=tuple(sorted(
            {row.kind for row in (*garbage, *pve_rows)} | ({"cns-leftover"} if cns_rows else set())
        )),
        kept=kept,
        kept_rows=len(others),
        kept_names=tuple(sorted(v.volid for v in others)),
        skipped=skipped,
        unread=tuple(vm.name for vm in unread),
        silent=silent,
        unsized=tuple(sorted(vm.name for vm in vms if vm.snapshot_unsized)),
    )
    if used <= 0 or gap.unexplained < Decimal(str(tuning.onprem_unaccounted_min_gib)):
        return None
    if gap.unexplained / used * _HUNDRED < Decimal(str(tuning.onprem_unaccounted_min_pct)):
        return None
    return gap


def _lagging(
    site: SiteInventory, tuning: FinOpsTuning, unread: Iterable[Vm] = ()
) -> tuple[set[str], Iterable[Vm]]:
    """datastores to leave out of the gap, and the vms whose claims still count. `unread`
    are proxmox guests with no config: their disks may be on any storage their node reaches.
    one nobody answered for is out too, only its last known numbers are here.

    a vm's committed isn't split per datastore, so one that touches a left-out datastore
    takes all of its datastores out with it, until nothing changes. two ids on one space
    leave together
    """
    out = set(gc.stale(site, tuning)) | {ds.uid for ds in site.datastores if ds.stale}
    lost = {vm.uid for vm in unread}
    for vm in unread:
        out |= {
            ds.uid for ds in site.datastores if volumes.shared(ds) or vm.host in ds.mount_hosts
        }
    vms = [vm for vm in site.vms() if vm.uid not in lost]
    if not out:
        return out, vms
    by_name = {ds.name.strip().lower(): ds.uid for ds in site.datastores}
    space = {ds.uid: ds.within or ds.uid for ds in site.datastores}

    def whole(uids: Iterable[str]) -> set[str]:
        held = {space.get(uid, uid) for uid in uids}
        return {*uids, *(uid for uid, first in space.items() if first in held)}

    out = whole(out)
    spans = {vm.uid: whole(gc.uses(vm, by_name)) for vm in vms}
    grew = True
    while grew:
        grew = False
        for vm in vms:
            if spans[vm.uid] & out and not spans[vm.uid] <= out:
                out |= spans[vm.uid]
                grew = True
    return out, [vm for vm in vms if not spans[vm.uid] & out]


def _names(names: tuple[str, ...], limit: int = 5) -> str:
    shown = ", ".join(names[:limit])
    return shown if len(names) <= limit else f"{shown} and {len(names) - limit} more"


def _disk_summary(vm: Vm, clones: CloneHistory | None = None) -> str:
    what = "a template" if vm.template else "powered off"
    # vcenter carries no power-off timestamp as a property, only as an event, so the
    # pass cannot say for how long — do not imply it can
    promised = (
        f", {_gib(vm.disk_gib)} GiB promised" if vm.disk_gib > vm.committed_gib else ""
    )
    note = _clone_note(vm, clones) if vm.template else None
    guess = vm.guessed_gib > 0
    return (
        f"{vm.name} is {what}, still occupying {'up to ' if guess else ''}"
        f"{_gib(vm.committed_gib)} GiB{promised}. its ram is back in the pool, its disk is not"
        + (". pve doesn't say how full all of it is, so it may give back less" if guess else "")
        + (f". {note}" if note else "")
    )


def _clone_note(vm: Vm, clones: CloneHistory | None) -> str | None:
    """What the event log says about this template, or nothing when it can't say."""
    if clones is None:
        return None
    last = clones.last_cloned.get(vm.uid)
    if last is not None:
        return f"last cloned {last:%Y-%m-%d}"
    if vm.uid in clones.too_young or clones.days < CLONE_MIN_WINDOW_DAYS:
        return None
    return f"never cloned in the last {clones.days} days of event history"


def _gib(value: Decimal) -> str:
    return f"{float(value):,.0f}"
