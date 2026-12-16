"""alert routing: config validation, event facts, route picking, dispatch through the agent"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from clont.agent.runner import Agent
from clont.channels import Router, build
from clont.channels.routing import event_account, event_kind, event_owner
from clont.channels.state import SentStore
from clont.core.config import ChannelsConfig
from clont.core.models import Cloud, CloudResource
from clont.events.models import Event, EventSeverity

SLACK = {"webhook_url": "https://shared"}
PAY = {"slack": {"webhook_url": "https://payments"}}
OPS = {"telegram": {"bot_token": "t", "chat_id": "c"}}


def _cfg(routes, *, owner_tags=("team", "owner"), state_file=None) -> ChannelsConfig:
    return ChannelsConfig.model_validate(
        {
            "slack": SLACK,
            "destinations": {"payments": PAY, "ops-tg": OPS},
            "routing": {"owner_tags": list(owner_tags), "routes": routes},
            "state_file": state_file,
        }
    )


def _res(alias="prod", cloud=Cloud.AWS, tags=(), place=()) -> CloudResource:
    return CloudResource(cloud, "ec2", "i-1", alias=alias, tags=tuple(tags), place=tuple(place))


def _event(key="monitoring:health:prod:aws:ec2:i-1", *, domain="monitoring", resource=None,
           cloud=Cloud.AWS, severity=EventSeverity.WARN) -> Event:
    return Event(key=key, severity=severity, domain=domain, cloud=cloud, title="t",
                 message="m", resource=resource)


@pytest.fixture
def capture(monkeypatch):
    calls: list[str] = []

    def fake(url, payload, timeout=10.0):
        calls.append(url)
        return 200

    for mod in ("slack", "discord", "telegram"):
        monkeypatch.setattr(f"clont.channels.{mod}.post_json", fake)
    return calls


def _names(router: Router, event: Event) -> list[str]:
    return [c.name for c in router.channels_for(event)]


# config


def test_config_defaults_have_no_routes():
    cfg = ChannelsConfig()
    assert cfg.destinations == {} and cfg.routing.routes == []
    assert cfg.routing.owner_tags == ["team", "owner"]


@pytest.mark.parametrize(
    "channels, error",
    [
        ({"destinations": {"x": {}}}, "exactly one"),
        ({"destinations": {"x": {**PAY, **OPS}}}, "exactly one"),
        ({"destinations": {"x": PAY}, "routing": {"routes": [{"match": {"kind": "a"}, "to": ["y"]}]}},
         "unknown destination"),
        ({"destinations": {"x": PAY}, "routing": {"routes": [{"match": {"kind": "a"}, "to": []}]}},
         "at least one"),
        ({"destinations": {"x": PAY}, "routing": {"routes": [{"match": {}, "to": ["x"]}]}},
         "non-empty match"),
        ({"destinations": {"x": PAY}, "routing": {"routes": [{"match": {"team": "a"}, "to": ["x"]}]}},
         "unknown match key"),
        ({"destinations": {"x": PAY}, "routing": {"routes": [{"match": {"kind": []}, "to": ["x"]}]}},
         "empty list"),
        ({"destinations": {"x": {"slack": {"webhook_url": "u", "bogus": 1}}}}, "bogus"),
    ],
)
def test_config_rejects(channels, error):
    with pytest.raises(ValidationError, match=error):
        ChannelsConfig.model_validate(channels)


# event facts


@pytest.mark.parametrize(
    "key, domain, kind",
    [
        ("clont:heartbeat", "heartbeat", "heartbeat"),
        ("finops:rec:prod:aws:ec2:idle-ec2:i-1", "finops", "idle-ec2"),
        ("finops:spend:spike:prod:aws:ec2", "finops", "spend"),
        ("finops:spend:digest:prod", "finops", "spend"),
        ("finops:budget:prod:all", "finops", "budget"),
        ("finops:showback:prod:team:USD", "finops", "showback"),
        ("finops:k8s:namespaces:lab:USD", "finops", "k8s"),
        ("finops:transfer:prod:USD", "finops", "transfer"),
        ("finops:agent:prod:bot:USD", "finops", "agent"),
        ("finops:agent-cache:prod:bot:USD", "finops", "agent-cache"),
        ("monitoring:anomaly:prod:aws:ec2:i-1:CPU", "monitoring", "anomaly"),
        ("monitoring:rule:prod:aws:rds:db:Free", "monitoring", "rule"),
        ("monitoring:forecast:prod:aws:rds:db:Free", "monitoring", "forecast"),
        ("monitoring:health:prod:aws:ec2:i-1", "monitoring", "health"),
        ("cur-setup:prod", "finops", "cur-setup"),
    ],
)
def test_event_kind(key, domain, kind):
    assert event_kind(_event(key, domain=domain)) == kind


@pytest.mark.parametrize(
    "key, account",
    [
        ("finops:spend:spike:stage:aws:ec2", "stage"),
        ("finops:spend:digest:stage", "stage"),
        ("finops:budget:stage:all", "stage"),
        ("finops:showback:stage:team:USD", "stage"),
        ("monitoring:health:stage:aws:ec2:i-1", "stage"),
        ("finops:rec:-:aws:ec2:idle:i-1", None),
        ("finops:k8s:namespaces:lab:USD", None),
        ("cur-setup:stage", "stage"),
        ("clont:heartbeat", None),
    ],
)
def test_event_account_from_key(key, account):
    assert event_account(_event(key)) == account


def test_event_account_prefers_resource_alias():
    assert event_account(_event("finops:budget:other:all", resource=_res("prod"))) == "prod"


def test_owner_from_tags_case_insensitive_first_non_blank():
    res = _res(tags=[("Owner", "bob"), ("TEAM", "  ")])
    assert event_owner(_event(resource=res), ["team", "owner"]) == "bob"
    res = _res(tags=[("Owner", "bob"), ("team", "payments")])
    assert event_owner(_event(resource=res), ["team", "owner"]) == "payments"


def test_owner_falls_back_to_last_place_segment():
    res = _res(cloud=Cloud.ONPREM, place=["/dc1/vm/payments/", "cluster-a"])
    assert event_owner(_event(resource=res), ["team"]) == "payments"
    # a tag still wins over the folder
    res = _res(cloud=Cloud.ONPREM, tags=[("team", "ops")], place=["/dc1/vm/payments"])
    assert event_owner(_event(resource=res), ["team"]) == "ops"
    assert event_owner(_event(), ["team"]) is None


# routing


def test_no_routes_goes_to_shared_and_log():
    router = build(ChannelsConfig.model_validate({"slack": SLACK}))
    assert _names(router, _event()) == ["log", "slack"]


def test_first_match_wins():
    router = build(_cfg([
        {"match": {"owner": "payments"}, "to": ["payments"]},
        {"match": {"account": "prod"}, "to": ["ops-tg"]},
    ]))
    ev = _event(resource=_res(tags=[("team", "Payments")]))
    assert _names(router, ev) == ["log", "slack:payments"]
    assert _names(router, _event(resource=_res())) == ["log", "telegram:ops-tg"]


def test_no_match_goes_to_shared():
    router = build(_cfg([{"match": {"owner": "payments"}, "to": ["payments"]}]))
    assert _names(router, _event(resource=_res(tags=[("team", "infra")]))) == ["log", "slack"]
    # a key the event has no value for never matches
    assert _names(router, _event("finops:budget:prod:all", domain="finops")) == ["log", "slack"]


def test_all_keys_must_hold_and_lists_are_any_of():
    router = build(_cfg([
        {"match": {"account": ["stage", "prod"], "cloud": "aws"}, "to": ["payments", "ops-tg"]},
    ]))
    assert _names(router, _event(resource=_res())) == ["log", "slack:payments", "telegram:ops-tg"]
    onprem = _event(cloud=Cloud.ONPREM, resource=_res(cloud=Cloud.ONPREM))
    assert _names(router, onprem) == ["log", "slack"]


def test_place_glob_checks_every_entry():
    router = build(_cfg([{"match": {"place": "/DC1/vm/pay*"}, "to": ["payments"]}]))
    ev = _event(cloud=Cloud.ONPREM, resource=_res(cloud=Cloud.ONPREM,
                                                    place=["cluster-a", "/dc1/vm/payments/web"]))
    assert _names(router, ev) == ["log", "slack:payments"]


def test_owner_matches_onprem_folder():
    router = build(_cfg([{"match": {"owner": "payments"}, "to": ["payments"]}]))
    ev = _event(cloud=Cloud.ONPREM, resource=_res(cloud=Cloud.ONPREM, place=["/dc1/vm/payments"]))
    assert _names(router, ev) == ["log", "slack:payments"]


def test_heartbeat_route_and_default():
    hb = _event("clont:heartbeat", domain="heartbeat", severity=EventSeverity.INFO)
    assert _names(build(_cfg([])), hb) == ["log", "slack"]
    router = build(_cfg([{"match": {"kind": "heartbeat"}, "to": ["ops-tg"]}]))
    assert _names(router, hb) == ["log", "telegram:ops-tg"]
    # the heartbeat's cloud is a placeholder, a cloud route must not catch it
    router = build(_cfg([{"match": {"cloud": "aws"}, "to": ["ops-tg"]}]))
    assert _names(router, hb) == ["log", "slack"]


def test_router_iterates_every_channel_once():
    router = build(_cfg([
        {"match": {"kind": "a"}, "to": ["payments", "payments"]},
        {"match": {"kind": "b"}, "to": ["payments", "ops-tg"]},
    ]))
    assert [c.name for c in router] == ["log", "slack", "slack:payments", "telegram:ops-tg"]


# dispatch


def test_agent_dispatch_follows_routes_and_log_gets_all(capture):
    router = build(_cfg([{"match": {"account": "prod"}, "to": ["payments"]}]))
    agent = Agent([], router)
    agent.dispatch([_event(resource=_res("prod")), _event(resource=_res("stage"), key="k2")])
    assert capture == ["https://payments", "https://shared"]


def test_per_destination_state_and_resolve(capture, tmp_path):
    state = tmp_path / "s.json"
    cfg = _cfg([{"match": {"account": "prod"}, "to": ["payments"]}], state_file=str(state))
    agent = Agent([], build(cfg), resolve_after_cycles=1)
    ev = _event(resource=_res("prod"))
    agent.dispatch([ev])
    store = SentStore(state)
    assert ev.key in store.for_channel("slack:payments")
    assert ev.key not in store.for_channel("slack")
    assert ev.key in store.for_channel("log")
    # the shared slack never saw it, so only the destination and the log resolve
    capture.clear()
    assert agent._resolve(set()) == 2
    assert capture == ["https://payments"]
