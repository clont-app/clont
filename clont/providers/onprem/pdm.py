"""proxmox datacenter manager as the source: one read-only pdm token reads every pve
cluster pdm has as a remote, and each remote is a site of its own (`<site>/<remote>`).
vmid 100 is in every cluster, so two clusters never share one site.

pdm passes most of a cluster's read api through under `/pve/remotes/<remote>/`, and
`PdmRemote` is the proxmox pass with its paths moved there. what is different:

- the rrd is pdm's own, collected off each remote since it was added, so the history
  starts then (and outlives what pve keeps, pdm has a year and a decade too). a row's
  `time` is its slot's start and the slot still open is in the list, pve stamps the end
  and answers finished slots only: rows move one step on and the open one goes. the
  fields are renamed (`cpu-current`, `mem-used`, `net-in`), they get pve's names back
- a guest's config, snapshots and pending changes take the node as a parameter, the
  config `state=pending`, which is what pve answers by default. a snapshot's config too:
  `active` is pve's `current=1`, and pve refuses that next to `snapshot`
- a flag is a json `true` where pve says `1` (a storage's `active` and `shared`, a
  guest's `template`), they go back to numbers
- the guest list is pdm's own, a guest's tags a json list, and no tag field when it has
  none. they go back to pve's `a;b`, an untagged guest takes its config's
- not passed through: the storage config, a storage's volume list, the node report, the
  replication jobs, ceph pools, the running tasks, the permission check. so a thin disk
  bills its size, a shared storage has no backing id, and no leftover volume is judged.
  a config's `unusedN` still is

clont's calls are gets with a pdm api token, `ResourceAuditor` on `/resource`. pdm reads
each remote with the token it was given when the remote was added, clont never sees it
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import replace
from itertools import pairwise
from typing import Any

from clont.core.errors import ConfigError
from clont.core.logging import get_logger
from clont.providers.onprem.inventory import Datastore, GuestVolumes, Vm
from clont.providers.onprem.proxmox import NoPermission, ProxmoxError, ProxmoxInventory, _rows, _text

log = get_logger("clont.providers.onprem.pdm")

DEFAULT_PORT = 8443
# pdm's read-only role on its resource tree, for the user and its token
ROLE = "ResourceAuditor"
REMOTES = "/pve/remotes"
NOT_THROUGH_PDM = (
    "proxmox datacenter manager doesn't pass a storage's volume list or a node report "
    "through, so nothing on it is judged"
)

# pdm's rrd field -> pve's
GUEST_FIELDS = {
    "cpu-current": "cpu",
    "cpu-max": "maxcpu",
    "mem-used": "mem",
    "mem-total": "maxmem",
    "disk-used": "disk",
    "disk-total": "maxdisk",
    "disk-read": "diskread",
    "disk-write": "diskwrite",
    "net-in": "netin",
    "net-out": "netout",
}
NODE_FIELDS = {
    "cpu-current": "cpu",
    "cpu-max": "maxcpu",
    "cpu-iowait": "iowait",
    "cpu-avg1": "loadavg",
    "mem-used": "memused",
    "mem-total": "memtotal",
    "disk-used": "rootused",
    "disk-total": "roottotal",
    "swap-used": "swapused",
    "swap-total": "swaptotal",
    "net-in": "netin",
    "net-out": "netout",
}

_NODE = re.compile(r"^/nodes/([^/]+)/(status|subscription|storage|rrddata)$")
_GUEST = re.compile(r"^/nodes/([^/]+)/(qemu|lxc)/(\d+)/(config|snapshot|pending|rrddata)$")
_SNAPSHOT = re.compile(r"^/nodes/([^/]+)/(qemu|lxc)/(\d+)/snapshot/([^/]+)/config$")


class NotThroughPdm(ProxmoxError):
    """a pve read pdm has no path for, nothing went over the wire"""


def pve_flags(value: Any) -> Any:
    """pve's 1 and 0 for every json true and false, all the way down"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, list):
        return [pve_flags(v) for v in value]
    if isinstance(value, dict):
        return {k: pve_flags(v) for k, v in value.items()}
    return value


def pve_tags(rows: Any) -> Any:
    """pdm's guest rows with pve's `a;b` for the list pdm gives as tags"""
    if not isinstance(rows, list):
        return rows
    return [
        {**r, "tags": ";".join(str(t) for t in r["tags"])}
        if isinstance(r, dict) and isinstance(r.get("tags"), list) else r
        for r in rows
    ]


