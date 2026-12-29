"""Site and cluster rate cards, and the line-by-line merge between them.

`rates.allocate()` takes one flat card for one pool, and **a pool is a cluster** — hardware
generations, licensing and therefore $/vcpu-hour differ per cluster, and averaging them
over a site hides the comparison the report exists for. But an operator should not retype
power, rack and lifetime for every cluster on the floor, so the config is two levels:

    onprem:
      dc1:
        inventory: {kind: vsphere, endpoint: vc1.dc1, username: clont-ro, password_env: VC1_PW}
        rate_card: {power_and_cooling: 3400, rack_and_network: 1500, lifetime_months: 48}
        weights: {cpu: 0.5, ram: 0.3, storage: 0.2}
        clusters:
          prod-gen11: {rate_card: {hardware_capex: 480000, licenses: 6000}}
          dev-gen9:   {rate_card: {hardware_capex: 120000, lifetime_months: 60}}

A cluster card names only what is its own and overrides the site **per line**, never
wholesale — `dev-gen9` above keeps its part of dc1's power and rack and replaces only the
lifetime. A cluster the config never mentions has no line of its own, which is what makes
`clusters:` optional: the collector finds the clusters, the config only prices them.

**Every amount is charged once.** The site card is what the site costs, not what each of
its clusters does: dc1's 3400 of power is one bill. So once a pass knows how big the
clusters are, `OnPremSite.spread` shares a site line out over the ones that don't name it,
and a core, a GiB of ram and a GiB of disk cost the same in all of them. A cluster that
names a line pays its own and takes no part of the site's. A site with one cluster has
nobody to share with and pays the site card as it is.

The one trap: `hardware_amortization` and `hardware_capex`/`lifetime_months` are two
spellings of the *same* line. Merging them per key would sum both and bill the iron
twice, so a cluster that names either hardware line drops both of the site's.

A cluster of mixed hardware names its nodes, each with the lines that are its own:

        clusters:
          lab-pve:
            rate_card: {rack_and_network: 300}       # shared: switch, san, staff
            nodes:
              pve-1: {hardware_capex: 24000, power_and_cooling: 120}
              pve-2: {hardware_capex: 9000, power_and_cooling: 60}

Then the cluster card is what the nodes share, and `rates.allocate` bills each vm at its
node's rate. The site card stays the default for what nobody names, so a line any node
names is the nodes' alone: the site's copy of it drops from the shared part (the
cluster's own copy stays, it was written there on purpose). A node card with capex and
no lifetime takes the cluster's or the site's lifetime, a lifetime is not a cost.

This module validates at load time, so a card that cannot produce a price fails on
startup instead of at the first collection — `pool_monthly` is the same function the
allocator uses, so there is one rule, not two that drift.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from clont.core.errors import ConfigError
from clont.finops.onprem.rates import CAPEX_LINES, COST_LINES, card_total, pool_monthly
from clont.providers.onprem.inventory import DEFAULT_TAG_KEYS, Pool

_HARDWARE = ("hardware_amortization", "hardware_capex")
# how long, not how much: never shared out, never multiplied
_LIFETIME = "lifetime_months"
# where each backend answers when the config names no port
DEFAULT_PORTS = {"vsphere": 443, "proxmox": 8006}
# proxmox datacenter manager's api, when a proxmox site is read through it
PDM_PORT = 8443

# one 2-socket host a month, a round guess for a site nobody priced yet (env first run)
# never a measurement: anything priced off it says so in the output
DEFAULT_HOST_CARD = {
    "hardware_capex": Decimal(24000),
    "lifetime_months": Decimal(60),
    "power_and_cooling": Decimal(100),
    "rack_and_network": Decimal(75),
    "licenses": Decimal(360),  # vsphere per-core subscription, ~32 cores
}
# proxmox ve itself is free, a subscription is read off the nodes and never guessed
DEFAULT_PVE_HOST_CARD = {k: v for k, v in DEFAULT_HOST_CARD.items() if k != "licenses"}
DEFAULT_CARDS = {"vsphere": DEFAULT_HOST_CARD, "proxmox": DEFAULT_PVE_HOST_CARD}


def _secret(password: str | None, env: str | None) -> str:
    # `echo secret | base64` leaves a line break on the end
    return (password or os.environ.get(env or "", "")).rstrip("\r\n")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")  # reject unknown keys to catch yaml typos


class RateCard(_Model):
    """Monthly cost lines for one pool. Every line optional — sites and clusters each
    carry a piece, and only the merge has to add up to something."""

    hardware_amortization: Decimal | None = None   # or capex / lifetime below
    hardware_capex: Decimal | None = None
    lifetime_months: Decimal | None = None
    power_and_cooling: Decimal | None = None       # or measured via redfish, later
    rack_and_network: Decimal | None = None
    licenses: Decimal | None = None                # vmware/rhel/windows
    support: Decimal | None = None
    staff: Decimal | None = None                   # off by default, it is arguable

    def lines(self) -> dict[str, Decimal]:
        """Only the lines the operator actually set — an absent line is not a zero."""
        return {key: value for key, value in self.model_dump().items() if value is not None}

    def over(self, base: RateCard) -> RateCard:
        """This card laid over `base`, line by line. Hardware is one line in two spellings."""
        merged = base.lines() | self.lines()
        if any(key in self.lines() for key in _HARDWARE):
            for key in _HARDWARE:
                if key not in self.lines():
                    merged.pop(key, None)
        return RateCard(**merged)

    def times(self, count: int) -> RateCard:
        """n of this card. a lifetime is a duration, not a cost, so it stays"""
        return RateCard(
            **{
                key: value if key == _LIFETIME else value * count
                for key, value in self.lines().items()
            }
        )


class Weights(_Model):
    """How the pool cost splits over cpu, ram and storage.

    Arguable by design, which is why they live here and get printed in the report beside
    every number they produced.
    """

    cpu: Decimal = Decimal("0.5")
    ram: Decimal = Decimal("0.3")
    storage: Decimal = Decimal("0.2")

    @model_validator(mode="after")
    def _must_sum_to_one(self) -> Weights:
        total = self.cpu + self.ram + self.storage
        if abs(total - 1) > Decimal("0.000001"):
            raise ValueError(f"weights must sum to 1.0, got {total}")
        return self


# a card's line, its amount, what all the pools that pay it have between them
_Bill = tuple[str, Decimal, dict[str, Decimal]]


def _together(pools: Iterable[Pool]) -> dict[str, Decimal]:
    """the pools' capacity as if they were one"""
    sizes = [pool.capacity() for pool in pools]
    return {
        key: sum((size[key] for size in sizes), Decimal(0))
        for key in ("vcpu", "ram_gib", "storage_gib")
    }


