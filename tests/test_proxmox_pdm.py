"""proxmox datacenter manager as the source.

`FakePdm` stands in front of the demo cluster and answers the way pdm 1.2 does, every
shape checked against a live one: its own rrd (renamed fields, a row stamped with its
slot's start, the open slot listed), its own guest list (tags a json list, flags json
bools), `state` required on a config and `active` refused next to a snapshot, `node` a
parameter, and no path for what it doesn't pass through. a pass through it must read the cluster its own api does, minus that
"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from pydantic import ValidationError

from clont.agent import bootstrap
from clont.core.config import Config
from clont.core.errors import ConfigError
from clont.demo import proxmox as demo
from clont.finops.onprem.config import BackupConfig, InventoryConfig, OnPremSite
from clont.providers.k8s.config import KubernetesCluster
from clont.providers.onprem import provider as onprem_provider
from clont.providers.onprem.pdm import (
    GUEST_FIELDS,
    NODE_FIELDS,
    NOT_THROUGH_PDM,
    NotThroughPdm,
    PdmRemote,
    pve_flags,
    pve_rows,
)
from clont.providers.onprem.provider import OnPremProvider, pdm_remotes
from clont.providers.onprem.proxmox import NoPermission

REMOTE = "lab"
TOKEN = "clont@pdm!ro"
NOW = float(int(time.time()))
TO_PDM_GUEST = {pve: ours for ours, pve in GUEST_FIELDS.items()}
TO_PDM_NODE = {pve: ours for ours, pve in NODE_FIELDS.items()}
# what pve says as 1/0 and pdm as true/false
FLAGS = {"active", "enabled", "shared", "template", "quorate", "online", "local"}
_MISSING = object()


def _bools(value: Any) -> Any:
    if isinstance(value, list):
        return [_bools(v) for v in value]
    if isinstance(value, dict):
        return {
            k: (bool(v) if k in FLAGS and isinstance(v, int) else _bools(v))
            for k, v in value.items()
        }
    return value


def _pdm_rrd(rows: list[dict], names: dict[str, str]) -> list[dict]:
    """pve's rows as pdm keeps them: its names, its slot's start, and the open slot"""
    times = [r["time"] for r in rows]
    gaps = sorted(b - a for a, b in pairwise(times) if b > a)
    step = gaps[len(gaps) // 2]
    out = [
        {**{names.get(k, k): v for k, v in r.items() if k != "time"}, "time": r["time"] - step}
        for r in rows
    ]
    last = next(r for r in reversed(out) if len(r) > 1)
    out.append({**last, "time": out[-1]["time"] + step})
    return out


def _guest_row(row: dict, remote: str) -> dict:
    # pdm's PveGuestResource: its own id, a float maxcpu, tags a sorted list, none if empty
    tags = sorted(t for t in str(row.get("tags") or "").split(";") if t)
    return {**({"tags": tags} if tags else {}),
        "cpu": row.get("cpu", 0.0), "disk": row.get("disk", 0),
        "id": f"remote/{remote}/guest/{row['vmid']}", "maxcpu": float(row.get("maxcpu", 0)),
        "maxdisk": row.get("maxdisk", 0), "maxmem": row.get("maxmem", 0),
        "mem": row.get("mem", 0), "name": row.get("name", ""), "node": row["node"],
        "pool": row.get("pool", ""), "status": row["status"],
        "template": bool(row.get("template")), "type": row["type"],
        "uptime": row.get("uptime", 0), "vmid": row["vmid"],
    }


class FakePdm(PdmRemote):
    """the real reader, its one network call answered the way pdm answers it"""

    def __init__(
        self, *args: Any, data: dict[str, Any], remotes: tuple[str, ...] = (REMOTE,), **kwargs: Any
    ) -> None:
        kwargs.setdefault("clock", lambda: NOW)
        super().__init__(*args, **kwargs)
        self._data = data
        self._remotes = remotes
        self.missed: list[str] = []
        self.auth: list[str | None] = []

    def _fetch(self, request: urllib.request.Request) -> Any:
        self.auth.append(request.get_header("Authorization"))
        url = urllib.parse.urlsplit(request.full_url)
        path = url.path.removeprefix("/api2/json")
        found = self._answer(request.get_method(), path, dict(urllib.parse.parse_qsl(url.query)))
        if found is _MISSING:
            self.missed.append(f"{request.get_method()} {path}")
            raise urllib.error.HTTPError(request.full_url, 400, "not in the fake pdm", {}, None)
        return {"data": _bools(json.loads(json.dumps(found)))}

    def _node_of(self, vmid: str) -> str:
        return next(r["node"] for r in self._data["/cluster/resources"] if str(r["vmid"]) == vmid)

    def _answer(self, method: str, path: str, query: dict[str, str]) -> Any:
        if method != "GET":
            return _MISSING
        if path == "/pve/remotes":
            return [{"remote": r} for r in self._remotes]
        at = re.match(r"^/pve/remotes/([^/]+)(/.*)$", path)
        if not at or at[1] not in self._remotes:
            return _MISSING
        rest, data = at[2], self._data
        if rest == "/cluster-status":
            return data["/cluster/status"]
        if rest == "/nodes":
            return data["/nodes"]
        if rest == "/resources" and query.get("kind") == "vm":
            return [_guest_row(r, at[1]) for r in data["/cluster/resources"]
                    if r.get("type") in ("qemu", "lxc")]
        if found := re.match(r"^/nodes/([^/]+)/(status|subscription|storage|rrddata)$", rest):
            pve = data.get(f"/nodes/{found[1]}/{found[2]}", _MISSING)
            if found[2] == "rrddata" and pve is not _MISSING:
                return _pdm_rrd(pve, TO_PDM_NODE)
            return pve
        if found := re.match(r"^/(qemu|lxc)/(\d+)/(config|snapshot|pending|rrddata)$", rest):
            kind, vmid, what = found.groups()
            if what == "rrddata":
                # no node parameter, pdm finds it
                return _pdm_rrd(data[f"/nodes/{self._node_of(vmid)}/{kind}/{vmid}/rrddata"],
                                TO_PDM_GUEST)
            node = query.get("node") or self._node_of(vmid)
            base = f"/nodes/{node}/{kind}/{vmid}"
            if what == "config":
                if "state" not in query:
                    # pdm 1.2: "'state': parameter is missing and it is not optional"
                    return _MISSING
                snap = query.get("snapshot")
                if snap and query["state"] == "active":
                    # pdm 1.2 asks pve for current=1: "cannot use 'snapshot' parameter with
                    # 'current'"
                    return _MISSING
                return data.get(f"{base}/snapshot/{snap}/config" if snap else f"{base}/config",
                                _MISSING)
            return data.get(f"{base}/{what}", _MISSING)
        return _MISSING


def _direct(data: dict[str, Any]) -> demo.DemoSession:
    session = demo.DemoSession("pve.demo.invalid", demo.TOKEN, "x", data=data)
    session.connect()
    return session


def _via(data: dict[str, Any], **kwargs: Any) -> FakePdm:
    session = FakePdm("pdm.demo.invalid", TOKEN, "secret", remote=REMOTE, data=data, **kwargs)
    session.connect()
    return session


@pytest.fixture(scope="module")
def data() -> dict[str, Any]:
    return demo.api(NOW)


# --- the rrd ---


def test_pdm_rows_get_pves_names_and_the_end_of_their_slot():
    rows = [
        {"time": 0, "cpu-current": 0.5, "cpu-max": 2.0, "mem-used": 10.0, "mem-total": 20.0},
        {"time": 60, "cpu-max": 2.0, "mem-total": 20.0, "uptime": 0.0},
        {"time": 120},
        # open: started 30 s ago
        {"time": 180, "cpu-current": 0.9, "cpu-max": 2.0},
    ]
    out = pve_rows(rows, GUEST_FIELDS, now=210)
    assert [r["time"] for r in out] == [60, 120, 180]
    assert out[0] == {"time": 60, "cpu": 0.5, "maxcpu": 2.0, "mem": 10.0, "maxmem": 20.0}
    # a stopped guest's slot: sizes, no cpu
    assert "cpu" not in out[1] and out[1]["maxcpu"] == 2.0
    assert out[2] == {"time": 180}


def test_a_slot_that_just_closed_is_kept_and_order_does_not_matter():
    rows = [{"time": 60, "cpu-current": 0.2}, {"time": 0, "cpu-current": 0.1}]
    assert [r["time"] for r in pve_rows(rows, GUEST_FIELDS, now=120)] == [60, 120]


def test_under_two_rows_there_is_no_step_to_trust():
    assert pve_rows([{"time": 0, "cpu-current": 1.0}], GUEST_FIELDS, now=10**9) == []
    assert pve_rows(None, GUEST_FIELDS, now=1) == []
    assert pve_rows([{"time": "x"}, {}], NODE_FIELDS, now=1) == []


def test_node_rows_get_pves_node_names():
    rows = [{"time": 0, "mem-used": 1.0, "mem-total": 2.0, "net-in": 3.0, "cpu-avg1": 0.5},
            {"time": 60}]
    out = pve_rows(rows, NODE_FIELDS, now=10**6)
    assert out[0] == {"time": 60, "memused": 1.0, "memtotal": 2.0, "netin": 3.0, "loadavg": 0.5}


def test_json_flags_become_pves_numbers():
    assert pve_flags({"a": True, "b": [False, {"c": True}], "d": 1.5, "e": "x"}) == {
        "a": 1, "b": [0, {"c": 1}], "d": 1.5, "e": "x"
    }


# --- a pass through pdm is the cluster's own ---


def test_a_pass_through_pdm_reads_what_the_cluster_api_does(data):
    direct, via = _direct(data), _via(data)
    want = direct.site(usage_window_days=14)
    got = via.site(usage_window_days=14)

    assert via.instance_uuid == direct.instance_uuid
    assert [(p.name, p.kind) for p in got.pools] == [(p.name, p.kind) for p in want.pools]
    assert [p.hosts for p in got.pools] == [p.hosts for p in want.pools]
    assert any(h.subscription for p in got.pools for h in p.hosts)

    def guest(vm):
        return (vm.uid, vm.name, vm.host, vm.powered_on, vm.template, vm.vcpu, vm.ram_gib,
                vm.disk_gib, vm.tags, vm.pool, vm.bios_uuid, vm.created, vm.cpu_limit,
                vm.cpu_unbounded, vm.datastores,
                tuple((s.name, s.created) for s in vm.snapshots))

    assert [guest(vm) for vm in got.vms()] == [guest(vm) for vm in want.vms()]
    assert any(vm.template for vm in got.vms())
    assert any(vm.tags for vm in got.vms())
    # the measured window is the same rrd, moved back where pve has it
    assert got.usage and got.usage == want.usage

    stores = {ds.uid: ds for ds in want.datastores}
    assert {ds.uid for ds in got.datastores} == set(stores)
    for ds in got.datastores:
        assert (ds.capacity_gib, ds.free_gib, ds.kind, ds.mount_hosts) == (
            stores[ds.uid].capacity_gib, stores[ds.uid].free_gib, stores[ds.uid].kind,
            stores[ds.uid].mount_hosts,
        )
        # no storage config through pdm, so no backing id and no ceph copies
        assert ds.url is None and ds.copies is None


def test_through_pdm_a_thin_disk_bills_its_size(data):
    want = {vm.uid: vm for vm in _direct(data).site().vms()}
    got = _via(data).site().vms()
    # the node report says what a thin disk holds, and pdm doesn't pass it through
    assert any(want[vm.uid].committed_gib < vm.disk_gib for vm in got)
    assert all(vm.committed_gib == vm.disk_gib for vm in got if vm.datastores)


def test_the_past_days_and_their_traffic_are_the_clusters_own(data):
    direct, via = _direct(data), _via(data)
    want_site, got_site = direct.site(), via.site()
    today = datetime.fromtimestamp(NOW, UTC).date()
    days = [today - timedelta(days=n) for n in range(1, 8)]
    want = direct.history(want_site, days)
    got = via.history(got_site, days)
    assert got.traffic and got.traffic == want.traffic
    assert sorted(got.days) == sorted(want.days)
    assert got.unreached == want.unreached and got.unread == want.unread
    for day, site in got.days.items():
        mine = [(vm.uid, vm.powered_on, vm.vcpu, vm.ram_gib) for vm in site.vms()]
        assert mine == [(vm.uid, vm.powered_on, vm.vcpu, vm.ram_gib) for vm in want.days[day].vms()]


def test_every_call_is_a_get_under_the_remote_and_none_is_refused(data):
    via = _via(data)
    via.site(usage_window_days=14, browse=True)
    via.history(via.site(), [datetime.fromtimestamp(NOW, UTC).date() - timedelta(days=1)])
    assert via.missed == []
    assert via.calls
    assert {method for method, _ in via.calls} == {"GET"}
    assert all(path.startswith(f"/pve/remotes/{REMOTE}/") for _, path in via.calls)
    # what pdm has no path for never goes over the wire
    assert not [p for _, p in via.calls if re.search(r"/content$|/report$|/permissions|/ceph/", p)]
    assert set(via.auth) == {f"PDMAPIToken={TOKEN}:secret"}


def test_a_login_with_no_role_is_told_pdms_own(data, monkeypatch):
    via = _via(data)

    def refuse(request):
        raise urllib.error.HTTPError(request.full_url, 403, "permission check failed", {}, None)

    monkeypatch.setattr(via, "_fetch", refuse)
    # the list of remotes is asked for first, before any of them is opened
    for ask in (via.connect, via.remotes):
        with pytest.raises(NoPermission, match="ResourceAuditor role on /resource"):
            ask()


def test_what_the_login_may_do_isnt_asked_through_pdm(data):
    via = _via(data)
    via.site()
    before = list(via.calls)
    assert via.write_grants() is None
    assert via.calls == before


def test_no_leftover_is_judged_through_pdm_but_an_unused_disk_still_is(data):
    want = _direct(data).site(browse=True).volumes
    got = _via(data).site(browse=True).volumes
    assert want.listed and got.listed == frozenset()
    assert got.volumes == ()
    assert set(got.unlisted) == {ds for ds in want.unlisted} | set(want.listed)
    assert set(got.unlisted.values()) == {NOT_THROUGH_PDM}
    assert got.unused and got.unused == want.unused


def test_a_snapshot_leaves_a_guest_s_unused_disk_seen_through_pdm(data):
    # the lab's old-build: a snapshot and a detached disk on one guest. a snapshot config
    # pdm refuses makes the guest blind, and its unused disk goes unsaid
    both = json.loads(json.dumps(data))
    both["/nodes/pve-a/qemu/110/config"]["unused0"] = "local-lvm:vm-110-disk-9"
    want = _direct(both).site(browse=True).volumes
    got = _via(both).site(browse=True).volumes
    assert "qemu/110" in want.unused
    assert got.unused == want.unused
    assert "110" not in got.blind


def test_a_snapshot_config_is_read_through_pdm(data):
    got = {vm.uid: vm for vm in _via(data).site(browse=True).vms()}
    snapped = [vm for vm in got.values() if vm.snapshots]
    assert snapped
    # its ram state is known off the snapshot's config, its size isn't without the report
    states = [s for vm in snapped for s in vm.snapshots if s.ram_state]
    assert states and all(s.state_gib is None and s.state_storage for s in states)


# --- the login ---


def test_a_password_login_is_refused_through_pdm(data):
    session = FakePdm("pdm.invalid", "clont@pdm", "pw", remote=REMOTE, data=data)
    with pytest.raises(ConfigError, match="api token"):
        session.connect()
    assert session.calls == []


def test_nothing_but_a_get_leaves_through_pdm(data):
    via = _via(data)
    with pytest.raises(NotThroughPdm):
        via._call("POST", "/access/ticket", form={"username": "x"})
    with pytest.raises(NotThroughPdm):
        via.get("/storage")
    assert all(method == "GET" for method, _ in via.calls)


def test_a_remote_pdm_does_not_have_fails_the_login(data):
    session = FakePdm("pdm.invalid", TOKEN, "s", remote="gone", data=data)
    with pytest.raises(Exception, match="400"):
        session.connect()


def test_remotes_are_what_pdm_lists(data):
    reader = FakePdm("pdm.invalid", TOKEN, "s", remote="", data=data, remotes=("b", "a"))
    assert reader.remotes() == ["a", "b"]
    assert reader.calls == [("GET", "/pve/remotes")]


# --- config ---


def _pdm(**kwargs: Any) -> InventoryConfig:
    return InventoryConfig(kind="proxmox", via="pdm", endpoint="pdm.invalid", username=TOKEN,
                           password="s", **kwargs)


def _site(inventory: InventoryConfig, **kwargs: Any) -> OnPremSite:
    return OnPremSite(inventory=inventory, rate_card=demo.CARD, **kwargs)


def _plain() -> InventoryConfig:
    return InventoryConfig(kind="proxmox", endpoint="pve", username="u@pve!t", password="s")


def test_pdm_listens_on_its_own_port():
    assert _pdm().port == 8443
    assert _pdm(port=443).port == 443
    assert _plain().port == 8006


def test_pdm_takes_a_proxmox_site_and_an_api_token():
    with pytest.raises(ValidationError, match="kind: proxmox"):
        InventoryConfig(via="pdm", endpoint="pdm", username=TOKEN, password="s")
    with pytest.raises(ValidationError, match="api token"):
        InventoryConfig(kind="proxmox", via="pdm", endpoint="pdm", username="clont@pdm",
                        password="s")
    with pytest.raises(ValidationError, match="only a site read through pdm"):
        InventoryConfig(kind="proxmox", endpoint="pve", username="u@pve!t", password="s",
                        remotes=["a"])


def test_a_backup_server_on_a_pdm_site_names_its_one_cluster():
    backup = BackupConfig(endpoint="pbs", username="clont@pbs!ro", password="s")
    with pytest.raises(ValidationError, match="name the one cluster"):
        _site(_pdm(), backup=backup)
    with pytest.raises(ValidationError, match="name the one cluster"):
        _site(_pdm(remotes=["a", "b"]), backup=backup)
    assert _site(_pdm(remotes=["a"]), backup=backup).backup is not None


def test_a_kubernetes_cluster_is_priced_by_one_pdm_remote(tmp_path, monkeypatch):
    # nothing but what this test hands over
    (tmp_path / "clont.yaml").write_text("{}\n")
    monkeypatch.setenv("CLONT_CONFIG", str(tmp_path / "clont.yaml"))
    sites = {"dc": _site(_pdm()), "pin": _site(_pdm(remotes=["a"]))}
    config = Config(onprem=sites, kubernetes={"k": KubernetesCluster(priced_by="dc/lab")})
    assert config.kubernetes["k"].priced_by == "dc/lab"
    Config(onprem=sites, kubernetes={"k": KubernetesCluster(priced_by="pin/a")})
    for wrong in ("pin/b", "dc/", "nope/lab"):
        with pytest.raises(ValidationError, match="names no provider"):
            Config(onprem=sites, kubernetes={"k": KubernetesCluster(priced_by=wrong)})
    direct = {"dc": _site(_plain())}
    with pytest.raises(ValidationError, match="names no provider"):
        Config(onprem=direct, kubernetes={"k": KubernetesCluster(priced_by="dc/lab")})


# --- the provider and bootstrap ---


def test_a_pdm_provider_is_one_remote():
    site = _site(_pdm())
    with pytest.raises(ConfigError, match="one remote"):
        OnPremProvider("dc", site)
    provider = OnPremProvider("dc/lab", site, remote="lab")
    session = provider._session()
    assert isinstance(session, PdmRemote)
    assert (session.remote, session.endpoint, session.port) == ("lab", "pdm.invalid", 8443)
    assert "ResourceAuditor" in provider._role_hint()


def test_pdm_remotes_keeps_the_ones_the_site_names(monkeypatch, caplog):
    monkeypatch.setattr(PdmRemote, "remotes", lambda self: ["a", "b", "c"])
    assert pdm_remotes(_pdm()) == ["a", "b", "c"]
    with caplog.at_level(logging.WARNING):
        assert pdm_remotes(_pdm(remotes=["c", "x", "a"])) == ["c", "a"]
    assert "no pve remote x" in caplog.text


@dataclass
class _Made:
    alias: str
    remote: str | None
    fail: bool = False

    def authenticate(self) -> None:
        if self.fail:
            raise ConfigError("down")


def test_bootstrap_makes_a_site_of_every_remote(monkeypatch):
    made: list[_Made] = []

    def provider(alias: str, site: OnPremSite, *, remote: str | None = None) -> _Made:
        made.append(_Made(alias, remote, fail=remote == "bad"))
        return made[-1]

    monkeypatch.setattr(bootstrap, "OnPremProvider", provider)
    monkeypatch.setattr(bootstrap, "pdm_remotes", lambda config: ["lab", "bad", "pve-4"])
    sites = {"dc": _site(_pdm()), "plain": _site(_plain())}
    up = bootstrap._onprem_providers(sites)
    assert [(p.alias, p.remote) for p in up] == [
        ("dc/lab", "lab"), ("dc/pve-4", "pve-4"), ("plain", None)
    ]
    assert [p.alias for p in made] == ["dc/lab", "dc/bad", "dc/pve-4", "plain"]


def test_a_pdm_that_does_not_answer_is_a_site_down(monkeypatch, caplog):
    def fails(config: InventoryConfig) -> list[str]:
        raise ConfigError("login refused")

    monkeypatch.setattr(bootstrap, "pdm_remotes", fails)
    with caplog.at_level(logging.WARNING):
        assert bootstrap._onprem_providers({"dc": _site(_pdm())}) == []
    assert "pdm not read" in caplog.text
    monkeypatch.setattr(bootstrap, "pdm_remotes", lambda config: [])
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert bootstrap._onprem_providers({"dc": _site(_pdm())}) == []
    assert "no pve remote" in caplog.text


def test_the_provider_module_reads_pdm_with_the_pdm_reader():
    assert onprem_provider.PdmRemote is PdmRemote


def test_a_volume_group_keeps_its_size_through_pdm(data):
    # pdm passes no storage config on, so which group the thin pools are in isn't known
    more = copy.deepcopy(data)
    row = {"storage": "san", "type": "lvm", "content": "images", "shared": 1, "active": 1,
           "enabled": 1, "total": 20000 * 1024**3, "used": 9000 * 1024**3,
           "avail": 11000 * 1024**3}
    for path in [p for p in more if re.fullmatch(r"/nodes/[^/]+/storage", p)]:
        more[path].append(dict(row))
        more[f"{path}/san/content"] = []
    more["/storage"].append({"storage": "san", "type": "lvm", "vgname": "vg-san", "shared": 1})
    for session in (_direct(more), _via(more)):
        san = next(ds for ds in session.site().datastores if ds.uid == "storage/san")
        assert (san.capacity_gib, san.free_gib) == (20000, 11000)
