from __future__ import annotations

import pytest
from pydantic import ValidationError

from clont.agent.heartbeat import KEY, Heartbeat
from clont.agent.runner import Agent
from clont.channels.base import AbstractChannel
from clont.core.config import HeartbeatConfig
from clont.core.models import Cloud
from clont.events.models import Event, EventSeverity


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _Chat(AbstractChannel):
    name = "chat"

    def __init__(self) -> None:
        super().__init__(min_severity=EventSeverity.CRITICAL, repeat_after=None)
        self.sent: list[Event] = []

    def _deliver(self, event: Event) -> None:
        self.sent.append(event)


def test_first_cycle_beats_then_waits_every_hours():
    clock = _Clock()
    hb = Heartbeat(3, clock=clock)
    hb.cycle_ok([], 4)
    first = hb.due()
    assert first is not None and "started" in first.title
    clock.t = 2 * 3600
    hb.cycle_ok([], 1)
    assert hb.due() is None
    clock.t = 3 * 3600
    hb.cycle_ok([], 2)
    beat = hb.due()
    assert beat is not None and beat.key == KEY and beat.severity == EventSeverity.INFO
    assert "alive" in beat.title
    # counts are since the last beat, not since start
    assert beat.payload["cycles"] == 2 and beat.payload["events"] == 3


def test_failing_collectors_and_failed_cycles_are_counted():
    clock = _Clock()
    hb = Heartbeat(1, clock=clock)
    hb.due()
    hb.cycle_ok(["finops Cur collect failed: boom", "finops Cur collect failed: again"], 0)
    hb.cycle_failed()
    clock.t = 3600
    beat = hb.due()
    assert beat.payload["failing_collectors"] == ["finops Cur collect"]
    assert beat.payload["failed_cycles"] == 1
    assert "1 collector(s) failing: finops Cur collect" in beat.message


def test_off_without_every_hours():
    assert Heartbeat(None).due() is None
    assert Heartbeat(0).due() is None


def test_ping_only_on_good_cycles_and_never_raises():
    pinged: list[str] = []
    hb = Heartbeat(None, "https://hc.example/x", pinger=pinged.append)
    hb.cycle_ok([], 0)
    hb.cycle_failed()
    assert pinged == ["https://hc.example/x"]

    def boom(url: str) -> None:
        raise RuntimeError("down")

    Heartbeat(None, "https://hc.example/x", pinger=boom).cycle_ok([], 0)


def test_channel_lets_heartbeat_past_severity_and_send_once():
    clock = _Clock()
    hb = Heartbeat(1, clock=clock)
    chat = _Chat()
    chat.send(hb.due())
    clock.t = 3600
    chat.send(hb.due())
    assert len(chat.sent) == 2
    # an ordinary info event is still gated
    other = Event("x", EventSeverity.INFO, "finops", Cloud.AWS, "t", "m")
    assert chat.send(other) is False


def test_daemon_loop_beats_and_survives_a_failed_cycle(monkeypatch):
    clock = _Clock()
    pinged: list[str] = []
    hb = Heartbeat(1, "https://hc.example/x", clock=clock, pinger=pinged.append)
    chat = _Chat()
    agent = Agent([], [chat], heartbeat=hb)
    calls = {"n": 0}
    real = agent.run_cycle

    def cycle(force=False):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("cycle broke")
        return real(force)

    def sleep(_s):
        clock.t += 1800
        if calls["n"] >= 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(agent, "run_cycle", cycle)
    monkeypatch.setattr("clont.agent.runner.time.sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        agent.run_forever()
    # start beat, then one more at 3600
    assert [e.key for e in chat.sent] == [KEY, KEY]
    assert chat.sent[1].payload["failed_cycles"] == 1
    assert pinged == ["https://hc.example/x"] * 2


def test_run_once_does_not_beat():
    hb = Heartbeat(1)
    chat = _Chat()
    Agent([], [chat], heartbeat=hb).run_once()
    assert chat.sent == []


def test_config_defaults_to_8h_and_0_turns_it_off():
    assert HeartbeatConfig().every_hours == 8
    assert HeartbeatConfig(every_hours=0).every_hours == 0


def test_config_wants_https_ping_and_non_negative_hours():
    assert HeartbeatConfig(every_hours=3, ping_url=" https://hc-ping.com/u ").ping_url == (
        "https://hc-ping.com/u"
    )
    with pytest.raises(ValidationError):
        HeartbeatConfig(ping_url="http://hc-ping.com/u")
    with pytest.raises(ValidationError):
        HeartbeatConfig(every_hours=-1)