def _share(pool: Pool, bills: list[_Bill], weights: Weights) -> tuple[RateCard, Weights | None]:
    """what the pool pays of each line, and how that splits over cpu, ram and storage. not
    by `weights` again: a pool short of disk pays less for disk, so that a core and a gib
    cost the same in every pool that shares a line"""
    size = pool.capacity()
    split = {"vcpu": weights.cpu, "ram_gib": weights.ram, "storage_gib": weights.storage}
    card = {line: amount for line, amount, _ in bills if line == _LIFETIME}
    money = dict.fromkeys(split, Decimal(0))
    for line, amount, whole in bills:
        if line == _LIFETIME:
            continue
        parts = {key: amount * weight * (size[key] / whole[key]) for key, weight in split.items()}
        card[line] = sum(parts.values(), Decimal(0))
        # what a purchase costs a month. with no lifetime `allocate` refuses the card
        months = (card.get(_LIFETIME) or 1) if line == "hardware_capex" else 1
        for key, part in parts.items():
            money[key] += part / months
    total = sum(money.values())
    if total == 0:
        return RateCard(**card), None
    cpu, ram, storage = (part / total for part in money.values())
    return RateCard(**card), Weights(cpu=cpu, ram=ram, storage=storage)


class ClusterConfig(_Model):
    """What one cluster owns. Anything left out comes from the site."""

    rate_card: RateCard = Field(default_factory=RateCard)
    weights: Weights | None = None
    # mixed hardware: node name -> the lines that are that node's own
    nodes: dict[str, RateCard] = Field(default_factory=dict)
    # set only by `spread`, never from yaml: its `weights` are for the shared part alone
    _node_weights: Weights | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _node_names(self) -> ClusterConfig:
        if any(not name.strip() for name in self.nodes):
            raise ValueError("a node card has an empty name")
        return self

    def named(self) -> set[str]:
        """the lines the cluster or one of its nodes has its own of, the site's copy of
        them is not for it. hardware is one line in two spellings"""
        # a node's lifetime is not a cost, the shared capex still needs one
        lines = {key for card in self.nodes.values() for key in card.lines()} - {_LIFETIME}
        lines |= set(self.rate_card.lines())
        return lines | set(_HARDWARE) if lines & set(_HARDWARE) else lines

    def split(self, site: RateCard) -> tuple[RateCard, dict[str, RateCard]]:
        """the shared card and each node's, laid over the site. see the module doc"""
        named = self.named()
        inherited = {key: value for key, value in site.lines().items() if key not in named}
        shared = self.rate_card.over(RateCard(**inherited))
        lifetime = self.rate_card.over(site).lifetime_months
        nodes = {
            name: card
            if card.hardware_capex is None or card.lifetime_months is not None or lifetime is None
            else card.model_copy(update={"lifetime_months": lifetime})
            for name, card in self.nodes.items()
        }
        return shared, nodes


