"""routing end to end with telegram: yaml file -> config -> agent -> bot api payloads"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import pytest

from clont.agent.runner import Agent
from clont.channels import build
from clont.core.config import Config
from clont.core.models import Cloud, CloudResource
from clont.events.models import Event, EventSeverity

YAML = """
channels:
  telegram: {bot_token: "111:shared", chat_id: "-100shared"}
  destinations:
    payments-tg:
      telegram: {bot_token: "222:pay", chat_id: "-100payments"}
    ops-tg:
      telegram: {bot_token: "333:ops", chat_id: "-100ops", min_severity: info}
    infra-tg:
      telegram: {bot_token: "333:ops", chat_id: "-100infra", min_severity: critical}
  routing:
    owner_tags: [team, owner]
    routes:
      - match: {kind: heartbeat}
        to: [ops-tg]
      - match: {owner: payments}
        to: [payments-tg]
      - match: {place: "/dc1/vm/infra*"}
        to: [infra-tg]
      - match: {account: [stage, "dev-*"]}
        to: [payments-tg, ops-tg]
"""


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "clont.yaml"
    path.write_text(YAML)
    monkeypatch.setenv("CLONT_CONFIG", str(path))
    return Config().channels


@pytest.fixture
def sent(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake(url, payload, timeout=10.0):
        calls.append((url, payload))
        return 200

    monkeypatch.setattr("clont.channels.telegram.post_json", fake)
    return calls


def _chats(calls) -> list[str]:
    return [p["chat_id"] for _, p in calls]


def _ec2(alias="prod", tags=(), place=(), cloud=Cloud.AWS, rid="i-1") -> CloudResource:
    return CloudResource(cloud, "ec2", rid, alias=alias, tags=tuple(tags), place=tuple(place))


def _ev(key, *, resource=None, severity=EventSeverity.WARN, domain="monitoring",
        cloud=Cloud.AWS, title="t", message="m") -> Event:
    return Event(key=key, severity=severity, domain=domain, cloud=cloud, title=title,
                 message=message, resource=resource)


def test_yaml_loads_routes_and_destinations(cfg):
    assert set(cfg.destinations) == {"payments-tg", "ops-tg", "infra-tg"}
    assert [r.to for r in cfg.routing.routes] == [
        ["ops-tg"], ["payments-tg"], ["infra-tg"], ["payments-tg", "ops-tg"]
    ]


def test_each_alert_lands_in_its_own_chat(cfg, sent):
    agent = Agent([], build(cfg))
    events = [
        _ev("clont:heartbeat", domain="heartbeat", severity=EventSeverity.CRITICAL),
        _ev("monitoring:health:prod:aws:ec2:i-1", resource=_ec2(tags=[("Team", "payments")])),
        _ev("monitoring:health:prod:aws:ec2:i-2", resource=_ec2(rid="i-2")),
        _ev("monitoring:health:dev-1:aws:ec2:i-3", resource=_ec2("dev-1", rid="i-3")),
    ]
    agent.dispatch(events)
    assert _chats(sent) == ["-100ops", "-100payments", "-100shared", "-100payments", "-100ops"]
    # each destination posts with its own bot
    assert sent[0][0] == "https://api.telegram.org/bot333:ops/sendMessage"
    assert sent[1][0] == "https://api.telegram.org/bot222:pay/sendMessage"
    assert sent[2][0] == "https://api.telegram.org/bot111:shared/sendMessage"


def test_owner_tag_beats_vmware_folder(cfg, sent):
    agent = Agent([], build(cfg))
    vm = _ec2("vc1", cloud=Cloud.ONPREM, tags=[("owner", "payments")],
              place=["/dc1/vm/infra-core"], rid="vm-7")
    agent.dispatch([_ev("monitoring:health:vc1:onprem:vm:vm-7", resource=vm,
                        cloud=Cloud.ONPREM, severity=EventSeverity.CRITICAL)])
    assert _chats(sent) == ["-100payments"]


def test_vmware_folder_routes_untagged_vm(cfg, sent):
    agent = Agent([], build(cfg))
    vm = _ec2("vc1", cloud=Cloud.ONPREM, place=["/dc1/vm/infra-core"], rid="vm-8")
    agent.dispatch([_ev("monitoring:health:vc1:onprem:vm:vm-8", resource=vm,
                        cloud=Cloud.ONPREM, severity=EventSeverity.CRITICAL)])
    assert _chats(sent) == ["-100infra"]


def test_destination_min_severity_is_its_own(cfg, sent):
    agent = Agent([], build(cfg))
    vm = _ec2("vc1", cloud=Cloud.ONPREM, place=["/dc1/vm/infra-core"], rid="vm-9")
    # infra-tg is critical-only, a warn is dropped there and does not fall back to shared
    agent.dispatch([_ev("monitoring:health:vc1:onprem:vm:vm-9", resource=vm,
                        cloud=Cloud.ONPREM)])
    assert sent == []
    # ops-tg takes info, the shared chat (default warn) would not
    agent.dispatch([_ev("clont:heartbeat", domain="heartbeat", severity=EventSeverity.INFO)])
    assert _chats(sent) == ["-100ops"]


def test_resolved_goes_back_to_the_same_chat(cfg, sent):
    agent = Agent([], build(cfg), resolve_after_cycles=1)
    ev = _ev("monitoring:health:prod:aws:ec2:i-1", resource=_ec2(tags=[("team", "payments")]))
    agent.dispatch([ev])
    sent.clear()
    agent._resolve(set())
    assert _chats(sent) == ["-100payments"]
    assert sent[0][1]["text"].startswith("\N{WHITE HEAVY CHECK MARK}")


def test_one_broken_chat_does_not_block_the_other(cfg, monkeypatch):
    got: list[str] = []

    def flaky(url, payload, timeout=10.0):
        if payload["chat_id"] == "-100payments":
            raise OSError("bot was kicked from the group")
        got.append(payload["chat_id"])
        return 200

    monkeypatch.setattr("clont.channels.telegram.post_json", flaky)
    agent = Agent([], build(cfg))
    agent.dispatch([_ev("monitoring:health:dev-1:aws:ec2:i-3", resource=_ec2("dev-1", rid="i-3"))])
    assert got == ["-100ops"]


# real http, against a local fake of the bot api


class _BotApi(BaseHTTPRequestHandler):
    hits: ClassVar[list[tuple[str, dict]]] = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _BotApi.hits.append((self.path, body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


@pytest.fixture
def bot_api():
    _BotApi.hits = []
    srv = HTTPServer(("127.0.0.1", 0), _BotApi)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_wire_payload_over_http(cfg, bot_api):
    router = build(cfg)
    for ch in router:
        if ch.name.startswith("telegram"):
            # same path the real api has, only the host swapped
            ch._url = ch._url.replace("https://api.telegram.org", bot_api)
    agent = Agent([], router)
    ev = _ev("monitoring:health:prod:aws:ec2:i-1", resource=_ec2(tags=[("team", "payments")]),
             title="idle <i-1>", message="cost & waste")
    assert agent.dispatch([ev]) == 2  # log + payments-tg
    assert len(_BotApi.hits) == 1
    path, body = _BotApi.hits[0]
    assert path == "/bot222:pay/sendMessage"
    assert body["chat_id"] == "-100payments"
    assert body["parse_mode"] == "HTML"
    assert "<b>idle &lt;i-1&gt;</b>" in body["text"]
    assert "cost &amp; waste" in body["text"]
