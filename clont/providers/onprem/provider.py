"""One site of own iron, behind the same `Provider` protocol as an aws account.

The mapping that makes on-prem fit a cloud-shaped interface:

| protocol | here |
|---|---|
| `alias` | the site (`dc1`), exactly as in `onprem:` in the config |
| `account_id` | the vcenter's instance uuid — it survives a rename, the endpoint does not |
| `regions()` | the pools, i.e. clusters and standalone hosts |
| `client(service)` | a backend session; `"inventory"` is the only service there is |

On proxmox (`kind: proxmox`) the same table holds: `account_id` is a uuid derived from the
cluster name and its nodes, and the one pool is the cluster, or the node standing alone.
Read through a datacenter manager (`via: pdm`), every pve remote is a provider of its own,
`<site>/<remote>`, with the same id and pool as read directly: `pdm_remotes` names them.

It carries the whole site config, rate cards included, the same way `AWSProvider.cur`
carries a billing location: the collector gets handed a provider and nothing else, so
anything it needs to price what it finds has to be reachable from here.

**Sessions are short-lived, by one pass.** vcenter expires an idle session (30 minutes by
default) and the collector runs hourly, so a session held open between cycles is a
session that is dead when it is next needed. Every pass logs in and logs out, which is
also what an operator watching the session list expects to see.

So the caching is on the *result*, not the connection: `inventory()` keeps the last pass
for `pass_ttl_seconds` so `collect()` and `recommendations()` in the same cycle share one
login instead of walking the whole vcenter twice.

One thing points the other way: **a guest platform knows something about this site that
vcenter will not say.** A kubernetes volume nothing has attached is datastore space
belonging to no vm, which from here is indistinguishable from an iso or a dead vm folder.
So a cluster priced by this site registers itself with `attach_guest`, and the waste pass
subtracts what it owns up to instead of offering the same blocks back twice. The hooks are
plain callables and one that raises is dropped — a cluster is never the site's dependency.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

from clont.core.errors import ConfigError
from clont.core.logging import get_logger
from clont.core.models import Cloud
from clont.finops.guests import GuestStorage
from clont.finops.onprem.config import BackupConfig, InventoryConfig, OnPremSite
from clont.providers.onprem.history import Rebuilt
from clont.providers.onprem.inventory import Datastore, Host, Pool, SiteInventory, Vm
from clont.providers.onprem.pbs import BackupSite, PbsReader
from clont.providers.onprem.pdm import ROLE as PDM_ROLE
from clont.providers.onprem.pdm import PdmRemote
from clont.providers.onprem.proxmox import ROLE as PROXMOX_ROLE
from clont.providers.onprem.proxmox import ProxmoxInventory
from clont.providers.onprem.vsphere import BROWSE_GRANT, VsphereInventory

log = get_logger("clont.providers.onprem")

PASS_TTL_SECONDS = 300
# a proxmox node report is seconds of work on the node. a pass that only bills reuses one
# this old, a thin disk's fill moves slowly. the waste pass always reads it fresh
REPORT_MAX_AGE_SECONDS = 6 * 3600
# backups land once or twice a day, a pbs read this old is still the picture
BACKUP_MAX_AGE_SECONDS = 6 * 3600
# past days don't change once they are over, the traffic of today does
HISTORY_MAX_AGE_SECONDS = 6 * 3600
INVENTORY = "inventory"

Session = VsphereInventory | ProxmoxInventory


def pdm_remotes(config: InventoryConfig) -> list[str]:
    """the remotes a site read through pdm is: every pve remote pdm has, or the ones
    `inventory.remotes` names that it has"""
    reader = PdmRemote(
        config.endpoint,
        config.username,
        config.secret(),
        remote="",
        port=config.port,
        verify_ssl=config.verify_ssl,
        ca_bundle=config.ca_bundle,
    )
    try:
        found = reader.remotes()
    finally:
        reader.close()
    if not config.remotes:
        return found
    missing = [name for name in config.remotes if name not in found]
    if missing:
        log.warning("pdm at %s has no pve remote %s", config.endpoint, ", ".join(missing))
    return [name for name in config.remotes if name in found]


class OnPremProvider:
    cloud = Cloud.ONPREM

    def __init__(
        self,
        alias: str,
        site: OnPremSite,
        *,
        remote: str | None = None,
        pass_ttl_seconds: float = PASS_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if site.inventory is None:
            raise ConfigError(f"onprem.{alias} has no inventory block, nothing to read")
        if site.inventory.pdm and not remote:
            raise ConfigError(f"onprem.{alias} is read through pdm, one remote a provider")
        self.alias = alias
        # the pdm remote this provider is, none when it reads the cluster directly
        self.remote = remote
        self.account_id: str | None = None  # backend's own id, set in authenticate()
        self._site = site
        self._config: InventoryConfig = site.inventory
        self._ttl = pass_ttl_seconds
        self._clock = clock
        self._last: tuple[float, SiteInventory] | None = None
        self._browsed: tuple[float, SiteInventory] | None = None
        # what a peer's gc needs: vms with their devices, no browse, no perf
        self._peer_pass: tuple[float, SiteInventory] | None = None
        # proxmox volume key -> when a waste pass first saw nothing point at it. the age of
        # a leftover on a storage that doesn't record one (rbd, zfs). lives as long as
        # the provider does: collectors are built fresh every cycle
        self.volume_seen: dict[str, datetime] = {}
        # proxmox node -> (monotonic time, report), what the passes share
        self._reports: dict[str, tuple[float, str]] = {}
        # proxmox node, guest or a node's own storage -> what it was when it last answered,
        # for a node that is down
        self._seen: dict[str, Host | Vm | Datastore] = {}
        # who pays for a shared disk and what a linked clone is made from, kept for a guest
        # that isn't read this time
        self._shares: dict[str, dict[str, Any]] = {}
        # past days off the rrd: when they were read, and for which days
        self._history: (
            tuple[float, date, tuple[date, ...], tuple[str, ...], Rebuilt] | None
        ) = None
        self._guests: list[tuple[str, Callable[[], GuestStorage]]] = []
        # the ones that didn't answer when last asked
        self.guests_unread: tuple[str, ...] = ()
        # (store, namespace, has a card) on our backup server another site says is its own
        self.backup_elsewhere: tuple[tuple[str, str, bool], ...] = ()
        # the other sites clont reads, a vcenter sharing an array with this one
        self._peers: list[tuple[str, Callable[[], SiteInventory]]] = []
        # the other remotes of the same pdm: one card in the yaml, so they share it. and
        # whether there are more that didn't come up
        self.beside: tuple[OnPremProvider, ...] = ()
        self.beside_down = False
        # when one of them asked for our pools and the read failed, and with what
        self._failed: tuple[float, Exception] | None = None
        # the pass the cards were last worked out for, and the cards
        self._priced: tuple[SiteInventory, OnPremSite] | None = None
        # cluster cards that fit nothing, said once
        self._unmatched: list[str] = []
        # Datastore.Browse, checked once per run: datastores never to browse again, and
        # whether that is all of them
        self._browse_checked = False
        self._browse_skip: frozenset[str] = frozenset()
        self._browse_off = False
        # the pbs read and when, shared by both passes
        self._backups: tuple[float, BackupSite] | None = None
        self._pbs_checked = False
        # the clone events failed once, warned, not asked again this run
        self._clones_off = False
        # same for cns
        self._cns_off = False

    @property
    def site(self) -> OnPremSite:
        """The rate cards for this site — what prices whatever the pass finds."""
        if self._last is None:
            return self._site
        found = self._last[1]
        if self._priced is None or self._priced[0] is not found:
            self._priced = (found, self._price(found.pools))
        return self._priced[1]

    def _price(self, pools: tuple[Pool, ...]) -> OnPremSite:
        if self._site.default_card:
            # the built-in card is per host, so it scales with what the pass found
            return self._site.sized({pool.key: len(pool.hosts) for pool in pools})
        found = {self.alias: pools} | {other.alias: other.known_pools() for other in self.beside}
        # by alias, the order every remote has the pools in
        floor = [pool for _, known in sorted(found.items()) for pool in known or ()]
        if None not in found.values() and not self.beside_down and self.alias == min(found):
            self._warn_unmatched(floor)
        if len(floor) > 1 and self._site.rate_card.lines():
            self._say_empty(pools)
        return self._site.spread(pools, floor)

    def _say_empty(self, pools: tuple[Pool, ...]) -> None:
        for pool in pools:
            if empty := [key for key, value in pool.capacity().items() if not value]:
                log.info(
                    "%s: %s has no %s in this pass, the others pay its part of the site card",
                    self.alias, pool.key, ", ".join(empty),
                )

    def _warn_unmatched(self, pools: list[Pool]) -> None:
        names = self._site.unmatched(pools)
        if names and names != self._unmatched:
            found = ", ".join(pool.key for pool in pools[:5]) or "nothing"
            log.warning(
                "%s: `clusters:` has a card for %s, no cluster or host here has that name, so "
                "it is charged to nobody. found: %s",
                self.alias,
                ", ".join(names),
                found + (" ..." if len(pools) > 5 else ""),
            )
        self._unmatched = names

    def known_pools(self) -> tuple[Pool, ...] | None:
        """the pools of the last pass, for a remote that shares our card. the first to ask
        reads them and our own pass finds it cached. none when that failed"""
        if self._last is not None and not self._sits_out():
            return self._last[1].pools
        try:
            return self.inventory().pools
        except Exception as exc:  # noqa: BLE001 - our own collectors report it as an error
            if not self._sits_out():
                self._failed = (self._clock(), exc)
                log.warning(
                    "%s: not read, takes no part of the site card: %s", self.alias, exc
                )
            return None

    def _sits_out(self) -> bool:
        """a remote was priced without us just now. were we to answer after all, the card
        would be charged for us on top"""
        return self._failed is not None and self._clock() - self._failed[0] < self._ttl

    def authenticate(self) -> None:
        """Log in once and out again, to fail at startup rather than at the first pass."""
        if not self._config.verify_ssl:
            # here and not in the session, a pass opens several
            log.warning(
                "%s tls verification is off for %s", self._config.kind, self._config.endpoint
            )
        with self._session() as session:
            self.account_id = session.instance_uuid
            held = session.write_grants()
        if held:
            role = "PVEAuditor" if self._config.kind == "proxmox" else "Read-Only"
            self._warn_grants(self._config.username, held, role)
        log.info("authenticated %s at %s (%s)", self.alias, self._config.endpoint, self.account_id)

    def _warn_grants(self, user: str, held: list[str], role: str) -> None:
        more = f" and {len(held) - 3} more" if len(held) > 3 else ""
        log.warning(
            "%s: %s holds more than clont needs: %s%s. clont only reads, the %s role is enough",
            self.alias, user, ", ".join(held[:3]), more, role,
        )

    def inventory(self, *, refresh: bool = False) -> SiteInventory:
        """One pass over the site, measured usage included, reused within the ttl.

        The perf read rides on the same session on purpose: it is the expensive half of
        the pass and both collectors want it, so paying for it twice an hour would be two
        logins and two walks of the whole vcenter for one set of numbers.
        """
        if self._sits_out():
            raise self._failed[1]
        if not refresh and self._last is not None:
            age = self._clock() - self._last[0]
            if age < self._ttl:
                return self._last[1]
        with self._session() as session:
            site = session.site(
                usage_window_days=self._config.usage_window_days, clones=not self._clones_off
            )
            self._clones_off = self._clones_off or session.clones_failed
        self._last = (self._clock(), site)
        return site

    def browsed_inventory(self, *, layout_lag_minutes: float | None = None) -> SiteInventory:
        """The pass plus the datastore file list, for the waste pass and nobody else.

        Its own cache: the hourly cost pass has no use for a browse task per datastore,
        and must not wait on one. `inventory.browse: false` makes this `inventory()`.
        """
        if not self._config.browse or self._browse_off:
            # gc won't run on this site, but a peer's gc may still want our vms
            return self.inventory()
        if self._browsed is not None and self._clock() - self._browsed[0] < self._ttl:
            return self._browsed[1]
        with self._session() as session:
            self._check_browse(session)
            site = session.site(
                usage_window_days=self._config.usage_window_days,
                browse=not self._browse_off,
                browse_skip=self._browse_skip,
                clones=not self._clones_off,
                # cns volumes are judged against the clusters' pvs, none attached -> no read
                cns=bool(self._guests) and not self._cns_off,
                devices=True,
                layout_lag_minutes=layout_lag_minutes,
            )
            self._clones_off = self._clones_off or session.clones_failed
            self._cns_off = self._cns_off or session.cns_failed
            # refused inside the task: browse() warned this once, never ask again
            self._skip_browse(session.browse_denied, site)
        now = self._clock()
        self._browsed = (now, site)
        self._last = (now, site)
        return site

    def backups(self) -> BackupSite | None:
        """the site's backup server, every group in it. none when the site names none, or
        the read failed and none came back before: backups are extra, the pass bills"""
        config = self._site.backup
        if config is None:
            return None
        if self._backups is not None and self._clock() - self._backups[0] < BACKUP_MAX_AGE_SECONDS:
            return self._backups[1]
        try:
            with self._pbs_reader(config) as reader:
                found = reader.read()
                held = None if self._pbs_checked else reader.write_grants()
        except Exception as exc:  # noqa: BLE001 - a backup server down is not the site down
            log.warning("%s: backup server %s not read: %s", self.alias, config.endpoint, exc)
            return self._backups[1] if self._backups is not None else None
        self._pbs_checked = True
        if held:
            self._warn_grants(config.username, held, "DatastoreAudit")
        stores = {store.name: store for store in found.stores}
        if self._backups is not None:
            # one it couldn't list, as it was when it could: the others don't pay its share
            stores |= {s.name: s for s in self._backups[1].stores if s.name in found.blind}
        found = replace(
            found,
            stores=tuple(store for _, store in sorted(stores.items())),
            elsewhere=self.backup_elsewhere,
        )
        self._backups = (self._clock(), found)
        return found

    def hidden_guests(self, vmids: set[str]) -> set[str] | None:
        """the vmids the site's token couldn't see a guest of, were there one. none when
        that couldn't be asked, which judges nothing"""
        if self._config.kind != "proxmox":
            return None
        try:
            with self._session() as session:
                if not isinstance(session, ProxmoxInventory):
                    return None
                return session.hidden_guests(vmids)
        except Exception as exc:  # noqa: BLE001 - not knowing is an answer: nothing is judged
            log.warning("%s: guest visibility not read: %s", self.alias, exc)
            return None

    def _pbs_reader(self, config: BackupConfig) -> PbsReader:
        return PbsReader(
            config.endpoint,
            config.username,
            config.secret(),
            port=config.port,
            verify_ssl=config.verify_ssl,
            ca_bundle=config.ca_bundle,
            datastores=config.datastores,
        )

    def history(self, days: list[date]) -> Rebuilt | None:
        """`days` rebuilt off proxmox's rrd so the first run already has a month to date,
        and each guest's traffic on them. none on vsphere, with `inventory.backfill: false`
        and `network.meter: false`, or when the read failed: then the pass's own day is
        all the spend there is. backfill off, no day is rebuilt; meter off, no traffic"""
        backfill = self._config.backfill
        meter = self.site.network.meter
        if self._config.kind != "proxmox" or not (backfill or meter) or not days:
            return None
        today = datetime.now(UTC).date()
        wanted = tuple(sorted(days))
        site = self.inventory()
        last = None
        if self._history is not None:
            when, *asked, built = self._history
            # past days take today's storages, so they are read again once a missing one is back
            if asked == [today, wanted, site.unread]:
                last = built
                if self._clock() - when < HISTORY_MAX_AGE_SECONDS:
                    return built
        try:
            with self._session() as session:
                built = session.history(site, list(wanted))
        except Exception as exc:  # noqa: BLE001 - the past is extra, the pass still bills
            log.warning("%s: past days not read off the rrd: %s", self.alias, exc)
            return last
        if not backfill:
            built = Rebuilt(traffic=built.traffic)
        if not meter:
            built.traffic = {}
        self._history = (self._clock(), today, wanted, site.unread, built)
        return built

    def peer_inventory(self) -> SiteInventory:
        """our vms with their device backings, for another site's gc. the browsed pass
        when it's fresh, else its own short one with no browse and no perf"""
        now = self._clock()
        for cached in (self._browsed, self._peer_pass):
            if cached is not None and now - cached[0] < self._ttl:
                return cached[1]
        with self._session() as session:
            site = session.site(devices=True)
        self._peer_pass = (self._clock(), site)
        return site

    def _check_browse(self, session: Session) -> None:
        """Ask once per run whether the login may browse, warn once if not."""
        if self._browse_checked:
            return
        self._browse_checked = True
        grants = session.browse_grants()
        if not grants:
            # the host can't say, the first browse finds out per datastore
            return
        denied = sorted(name for name, ok in grants.items() if not ok)
        if not denied:
            return
        self._browse_skip = frozenset(denied)
        if len(denied) == len(grants):
            self._browse_off = True
            log.warning(
                "%s: %s has no %s, datastore gc is off for this run — grant it to the "
                "clont role for the file list, snapshots still work",
                self.alias,
                self._config.username,
                BROWSE_GRANT,
            )
        else:
            log.warning(
                "%s: no %s on %s, those datastores are not browsed this run",
                self.alias,
                BROWSE_GRANT,
                ", ".join(denied),
            )

    def _skip_browse(self, denied: list[str], site: SiteInventory) -> None:
        if not denied:
            return
        self._browse_skip = self._browse_skip | frozenset(denied)
        names = {ds.name for ds in site.datastores}
        if names and names <= self._browse_skip:
            self._browse_off = True

    def attach_guest(self, name: str, reader: Callable[[], GuestStorage]) -> None:
        """Register a guest platform that holds space on this site's datastores.

        Wired by `bootstrap` for every kubernetes cluster this site prices. The site cannot
        see which blocks on an array are a cluster's volumes — the cluster can, and the
        storage gap is wrong by that much until it says so.
        """
        self._guests.append((name, reader))

    def guest_storage(self) -> list[GuestStorage]:
        """What every attached guest says it holds here, failures left out.

        One unreachable cluster must not cost the site its whole recommendation pass, so a
        reader that raises is dropped with a warning: the gap then simply stays as large as
        it was before, which is the number clont reported for months.
        """
        out: list[GuestStorage] = []
        unread = []
        for name, reader in self._guests:
            try:
                out.append(reader())
            except Exception as exc:  # noqa: BLE001 - one guest is not the site
                log.warning("%s: guest %s not reconciled: %s", self.alias, name, exc)
                unread.append(name)
        self.guests_unread = tuple(unread)
        return out

    def attach_peer(self, alias: str, reader: Callable[[], SiteInventory]) -> None:
        """Register another site clont reads. wired by `bootstrap` for every pair.

        a vcenter only names its own hosts as a datastore's mounts, so an array two
        vcenters share looks private from either side. the peer's vms are what keep its
        files live for datastore gc here
        """
        self._peers.append((alias, reader))

    def peer_sites(self) -> list[tuple[str, SiteInventory | None]]:
        """every peer's last pass, none for one whose read failed"""
        out: list[tuple[str, SiteInventory | None]] = []
        for alias, reader in self._peers:
            try:
                out.append((alias, reader()))
            except Exception as exc:  # noqa: BLE001 - one peer is not the site
                log.warning(
                    "%s: peer site %s not read, gc doubts its files: %s", self.alias, alias, exc
                )
                out.append((alias, None))
        return out

    def regions(self) -> list[str]:
        """The pools. `region` is the protocol's word for "where", and here that is a cluster."""
        return [pool.key for pool in self.inventory().pools]

    def client(self, service: str, region: str | None = None) -> Any:
        """A fresh, *unconnected* backend session. The caller owns it — use `with`."""
        if service != INVENTORY:
            raise ConfigError(f"on-prem has no {service!r} client, only {INVENTORY!r}")
        return self._session()

    def preflight(self) -> list[str]:
        """What the read-only account still cannot see (empty == it has what clont needs)."""
        try:
            with self._session() as session:
                site = session.site(usage_window_days=self._config.usage_window_days)
                self._last = (self._clock(), site)
                if self._config.browse and site.pools:
                    self._check_browse(session)
        except ConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 - pyvmomi faults are only importable with the extra
            if "NoPermission" not in type(exc).__name__:
                raise
            return [f"{self._config.username}: {self._role_hint()}"]
        if not site.pools:
            # the login worked and nothing came back, so the role is granted on some child
            # object instead of the root folder — propagating it is the fix
            if self._config.kind == "proxmox":
                return [f"{self._config.username}: no node is visible, {self._role_hint()}"]
            return [f"{self._config.username}: no cluster or host is visible"]
        if self._browse_skip:
            # optional, gc only. the rest of the pass is whole without it
            return [
                f"{self._config.username}: {BROWSE_GRANT} (optional, datastore gc) on "
                + ", ".join(sorted(self._browse_skip))
            ]
        return []

    def _role_hint(self) -> str:
        if self._config.pdm:
            return f"the {PDM_ROLE} role on /resource (propagate), for the user and its token"
        if self._config.kind == "proxmox":
            # a token made with --privsep 1 holds none of its user's grants
            return f"the {PROXMOX_ROLE} role on / (propagate), or a token with --privsep 0"
        return "the Read-Only role on the vcenter root"

    def _session(self) -> Session:
        if self._config.kind == "proxmox":
            kind = PdmRemote if self._config.pdm else ProxmoxInventory
            extra = {"remote": self.remote} if self._config.pdm else {}
            return kind(
                self._config.endpoint,
                self._config.username,
                self._config.secret(),
                port=self._config.port,
                verify_ssl=self._config.verify_ssl,
                ca_bundle=self._config.ca_bundle,
                tag_keys=self._config.tag_keys,
                reports=self._reports,
                report_max_age=REPORT_MAX_AGE_SECONDS,
                seen=self._seen,
                shares=self._shares,
                **extra,
            )
        if self._config.kind != "vsphere":
            raise ConfigError(f"unsupported on-prem inventory kind {self._config.kind!r}")
        return VsphereInventory(
            self._config.endpoint,
            self._config.username,
            # read at use time, never stored on the provider: one less copy to leak
            self._config.secret(),
            port=self._config.port,
            verify_ssl=self._config.verify_ssl,
            ca_bundle=self._config.ca_bundle,
        )