class InventoryConfig(_Model):
    """Where the hypervisor is and which read-only account to read it with.

    The password is not a clont secret store: either it sits in the yaml (which is the
    agent's own file, mode 600) or `password_env` names the variable it arrives in —
    a k8s secret as `secretKeyRef`, systemd's `EnvironmentFile`. Exactly one of the two,
    so a stale inline password can never shadow the env one.
    """

    kind: Literal["vsphere", "proxmox"] = "vsphere"  # libvirt joins here, same pools out
    endpoint: str                          # vcenter / proxmox host, no scheme
    username: str                          # read-only account, `user@realm!id` is a pve token
    password: str | None = None            # or the pve token secret
    password_env: str | None = None
    port: int = Field(default=443, gt=0, lt=65536)  # 8006 when kind is proxmox
    verify_ssl: bool = True                # a self-signed lab cert is the operator's call
    ca_bundle: str | None = None           # pem for a private ca, instead of turning tls off
    # trailing window the perf pass asks for. 0 reads no counters at all, and then every
    # vm is charged what it reserved. capped at 30 days, because that is how long vcenter
    # keeps the 2-hour rollups by default and a longer ask just reads short
    usage_window_days: int = Field(default=14, ge=0, le=30)
    # the waste pass lists vmdk/vmx files for datastore gc. needs Datastore.Browse, and
    # without it the pass warns and the storage gap stays a size. false skips the tasks
    browse: bool = True
    # cns container cluster id -> the `kubernetes:` cluster name it is. the only proof
    # `cns-leftover` takes, map an id only if no other cluster runs with it
    cns_clusters: dict[str, str] = Field(default_factory=dict)
    # proxmox tags are flat (`team-web`), so these are the keys a tag is split on. a tag
    # with no known key stays whole, a pool always becomes `pool=<name>`
    tag_keys: list[str] = Field(default_factory=lambda: list(DEFAULT_TAG_KEYS))
    # proxmox storages a cluster clont doesn't read also reaches: what no guest here points
    # at there may be that cluster's, so they get no leftover verdict
    shared_storages: list[str] = Field(default_factory=list)
    # proxmox: the cost window's past days put back off each guest's rrd, so the first
    # run has a month to date. false prices the pass's own day only, as vsphere does
    backfill: bool = True
    # proxmox: `pdm` reads every cluster a proxmox datacenter manager has as a remote,
    # with one pdm token. `endpoint` is the pdm then, and each remote is a site of its own,
    # `<site>/<remote>`
    via: Literal["direct", "pdm"] = "direct"
    # pdm: the remotes to read, none is every pve remote it has
    remotes: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _port_per_kind(cls, data: object) -> object:
        # the field default is vsphere's, so only proxmox needs filling in
        if isinstance(data, dict) and data.get("kind") == "proxmox" and data.get("port") is None:
            port = PDM_PORT if data.get("via") == "pdm" else DEFAULT_PORTS["proxmox"]
            return {**data, "port": port}
        return data

    @model_validator(mode="after")
    def _one_password_source(self) -> InventoryConfig:
        if not self.endpoint.strip():
            raise ValueError("inventory.endpoint is empty")
        if bool(self.password) == bool(self.password_env):
            raise ValueError("set exactly one of inventory.password / inventory.password_env")
        if self.via == "pdm":
            if self.kind != "proxmox":
                raise ValueError("inventory.via: pdm reads proxmox clusters, set kind: proxmox")
            if "!" not in self.username:
                raise ValueError(
                    "inventory.username: through pdm clont reads with a pdm api token, "
                    "`user@realm!name`"
                )
        elif self.remotes:
            raise ValueError("inventory.remotes: only a site read through pdm has remotes")
        return self

    @property
    def pdm(self) -> bool:
        return self.via == "pdm"

    def secret(self) -> str:
        """The password, read at use time — the env may be filled after load."""
        value = _secret(self.password, self.password_env)
        if not value:
            raise ConfigError(f"{self.password_env} is not set, no {self.kind} password")
        return value


