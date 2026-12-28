"""proxmox backup server: what each guest keeps there, its share of the box, and the groups
whose guest is gone.

the reader is fed canned pbs 4 replies, the field names as a DatastoreAudit token sees
them on a live pbs 4.2. the split is by logical size, the one a dedup store has
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from clont.core.errors import ConfigError
from clont.core.models import Period
from clont.demo import proxmox as demo
from clont.finops.base import FinOpsTuning
from clont.finops.onprem import backups
from clont.finops.onprem.config import BackupConfig, InventoryConfig, OnPremSite
from clont.finops.onprem.costs import OnPremCostCollector
from clont.finops.onprem.waste import (
    ORPHAN_BACKUP,
    OnPremWasteCollector,
    orphan_backup_finding,
)
from clont.providers.onprem.inventory import Vm
from clont.providers.onprem.provider import OnPremProvider
from clont.providers.onprem.pbs import (
    BackupGroup,
    BackupSite,
    BackupSnapshot,
    BackupStore,
    PbsReader,
)

GIB = 1024**3
NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)
SECRET = "00000000-1111-2222-3333-444444444444"


def snap(days: float, gib: float, comment: str = "", *, protected: bool = False):
    return BackupSnapshot(NOW - timedelta(days=days), int(gib * GIB), protected, comment)


def group(kind: str, gid: str, *snaps: BackupSnapshot, store="main", ns=""):
    return BackupGroup(store, ns, kind, gid, tuple(sorted(snaps, key=lambda s: s.time)))


def store(*groups: BackupGroup, name="main", total=1000, used=400):
    return BackupStore(name, Decimal(total), Decimal(used), Decimal(total - used), groups)


def vm(vmid: int, name: str, *, kind="qemu", created: datetime | None = None) -> Vm:
    return Vm(uid=f"{kind}/{vmid}", name=name, host="pve-1", powered_on=True, template=False,
              vcpu=2, ram_gib=Decimal(2), disk_gib=Decimal(10), committed_gib=Decimal(10),
              created=created)


# --- the reader ----------------------------------------------------------------------


def pbs_row(kind, gid, when, size, **extra):
    return {"backup-type": kind, "backup-id": gid, "backup-time": int(when.timestamp()),
            "size": size, "owner": "pve@pbs!pve", "protected": False,
            "files": [{"filename": "index.json.blob", "size": 380, "crypt-mode": "none"}]} | extra


def pbs_api():
    t = NOW - timedelta(days=1)
    return {
        "/admin/datastore": [{"store": "main", "backend-type": "filesystem", "comment": None,
                              "mount-status": "nonremovable"},
                             {"store": "offsite", "backend-type": "filesystem"}],
        "/status/datastore-usage": [{"store": "main", "total": 1000 * GIB, "used": 400 * GIB,
                                     "avail": 600 * GIB, "history": [None] * 4,
                                     "estimated-full-date": int((NOW + timedelta(days=90))
                                                                .timestamp())}],
        "/admin/datastore/main/status": {"total": 1000 * GIB, "used": 400 * GIB,
                                         "avail": 600 * GIB, "backend-type": "filesystem"},
        "/admin/datastore/main/namespace": [{"ns": ""}, {"ns": "lab-b"}],
        "/admin/datastore/main/snapshots": [
            pbs_row("vm", "100", t, 10 * GIB, comment="web"),
            pbs_row("vm", "100", t - timedelta(days=1), 10 * GIB, comment="web"),
            pbs_row("host", "pbs-etc", t, 3 * 1024**2),
            # no size yet: a running backup, its files still say what it holds
            {"backup-type": "ct", "backup-id": "200", "backup-time": int(t.timestamp()),
             "files": [{"filename": "root.pxar.didx", "size": GIB}]},
            {"backup-type": "vm", "backup-id": "", "backup-time": 1},
        ],
        "/admin/datastore/main/snapshots?ns=lab-b": [pbs_row("vm", "100", t, 4 * GIB)],
        "/admin/datastore/offsite/status": {"total": 500 * GIB, "used": 0, "avail": 500 * GIB},
        "/admin/datastore/offsite/namespace": [{"ns": ""}],
        "/admin/datastore/offsite/snapshots": [],
    }


class FakePbs:
    def __init__(self, data):
        self.data = data
        self.requests = []

    def __call__(self, request):
        url = urllib.parse.urlsplit(request.full_url)
        path = url.path.removeprefix("/api2/json")
        key = f"{path}?{url.query}" if url.query else path
        self.requests.append((request.get_method(), key, dict(request.header_items())))
        if request.get_method() == "POST" and path == "/access/ticket":
            form = urllib.parse.parse_qs(request.data.decode())
            if form["password"] != [SECRET]:
                raise urllib.error.HTTPError(request.full_url, 401, "no", {}, None)
            return {"data": {"ticket": "PBS:clont@pbs:ABC::sig", "CSRFPreventionToken": "c"}}
        if request.get_method() != "GET" or key not in self.data:
            raise urllib.error.HTTPError(request.full_url, 400, "bad request", {}, None)
        return {"data": json.loads(json.dumps(self.data[key]))}


def reader(data=None, user="clont@pbs!ro", **kwargs):
    fake = FakePbs(pbs_api() if data is None else data)
    out = PbsReader("pbs.lab", user, SECRET, verify_ssl=False, **kwargs)
    out._fetch = fake
    return out, fake


def test_the_reader_reads_every_store_and_namespace():
    pbs, _ = reader()
    with pbs:
        site = pbs.read()
    assert [s.name for s in site.stores] == ["main", "offsite"]
    main = site.stores[0]
    assert (main.total_gib, main.used_gib, main.avail_gib) == (1000, 400, 600)
    assert main.full_on == (NOW + timedelta(days=90)).date()
    keys = {g.key: g for g in main.groups}
    assert set(keys) == {"main/vm/100", "main/host/pbs-etc", "main/ct/200", "main/lab-b/vm/100"}
    web = keys["main/vm/100"]
    assert len(web.snapshots) == 2 and web.logical_gib() == 20
    assert web.newest.comment == "web" and web.guest_uid == "qemu/100"
    assert keys["main/ct/200"].guest_uid == "lxc/200"
    assert keys["main/ct/200"].logical_gib() == 1
    assert keys["main/host/pbs-etc"].guest_uid is None
    assert keys["main/lab-b/vm/100"].ns == "lab-b"
    assert site.stores[1].groups == () and site.blind == ()


def test_a_token_sends_its_header_and_only_ever_reads():
    pbs, fake = reader()
    with pbs:
        pbs.read()
    assert {m for m, _, _ in fake.requests} == {"GET"}
    # pbs joins the token id and secret with a colon
    auth = {h.get("Authorization") for _, _, h in fake.requests}
    assert auth == {f"PBSAPIToken=clont@pbs!ro:{SECRET}"}


def test_a_backup_login_that_could_delete_is_named_once(caplog):
    data = pbs_api()
    data["/access/permissions"] = {"/datastore/main": {"Datastore.Audit": True}}
    pbs, _ = reader(data)
    with pbs:
        assert pbs.write_grants() == []
    del data["/access/permissions"]
    pbs, _ = reader(data)
    with pbs:
        assert pbs.write_grants() is None

    data["/access/permissions"] = {"/datastore": {"Datastore.Audit": True, "Datastore.Prune": True}}
    config = demo.config()
    provider = OnPremProvider("lab", config)
    provider._pbs_reader = lambda _config: reader(data)[0]
    with caplog.at_level("WARNING"):
        assert provider.backups() is not None
        provider._backups = None
        provider.backups()
    said = [m for m in caplog.messages if "holds more" in m]
    assert said == [
        f"lab: {config.backup.username} holds more than clont needs: Datastore.Prune. "
        "clont only reads, the DatastoreAudit role is enough"
    ]


def test_a_user_logs_in_once_and_then_reads():
    pbs, fake = reader(user="clont@pbs")
    with pbs:
        pbs.read()
    methods = [(m, p) for m, p, _ in fake.requests]
    assert methods[0] == ("POST", "/access/ticket")
    assert {m for m, _ in methods[1:]} == {"GET"}
    assert all("PBSAuthCookie=" in h.get("Cookie", "") for _, _, h in fake.requests[1:])


def test_a_wrong_secret_is_a_config_error():
    fake = FakePbs({})
    pbs = PbsReader("pbs.lab", "clont@pbs", "wrong", verify_ssl=False)
    pbs._fetch = fake
    with pytest.raises(ConfigError, match="refused"):
        pbs.connect()


def test_a_store_it_cannot_read_is_blind_not_fatal():
    data = pbs_api()
    del data["/admin/datastore/offsite/status"]
    pbs, _ = reader(data)
    with pbs:
        site = pbs.read()
    assert [s.name for s in site.stores] == ["main"]
    assert site.blind == ("offsite",)


def test_a_store_it_cannot_list_keeps_its_size():
    # in maintenance: left out, the others would be billed for its part of the card
    data = pbs_api()
    del data["/admin/datastore/main/snapshots"]
    pbs, _ = reader(data)
    with pbs:
        site = pbs.read()
    assert [(s.name, s.total_gib, s.groups) for s in site.stores] == [
        ("main", 1000, ()), ("offsite", 500, ()),
    ]
    assert site.blind == ("main",)


@pytest.mark.parametrize("error", [
    TimeoutError("timed out"), urllib.error.URLError("no route to host"), ValueError("html"),
])
def test_a_list_that_never_comes_is_one_blind_store(error):
    pbs, fake = reader()

    def slow(request):
        if request.full_url.endswith("/offsite/snapshots"):
            raise error
        return fake(request)

    pbs._fetch = slow
    with pbs:
        site = pbs.read()
    assert [s.name for s in site.stores] == ["main", "offsite"] and site.blind == ("offsite",)
    assert site.stores[0].groups


def test_a_namespace_list_refused_is_said(caplog):
    # what sits in the other namespaces is then in nobody's share
    data = pbs_api()
    del data["/admin/datastore/main/namespace"]
    pbs, _ = reader(data)
    with caplog.at_level("WARNING"), pbs:
        pbs.read()
    assert "main" in caplog.text and "root namespace" in caplog.text


@pytest.mark.parametrize("error", [
    TimeoutError("timed out"), ValueError("html"),
    urllib.error.HTTPError("https://pbs.lab", 500, "internal error", {}, None),
])
def test_a_namespace_list_that_never_comes_is_a_blind_store(error):
    # read as the root namespace alone, the others' share would move onto its guests
    pbs, fake = reader()

    def slow(request):
        if request.full_url.endswith("/main/namespace"):
            raise error
        return fake(request)

    pbs._fetch = slow
    with pbs:
        site = pbs.read()
    assert site.blind == ("main",) and site.stores[0].total_gib > 0


def test_no_usage_or_namespace_list_still_reads():
    data = pbs_api()
    del data["/status/datastore-usage"]
    del data["/admin/datastore/main/namespace"]
    pbs, _ = reader(data)
    with pbs:
        main = pbs.read().stores[0]
    assert main.total_gib == 1000 and main.full_on is None
    assert {g.ns for g in main.groups} == {""}


def test_only_the_named_stores_and_a_missing_one_is_blind():
    pbs, fake = reader(datastores=["main", "gone"])
    with pbs:
        site = pbs.read()
    assert [s.name for s in site.stores] == ["main"]
    assert site.blind == ("gone",)
    assert not [p for _, p, _ in fake.requests if "offsite" in p]


# --- the split -----------------------------------------------------------------------


def test_the_card_splits_by_capacity_then_logical_size():
    site = BackupSite("pbs", (
        store(group("vm", "100", snap(1, 30)), group("vm", "101", snap(1, 10)),
              total=1000, used=500),
        store(name="cold", total=1000, used=0),
    ))
    a, b = backups.split(site, Decimal(400))
    assert a.monthly == b.monthly == 200
    assert a.used_monthly == 100 and a.free_monthly == 100
    assert a.groups == {"main/vm/100": Decimal(75), "main/vm/101": Decimal(25)}
    # nothing in it, all of it is free space
    assert b.used_monthly == 0 and b.free_monthly == 200 and b.groups == {}


def test_every_day_the_split_adds_up_to_the_card():
    site = BackupSite("pbs", (
        store(group("vm", "100", snap(1, 33), snap(8, 33)), group("ct", "7", snap(3, 1)),
              total=700, used=300),
        store(group("vm", "9", snap(2, 5)), name="b", total=300, used=290),
    ))
    for days in range(5):
        until = NOW - timedelta(days=days)
        parts = backups.split(site, Decimal("123.45"), until)
        total = sum(sum(p.groups.values()) + p.free_monthly for p in parts)
        assert abs(total - Decimal("123.45")) < Decimal("1e-20")


def test_a_past_day_counts_only_what_was_taken_by_then():
    g = group("vm", "100", snap(1, 10), snap(5, 10))
    site = BackupSite("pbs", (store(g, group("vm", "101", snap(5, 10))),))
    now_part = backups.split(site, Decimal(100))[0]
    then = backups.split(site, Decimal(100), NOW - timedelta(days=3))[0]
    assert now_part.groups["main/vm/100"] > then.groups["main/vm/100"]
    assert then.groups["main/vm/100"] == then.groups["main/vm/101"]
    # before any backup the store held nothing of theirs
    early = backups.split(site, Decimal(100), NOW - timedelta(days=9))[0]
    assert early.groups == {} and early.free_monthly == 100


def test_more_used_than_total_is_capped():
    site = BackupSite("pbs", (store(group("vm", "1", snap(1, 1)), total=10, used=50),))
    part = backups.split(site, Decimal(10))[0]
    assert part.used_monthly == 10 and part.free_monthly == 0


def test_no_store_no_split():
    assert backups.split(BackupSite("pbs"), Decimal(10)) == []


# --- gone guests ---------------------------------------------------------------------


def judge(site, vms=(), peers=(), namespaces=(), min_days=7):
    return backups.gone(site, {v.uid: v for v in vms}, set(peers), list(namespaces), NOW,
                        min_days)


def test_a_group_with_no_guest_anywhere_is_gone_once_old_enough():
    site = BackupSite("pbs", (store(
        group("vm", "150", snap(30, 50, "app-old"), snap(40, 50, "app-old")),
        group("vm", "151", snap(2, 50)),          # too fresh, maybe a migration
        group("vm", "100", snap(30, 5, "web")),   # still here
        group("ct", "160", snap(30, 1)),          # at a peer site
        group("host", "pbs-etc", snap(60, 1)),    # not a guest at all
    ),))
    found = judge(site, vms=[vm(100, "web")], peers=["lxc/160"])
    assert [(g.group.key, g.age_days, g.reused_by) for g in found] == [("main/vm/150", 30, None)]
    assert [g.group.key for g in judge(site, min_days=0)] == [
        "main/vm/150", "main/vm/151", "main/vm/100", "main/ct/160",
    ]


def test_a_vmid_handed_to_a_newer_guest_is_gone():
    site = BackupSite("pbs", (store(group("vm", "100", snap(20, 5, "old-app"))),))
    newer = vm(100, "new-app", created=NOW - timedelta(days=10))
    [found] = judge(site, vms=[newer])
    assert found.reused_by is newer


def test_a_rename_keeps_its_backups():
    site = BackupSite("pbs", (store(group("vm", "100", snap(20, 5, "old-name"))),))
    renamed = vm(100, "new-name", created=NOW - timedelta(days=400))
    assert judge(site, vms=[renamed]) == []
    # no create time (an lxc keeps none) is never called reuse
    assert judge(site, vms=[vm(100, "x", kind="qemu", created=None)]) == []


def test_only_the_sites_namespaces_are_judged():
    site = BackupSite("pbs", (store(group("vm", "150", snap(30, 5), ns="other"),
                                    group("vm", "151", snap(30, 5), ns="mine")),))
    assert [g.group.id for g in judge(site, namespaces=["mine"])] == ["151"]


def test_a_namespace_another_site_named_is_its_own():
    theirs = group("vm", "150", snap(30, 5), ns="lab-b")
    ours = group("vm", "151", snap(30, 5))
    site = BackupSite("pbs", (store(theirs, ours),))
    assert [g.group.id for g in judge(site)] == ["150", "151"]
    # "" is every store
    for elsewhere in ((("main", "lab-b", True),), (("", "lab-b", False),)):
        shared = replace(site, elsewhere=elsewhere)
        assert [g.group.id for g in judge(shared)] == ["151"]
        assert set(backups.guest_backups(shared, [])) == {"qemu/151"}
        # named here too, it is ours
        assert [g.group.id for g in judge(shared, namespaces=["lab-b"])] == ["150"]
    other_store = replace(site, elsewhere=(("offsite", "lab-b", True),))
    assert len(judge(other_store)) == 2


def test_a_store_that_can_t_be_listed_now_judges_nobody():
    site = BackupSite("pbs", (store(group("vm", "150", snap(30, 5))),), blind=("main",))
    assert judge(site) == []


def test_the_finding_never_says_delete_and_is_approximate():
    g = group("vm", "150", snap(30, 50, "app-old"), snap(37, 50, "app-old", protected=True))
    found = orphan_backup_finding(backups.Gone(g, None, 30), Decimal("7.5"), "lab", True)
    assert found.kind == ORPHAN_BACKUP and found.approximate
    assert found.uid == "pbs/main/vm/150" and found.monthly == Decimal("7.5")
    text = found.summary
    assert "delete" not in text.lower()
    assert "'app-old'" in text and "lab or its peer sites" in text
    assert "1 protected" in text and "~100 GiB logical" in text


def test_a_reused_vmid_and_an_unread_peer_are_said():
    g = group("vm", "100", snap(20, 5, "old-app"))
    newer = vm(100, "new-app", created=NOW - timedelta(days=10))
    text = orphan_backup_finding(backups.Gone(g, newer, 20), None, "lab", True, ["b"]).summary
    assert "'new-app' now" in text and "reused" in text
    assert "no card" in text
    text = orphan_backup_finding(backups.Gone(g, None, 20), None, "lab", True, ["b"]).summary
    assert "peer b wasn't read" in text


# --- config --------------------------------------------------------------------------


def backup(**kw):
    return BackupConfig(**({"endpoint": "pbs.lab", "username": "clont@pbs!ro",
                            "password_env": "PBS_TOKEN"} | kw))


def test_exactly_one_secret():
    with pytest.raises(ValidationError, match="exactly one"):
        backup(password="x")
    with pytest.raises(ValidationError, match="exactly one"):
        backup(password_env=None)


def test_an_empty_password_is_none(monkeypatch):
    # `password: ${PBS_TOKEN}` with the variable unset. it said nothing until pbs said 401
    with pytest.raises(ValidationError, match="exactly one"):
        backup(password="", password_env=None)
    monkeypatch.setenv("PBS_TOKEN", SECRET)
    assert backup(password="").secret() == SECRET


def test_the_secret_comes_from_the_env(monkeypatch):
    with pytest.raises(ConfigError, match="PBS_TOKEN"):
        backup().secret()
    monkeypatch.setenv("PBS_TOKEN", SECRET)
    assert backup().secret() == SECRET


def test_no_card_prices_nothing_and_a_bad_card_is_refused():
    assert backup().monthly() is None
    assert backup(rate_card={"hardware_capex": 3600, "lifetime_months": 36}).monthly() == 100
    with pytest.raises(ValidationError, match="backup.rate_card"):
        backup(rate_card={"hardware_capex": 3600})


def test_a_pbs_goes_on_a_proxmox_site_only():
    vsphere = InventoryConfig(kind="vsphere", endpoint="vc", username="u", password="p")
    with pytest.raises(ValidationError, match="proxmox site"):
        OnPremSite(inventory=vsphere, rate_card=demo.CARD, backup=backup())
    assert OnPremSite(rate_card=demo.CARD, backup=backup()).backup is not None


# --- the passes, on the demo cluster and its pbs -------------------------------------


@pytest.fixture
def pve():
    provider = demo.DemoProvider(demo.ALIAS, demo.config())
    provider.authenticate()
    return provider


def window() -> Period:
    end = datetime.now(UTC).date() - timedelta(days=1)
    return Period(start=end - timedelta(days=3), end=end)


def test_the_demo_pbs_is_read_by_the_real_reader():
    config = demo.config().backup
    pbs = demo.DemoPbs(config.endpoint, config.username, config.secret())
    with pbs:
        site = pbs.read()
    assert pbs.missed == []
    assert {m for m, _ in pbs.calls} == {"GET"}
    assert {g.guest_uid for g in site.groups()} == {"qemu/100", "qemu/110", "lxc/200",
                                                    "qemu/150"}


def test_each_day_the_backup_lines_add_up_to_the_card(pve):
    period = window()
    records = OnPremCostCollector(pve).collect(period)
    daily = Decimal(demo.PBS_CARD["hardware_capex"]) / 60 + demo.PBS_CARD["power_and_cooling"]
    daily = daily * 24 / 730
    days = {}
    for r in records:
        if r.dimensions.get("pool_kind") == "backup":
            days.setdefault(r.period.end, []).append(r)
    assert set(days) == {period.start + timedelta(days=i) for i in range(4)}
    for day, rows in days.items():
        assert abs(sum(r.cost.amount for r in rows) - daily) <= Decimal("0.005") * len(rows), day
        [free] = [r for r in rows if r.service == "headroom"]
        assert free.dimensions["cluster"] == "pbs/backups"
        assert free.dimensions["total_gib"] == "6000"
        assert Decimal(free.dimensions["dedup"]) > 1
        assert {r.dimensions.get("source") for r in rows} == (
            {"rrd"} if day < period.end else {None}
        )


def test_a_guests_backups_ride_on_its_own_lines(pve):
    period = window()
    records = OnPremCostCollector(pve).collect(period)
    web = [r for r in records if r.service == "backup" and r.resource.resource_id == "web-01"]
    assert {r.period.end for r in web} == {period.start + timedelta(days=i) for i in range(4)}
    vms = {(r.resource.resource_id, r.period.end): r for r in records if r.service == "vm"}
    for r in web:
        twin = vms[("web-01", r.period.end)]
        assert r.resource.tags == twin.resource.tags and r.resource.place == twin.resource.place
        assert r.dimensions["backup_group"] == "vm/100"
        assert twin.dimensions["backup_snapshots"] == r.dimensions["backup_snapshots"]
        assert twin.dimensions["backup_logical_gib"] == r.dimensions["backup_logical_gib"]
    # a day later, one more nightly backup to its name
    counts = sorted((r.period.end, int(r.dimensions["backup_snapshots"])) for r in web)
    assert [c for _, c in counts] == sorted(c for _, c in counts)
    gone = [r for r in records if r.service == "backup" and r.resource.resource_id.endswith("/150")]
    assert gone and all(r.dimensions["guest"] == "not-here" for r in gone)


def test_no_card_meters_the_backups_and_prices_nothing(pve):
    pve._site = pve._site.model_copy(
        update={"backup": pve._site.backup.model_copy(update={"rate_card": None})}
    )
    records = OnPremCostCollector(pve).collect(window())
    assert not [r for r in records if r.dimensions.get("pool_kind") == "backup"]
    web = [r for r in records if r.service == "vm" and r.resource.resource_id == "web-01"]
    assert web and all(int(r.dimensions["backup_snapshots"]) > 0 for r in web)


def test_a_namespace_site_leaves_the_free_space_to_the_box_owner(pve):
    pve._site = pve._site.model_copy(
        update={"backup": pve._site.backup.model_copy(update={"namespaces": ["nobody"]})}
    )
    records = OnPremCostCollector(pve).collect(window())
    assert not [r for r in records if r.dimensions.get("pool_kind") == "backup"]


def test_a_namespace_of_a_site_with_no_card_is_billed_here_on_nobody(pve, monkeypatch):
    # their cluster has a guest 100 too
    kept = pve.backups()
    store = next(s for s in kept.stores if any(g.guest_uid == "qemu/100" for g in s.groups))
    theirs = replace(next(g for g in store.groups if g.guest_uid == "qemu/100"), ns="lab-b")
    grown = replace(store, groups=[*store.groups, theirs])
    stores = type(kept.stores)(grown if s is store else s for s in kept.stores)

    def lines(card):
        site = replace(kept, stores=stores, elsewhere=(("", "lab-b", card),))
        monkeypatch.setattr(pve, "backups", lambda: site)
        records = OnPremCostCollector(pve).collect(window())
        return [r for r in records if r.dimensions.get("backup_ns") == "lab-b"], records

    assert lines(card=True)[0] == []
    billed, records = lines(card=False)
    assert billed and all(r.dimensions["guest"] == "not-here" for r in billed)
    # one line a day, its own
    web = [r for r in records if r.service == "backup" and r.resource.resource_id == "web-01"]
    assert len(web) == 4


def test_the_waste_pass_names_the_gone_guests_backups(pve):
    recs = OnPremWasteCollector(pve, FinOpsTuning()).recommendations(
        Period(start=date(2026, 12, 1), end=date(2026, 12, 2))
    )
    [rec] = [r for r in recs if r.kind == ORPHAN_BACKUP]
    assert rec.resource.resource_id == "backups/vm/150"
    assert rec.approximate and rec.estimated_savings.amount > 0
    # 600 of the 14341 logical gib, on the used 35% of a 480 card
    assert abs(rec.estimated_savings.amount - Decimal("7.03")) <= Decimal("0.01")
    late = OnPremWasteCollector(pve, FinOpsTuning(onprem_backup_orphan_days=60))
    assert not [r for r in late.recommendations(window()) if r.kind == ORPHAN_BACKUP]


def test_a_pbs_down_is_not_the_site_down(pve, monkeypatch):
    def broken(config):
        raise OSError("no route to host")

    monkeypatch.setattr(pve, "_pbs_reader", broken)
    assert pve.backups() is None
    records = OnPremCostCollector(pve).collect(window())
    assert records and not [r for r in records if r.service == "backup"]


def test_the_last_read_stands_in_when_the_pbs_fails(pve, monkeypatch):
    first = pve.backups()
    assert first is not None
    clock = [0.0]
    pve._clock = lambda: clock[0]
    pve._backups = (0.0, first)
    clock[0] = 7 * 3600

    def broken(config):
        raise OSError("down")

    monkeypatch.setattr(pve, "_pbs_reader", broken)
    assert pve.backups() is first


def half_blind(pve, monkeypatch, groups):
    """the pbs again a day later, its first store in maintenance"""
    whole = pve.backups()
    clock = [0.0]
    pve._clock = lambda: clock[0]
    pve._backups = (0.0, whole)
    clock[0] = 86400
    first, *rest = whole.stores
    now = replace(whole, stores=(replace(first, groups=groups), *rest), blind=(first.name,))
    monkeypatch.setattr(pve, "_pbs_reader", lambda config: nullcontext(
        SimpleNamespace(read=lambda: now)))
    return whole, first


def test_a_store_in_maintenance_stays_as_it_was_last_read(pve, monkeypatch):
    whole, first = half_blind(pve, monkeypatch, ())
    later = pve.backups()
    assert later.stores == whole.stores and later.blind == (first.name,)


def test_a_store_never_listed_is_said_on_its_line(pve, monkeypatch):
    half_blind(pve, monkeypatch, ())
    pve._backups = None
    records = OnPremCostCollector(pve).collect(window())
    [line] = [r for r in records if r.dimensions.get("pool_kind") == "backup"
              and r.period.end == window().end]
    # all of the card on the free space line, no guest to split it over
    assert line.service == "headroom" and line.dimensions["listed"] == "no"


def _orphans(pve):
    recs = OnPremWasteCollector(pve, FinOpsTuning()).recommendations(
        Period(start=date(2026, 12, 1), end=date(2026, 12, 2))
    )
    return [r for r in recs if r.kind == ORPHAN_BACKUP]


def test_a_gone_guest_the_token_couldnt_see_is_no_orphan(pve):
    # no VM.Audit on /vms/150: a guest 150 would be hidden from it
    del pve._data["/access/permissions"]["/vms/150"]
    assert _orphans(pve) == []


def test_a_token_without_audit_on_vms_calls_no_backup_an_orphan(pve):
    # a role on a pool only: the rest of the guests are hidden
    pve._data["/access/permissions"]["/vms"] = {}
    assert _orphans(pve) == []


def test_visibility_that_cant_be_read_judges_no_backup(pve, monkeypatch):
    monkeypatch.setattr(pve, "hidden_guests", lambda vmids: None)
    assert _orphans(pve) == []
    monkeypatch.setattr(pve, "hidden_guests", lambda vmids: set())
    assert [r.resource.resource_id for r in _orphans(pve)] == ["backups/vm/150"]