def pve_rows(rows: object, names: dict[str, str], now: float) -> list[dict]:
    """pdm's rrd rows the way pve hands them out: pve's field names, stamped with the end
    of their slot, finished slots only. under two rows there is no step to move by"""
    kept = sorted(
        (r for r in (rows if isinstance(rows, list) else ())
         if isinstance(r, dict) and isinstance(r.get("time"), int | float)),
        key=lambda r: r["time"],
    )
    gaps = sorted(b["time"] - a["time"] for a, b in pairwise(kept) if b["time"] > a["time"])
    if not gaps:
        return []
    step = gaps[len(gaps) // 2]
    out = []
    for row in kept:
        end = row["time"] + step
        if end > now:
            # still being written
            continue
        moved = {names.get(k, k): v for k, v in row.items() if k != "time"}
        moved["time"] = end
        out.append(moved)
    return out


class PdmRemote(ProxmoxInventory):
    """one pve remote of a proxmox datacenter manager, read the way a cluster is"""

    own_ca = (
        "pdm signs its own: copy /etc/proxmox-datacenter-manager/auth/api.pem off it and name "
        "the copy in ca_bundle"
    )

    def __init__(
        self,
        endpoint: str,
        user: str,
        password: str,
        *,
        remote: str,
        port: int = DEFAULT_PORT,
        clock: Callable[[], float] = time.time,
        **kwargs: Any,
    ) -> None:
        super().__init__(endpoint, user, password, port=port, **kwargs)
        self.remote = remote
        self._clock = clock

    def _role_hint(self) -> str:
        return f"it needs the read-only {ROLE} role on /resource, the user and the token both"

    def _login(self) -> dict[str, str]:
        # pdm hands a password login its ticket in an http-only cookie, a token is simpler
        if not self.token:
            raise ConfigError(
                f"{self.endpoint}: through pdm clont reads with an api token, not {self._user}"
            )
        return {"Authorization": f"PDMAPIToken={self._user}:{self._password}"}

    def remotes(self) -> list[str]:
        """the pve remotes pdm has"""
        if not self._headers:
            self._ssl = self._ssl_context()
            self._headers = self._login()
        try:
            found = _rows(self.get(REMOTES))
        except NoPermission as exc:
            raise NoPermission(f"{exc}. {self._role_hint()}") from None
        return sorted({_text(r.get("remote")) for r in found} - {""})

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, object] | None = None,
        form: dict[str, str] | None = None,
    ) -> Any:
        if method != "GET" or form is not None:
            raise NotThroughPdm(f"{method} {path}: clont only reads through pdm")
        found = self._through(path, dict(params or {}))
        if found is None:
            raise NotThroughPdm(f"{path} isn't passed through pdm")
        where, query, names = found
        data = pve_flags(super()._call("GET", where, params=query))
        if path == "/cluster/resources":
            data = pve_tags(data)
        return data if names is None else pve_rows(data, names, self._clock())

    def _through(
        self, path: str, params: dict[str, object]
    ) -> tuple[str, dict[str, object], dict[str, str] | None] | None:
        """pdm's path and parameters for a pve read, and the rrd fields to rename. none
        when pdm has no such read"""
        if path.startswith(REMOTES):
            return path, params, None
        base = f"{REMOTES}/{self.remote}"
        if path == "/cluster/status":
            return f"{base}/cluster-status", params, None
        if path == "/nodes":
            return f"{base}/nodes", params, None
        if path == "/cluster/resources" and params.get("type") == "vm":
            return f"{base}/resources", {"kind": "vm"}, None
        if found := _NODE.match(path):
            return f"{base}{path}", params, NODE_FIELDS if found[2] == "rrddata" else None
        if found := _GUEST.match(path):
            node, kind, vmid, what = found.groups()
            if what == "rrddata":
                return f"{base}/{kind}/{vmid}/rrddata", params, GUEST_FIELDS
            query = {**params, "node": node}
            if what == "config":
                query["state"] = "pending"
            return f"{base}/{kind}/{vmid}/{what}", query, None
        if found := _SNAPSHOT.match(path):
            node, kind, vmid, name = found.groups()
            query = {"node": node, "snapshot": name, "state": "pending"}
            return f"{base}/{kind}/{vmid}/config", query, None
        return None

    def _try(self, path: str, /, **params: object) -> Any:
        if self._through(path, dict(params)) is None:
            log.debug("%s/%s: %s isn't passed through pdm", self.endpoint, self.remote, path)
            return None
        return super()._try(path, **params)

    def _busy(self, online: set[str]) -> set[str] | None:
        # pdm lists finished tasks only. a guest mid clone, move or backup is locked, and
        # that blinds it all the same
        return set()

    def _sees_all_guests(self) -> bool:
        # no permission check through pdm, and no leftover is judged here to need one
        return True

    def hidden_guests(self, vmids: set[str]) -> set[str]:
        # ResourceAuditor on /resource sees every guest of a remote, docs ask for that
        return set()

    def _guest_volumes(
        self,
        vms: list[Vm],
        configs: dict[str, dict | None],
        datastores: dict[str, Datastore],
        listing: Any,
        online: set[str],
        replicas: dict[str, tuple[str, ...]] | None,
        taken: dict[str, dict[str, dict]] | None = None,
    ) -> GuestVolumes:
        """what every guest points at, its `unusedN` included. no storage is listed whole
        through pdm, so no volume gets a verdict"""
        found = super()._guest_volumes(
            vms, configs, datastores, listing, online, replicas or {}, taken
        )
        return replace(
            found, listed=frozenset(), unlisted=dict.fromkeys(sorted(datastores), NOT_THROUGH_PDM)
        )