class SubscriptionConfig(_Model):
    """proxmox ve support subscriptions: the list prices clont reports them at, and
    whether they go on the pool's card"""

    # eur per cpu socket per year, net, proxmox.com's list as of 2026
    community: Decimal = Field(default=Decimal(120), ge=0)
    basic: Decimal = Field(default=Decimal(370), ge=0)
    standard: Decimal = Field(default=Decimal(550), ge=0)
    premium: Decimal = Field(default=Decimal(1100), ge=0)
    # one eur in the card's currency. set, the subscriptions become a pool's `licenses`
    # line when its card has none. unset, they are reported and priced nowhere
    eur_rate: Decimal | None = Field(default=None, gt=0)
    # a due date this close is flagged, so the renewal is in the budget
    renew_days: int = Field(default=30, ge=0)

    def price(self, level: str) -> Decimal:
        return getattr(self, level)


class BackupConfig(_Model):
    """proxmox backup server: where it is, its own read-only token (`DatastoreAudit` on
    `/datastore`), and what the box costs a month, if clont should split that over the
    guests it keeps backups of. no card, the backups are metered and priced nowhere"""

    kind: Literal["pbs"] = "pbs"
    endpoint: str
    username: str                          # `clont@pbs!ro` is a token
    password: str | None = None            # or the token secret
    password_env: str | None = None
    port: int = Field(default=8007, gt=0, lt=65536)
    verify_ssl: bool = True
    ca_bundle: str | None = None
    # only these datastores, every one the token sees when empty
    datastores: list[str] = Field(default_factory=list)
    # a pbs several clusters back up to keeps one namespace each: this site's. the split
    # still counts every group, the free space is then the site's without one
    namespaces: list[str] = Field(default_factory=list)
    rate_card: RateCard | None = None

    @model_validator(mode="after")
    def _sound(self) -> BackupConfig:
        if not self.endpoint.strip():
            raise ValueError("backup.endpoint is empty")
        if bool(self.password) == bool(self.password_env):
            raise ValueError("backup: set exactly one of password and password_env")
        if self.rate_card is not None:
            try:
                pool_monthly(self.rate_card.lines())
            except ConfigError as exc:
                raise ValueError(f"backup.rate_card: {exc}") from None
        return self

    def secret(self) -> str:
        value = _secret(self.password, self.password_env)
        if not value:
            raise ConfigError(f"{self.password_env} is not set, no pbs password")
        return value

    def monthly(self) -> Decimal | None:
        return pool_monthly(self.rate_card.lines()) if self.rate_card is not None else None


class NetworkConfig(_Model):
    """proxmox: each guest's traffic a day off its rrd, and what a GiB of it costs, if
    anything. pve counts every byte on its nics, neighbours on the bridge too"""

    meter: bool = True
    # in the card's currency. zero, the traffic is metered and priced nowhere: price
    # only what the card doesn't already pay for, a metered transit bill
    price_in_gib: Decimal = Field(default=Decimal(0), ge=0)
    price_out_gib: Decimal = Field(default=Decimal(0), ge=0)

    @property
    def priced(self) -> bool:
        return self.price_in_gib > 0 or self.price_out_gib > 0


class OnPremSite(_Model):
    """One site: where to read it, the default card, and the clusters that differ.

    `inventory` is optional on purpose — a site can be priced before anyone hands over a
    read-only account, and the card validates on its own either way.
    """

    inventory: InventoryConfig | None = None
    rate_card: RateCard = Field(default_factory=RateCard)
    weights: Weights = Field(default_factory=Weights)
    clusters: dict[str, ClusterConfig] = Field(default_factory=dict)
    subscription: SubscriptionConfig = Field(default_factory=SubscriptionConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    backup: BackupConfig | None = None
    # set only by `with_default_card`, never from yaml: rate_card is one host's guess
    _per_host: bool = PrivateAttr(default=False)

    @classmethod
    def with_default_card(cls, inventory: InventoryConfig) -> OnPremSite:
        """a site with no card of its own, priced at its kind's default card per host"""
        site = cls(inventory=inventory, rate_card=RateCard(**DEFAULT_CARDS[inventory.kind]))
        site._per_host = True
        return site

    @property
    def default_card(self) -> bool:
        """priced off the built-in guess, not the operator's numbers"""
        return self._per_host

    def sized(self, hosts: dict[str, int]) -> OnPremSite:
        """the per-host default card times each pool's host count. as-is for a real card"""
        if not self._per_host:
            return self
        clusters = {
            key: ClusterConfig(rate_card=self.rate_card.times(count))
            for key, count in hosts.items()
            if count > 0
        }
        return self.model_copy(update={"clusters": clusters})

    def spread(self, pools: Sequence[Pool], floor: Sequence[Pool] = ()) -> OnPremSite:
        """this config with every amount charged once: each pool a pass found gets a card of
        its own, with its part of the lines it shares. see the module doc

        `floor` is every pool on this config when another provider prices some of them, the
        remotes of one pdm: ours among them, in an order all of them agree on"""
        # no capacity is no price: a part put on it would be missing from the total
        floor = [pool for pool in floor or pools if all(pool.capacity().values())]
        if len(floor) < 2:
            return self
        cards = [(pool, self._own(pool, floor)) for pool in floor]
        site = self.rate_card.lines()
        whole = {
            line: _together(pool for pool, own in cards if line not in own.named())
            for line in site
        }
        clusters = {}
        for pool, own in cards:
            if not any(pool is mine for mine in pools):
                continue
            bills = [(line, site[line], whole[line]) for line in site if line not in own.named()]
            # a bare name is that cluster in every datacenter, one card for all of them
            same = _together(p for p in floor if self._entry(p) == self._entry(pool))
            bills += [(line, amount, same) for line, amount in own.rate_card.lines().items()]
            card, weights = _share(pool, bills, self.weights)
            clusters[pool.key] = ClusterConfig(
                rate_card=card, weights=own.weights or weights, nodes=own.nodes
            )
            clusters[pool.key]._node_weights = own.weights or self.weights
        return self.model_copy(update={"rate_card": RateCard(), "clusters": clusters})

    def _own(self, pool: Pool, floor: Sequence[Pool]) -> ClusterConfig:
        """the cluster's entry with the node cards that are this pool's: a card goes with its
        host, and one for a node nobody has is still paid, by the first of that name"""
        own = self.clusters.get(self._entry(pool)) or ClusterConfig()
        same = [p for p in floor if self._entry(p) == self._entry(pool)]

        def home(node: str) -> Pool:
            return next((p for p in same if node in {h.name for h in p.hosts}), same[0])

        nodes = {name: card for name, card in own.nodes.items() if home(name) is pool}
        return own.model_copy(update={"nodes": nodes})

    def unmatched(self, pools: Iterable[Pool]) -> list[str]:
        """cluster cards none of the pools takes: a typo, or a cluster gone"""
        return sorted(set(self.clusters) - {self._entry(pool) for pool in pools})

    def _entry(self, pool: Pool) -> str:
        # same rule as `card_for`, a qualified name wins
        return pool.key if pool.key in self.clusters else pool.name

    def pool(self, cluster: str) -> dict[str, dict[str, Decimal]]:
        """The flat card + weights for one cluster, ready for `allocate()`.

        An unknown cluster is not an error: it gets the site card, same as a cluster
        listed with no overrides.
        """
        own = self.clusters.get(cluster) or ClusterConfig()
        weights = (own.weights or self.weights).model_dump()
        if not own.nodes:
            return {"rate_card": own.rate_card.over(self.rate_card).lines(), "weights": weights}
        shared, nodes = own.split(self.rate_card)
        return {
            "rate_card": shared.lines(),
            "weights": weights,
            "node_weights": (own._node_weights or own.weights or self.weights).model_dump(),
            # `Pool.allocation_payload` puts each next to its node's iron
            "node_cards": {name: card.lines() for name, card in nodes.items()},
        }

    def card_for(self, key: str, name: str) -> dict[str, dict[str, Decimal]]:
        """The card for a pool the collector found. A qualified name wins over a bare one.

        Two datacenters behind one vcenter may each hold a "prod" cluster, so an operator
        who has to tell them apart writes `DC0/prod` in `clusters:` and that entry prices
        that one alone.
        """
        return self.pool(key if key in self.clusters else name)

    def pools(self) -> dict[str, dict[str, dict[str, Decimal]]]:
        """Every cluster the config names. Empty when the site card prices all of them."""
        return {name: self.pool(name) for name in self.clusters}

    @model_validator(mode="after")
    def _cards_must_price_something(self) -> OnPremSite:
        # the site card is only checked on its own when it is the only card there is;
        # with clusters named it is free to be a fragment (a lifetime, a power line)
        subjects = self.pools() or {"": self.pool("")}
        for name, pool in subjects.items():
            where = f"cluster {name!r}" if name else "site rate_card"
            nodes = pool.get("node_cards") or {}
            try:
                if not nodes:
                    pool_monthly(pool["rate_card"])
                    continue
                # the nodes may carry every line, the shared part only has to be sound
                card_total(pool["rate_card"])
            except ConfigError as exc:
                raise ValueError(f"{where}: {exc}") from None
            for node, card in nodes.items():
                try:
                    pool_monthly(card)
                except ConfigError as exc:
                    raise ValueError(f"{where}, node {node!r}: {exc}") from None
        if self.backup is not None and self.inventory is not None and (
            self.inventory.kind != "proxmox"
        ):
            # a pbs group names a pve vmid, a vsphere guest would never match one
            raise ValueError("backup: a proxmox backup server goes on a proxmox site")
        if self.backup is not None and self.inventory is not None and self.inventory.pdm and (
            len(self.inventory.remotes) != 1
        ):
            # vmid 100 is in every cluster, a pbs group doesn't say which one it came from
            raise ValueError(
                "backup: through pdm every remote is a site, name the one cluster this pbs "
                "backs up in inventory.remotes"
            )
        return self


# re-exported so a reader of the config models can see what a card may hold
__all__ = [
    "CAPEX_LINES",
    "COST_LINES",
    "DEFAULT_CARDS",
    "DEFAULT_HOST_CARD",
    "DEFAULT_PVE_HOST_CARD",
    "BackupConfig",
    "ClusterConfig",
    "InventoryConfig",
    "NetworkConfig",
    "OnPremSite",
    "RateCard",
    "Weights",
]
