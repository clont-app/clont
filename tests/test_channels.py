"""Channel behavior: severity gating, repeat throttling, per-channel payload
formatting, and the config-driven factory.

The webhook channels post through `clont.channels._http.post_json`; each channel
imports it into its own module namespace, so we monkeypatch that reference and
capture the `(url, payload)` it would have sent. This pins the exact body shape
(the most likely place for a silent breakage) without any network I/O.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from clont.channels import build
from clont.channels.base import AbstractChannel
from clont.channels.discord import DiscordChannel
from clont.channels.log import LogChannel
from clont.channels.slack import SlackChannel
from clont.channels.teams import TeamsChannel
from clont.channels.telegram import TelegramChannel
from clont.core.config import (
    ChannelsConfig,
    DiscordConfig,
    LogConfig,
    SlackConfig,
    TeamsConfig,
    TelegramConfig,
)
from clont.core.models import Cloud, CloudResource
from clont.events.models import Event, EventSeverity


def _event(
    severity: EventSeverity = EventSeverity.WARN,
    *,
    key: str = "k1",
    title: str = "CPU high",
    message: str = "instance i-123 at 99%",
) -> Event:
    return Event(
        key=key,
        severity=severity,
        domain="monitoring",
        cloud=Cloud.AWS,
        title=title,
        message=message,
        resource=CloudResource(Cloud.AWS, "ec2", "i-123", region="us-east-1"),
    )


@pytest.fixture
def capture(monkeypatch):
    """Capture post_json calls across all webhook channel modules."""
    calls: list[tuple[str, dict]] = []

    def fake_post_json(url, payload, timeout=10.0):
        calls.append((url, payload))
        return 200

    for mod in ("slack", "discord", "telegram", "teams"):
        monkeypatch.setattr(f"clont.channels.{mod}.post_json", fake_post_json)
    return calls


# --- payload formatting -----------------------------------------------------


def test_slack_payload_shape(capture):
    SlackChannel("https://hooks.slack.test/x").send(_event(EventSeverity.CRITICAL))
    assert len(capture) == 1
    url, payload = capture[0]
    assert url == "https://hooks.slack.test/x"
    assert set(payload) == {"text"}
    # emoji + single-asterisk bold title (Slack mrkdwn) + message on its own line
    assert payload["text"] == ":rotating_light: *CPU high*\ninstance i-123 at 99%"


def test_discord_payload_shape(capture):
    DiscordChannel("https://discord.test/wh").send(_event(EventSeverity.WARN))
    url, payload = capture[0]
    assert url == "https://discord.test/wh"
    assert set(payload) == {"content"}
    # Discord bold = double asterisk
    assert payload["content"] == ":warning: **CPU high**\ninstance i-123 at 99%"


def _teams_text(payload):
    assert payload["type"] == "message"
    attachment = payload["attachments"][0]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    card = attachment["content"]
    assert card["type"] == "AdaptiveCard"
    return "\n".join(block["text"] for block in card["body"] if block.get("type") == "TextBlock")


def test_teams_adaptive_card_payload(capture):
    TeamsChannel("https://teams.test/hook").send(_event(EventSeverity.CRITICAL))
    url, payload = capture[0]
    assert url == "https://teams.test/hook"
    text = _teams_text(payload)
    assert "critical" in text.lower()
    assert "CPU high" in text
    assert "instance i-123 at 99%" in text


def test_teams_severity_repeat_and_resolution(capture):
    ch = TeamsChannel("https://teams.test/hook", min_severity=EventSeverity.CRITICAL)
    assert ch.send(_event(EventSeverity.WARN)) is False
    assert ch.send(_event(EventSeverity.CRITICAL)) is True
    assert ch.send(_event(EventSeverity.CRITICAL)) is False
    assert ch.resolve_absent(set(), 1) == 1
    text = _teams_text(capture[-1][1])
    assert "RESOLVED" in text
    assert "CPU high" in text
    assert "instance i-123 at 99%" in text
    assert ch.send(_event(EventSeverity.CRITICAL)) is True
    assert len(capture) == 3


def test_teams_lines_dont_run_together(capture):
    # one break is a space in teams, in a list two would indent the next item
    steps = "no export. two steps:\n1. make one\n2. let clont read it\nno yaml change"
    ch = TeamsChannel("https://teams.test/hook", min_severity=EventSeverity.WARN)
    ch.send(_event(message=steps))
    ch.resolve_absent(set(), 1)
    texts = [p["attachments"][0]["content"]["body"][1]["text"] for _, p in capture]
    want = "no export. two steps:\n\n1. make one\n2. let clont read it\n\nno yaml change"
    assert texts[0] == want
    was, lasted, rest = texts[1].split("\n\n", 2)
    assert was.startswith("was: warn, fired ") and lasted.startswith("lasted: ")
    assert rest == want


def test_build_teams_shared_and_named_destination(capture):
    cfg = ChannelsConfig(
        teams=TeamsConfig(webhook_url="https://teams.test/shared"),
        destinations={"ops": {"teams": {"webhook_url": "https://teams.test/ops"}}},
        routing={"routes": [{"match": {"cloud": "aws"}, "to": ["ops"]}]},
    )
    router = build(cfg)
    channels = {channel.name: channel for channel in router}
    assert isinstance(channels["teams"], TeamsChannel)
    assert isinstance(channels["teams:ops"], TeamsChannel)
    assert "teams:ops" in [channel.name for channel in router.channels_for(_event())]
    assert channels["teams"].send(_event()) is True
    assert channels["teams:ops"].send(_event()) is True
    assert [url for url, _ in capture] == ["https://teams.test/shared", "https://teams.test/ops"]


def test_telegram_payload_shape_and_url(capture):
    TelegramChannel("123:ABC", "-1001", min_severity=EventSeverity.INFO).send(
        _event(EventSeverity.INFO)
    )
    url, payload = capture[0]
    assert url == "https://api.telegram.org/bot123:ABC/sendMessage"
    assert payload["chat_id"] == "-1001"
    assert payload["parse_mode"] == "HTML"
    assert "<b>CPU high</b>" in payload["text"]


def test_telegram_escapes_html_in_dynamic_text(capture):
    evt = _event(EventSeverity.CRITICAL, title="a<b>&c", message="x < y & z")
    TelegramChannel("t", "c").send(evt)
    text = capture[0][1]["text"]
    # The <b> we inject stays; the user-supplied angle brackets are escaped.
    assert "<b>a&lt;b&gt;&amp;c</b>" in text
    assert "x &lt; y &amp; z" in text


# --- severity gating + repeat throttling ------------------------------------


def test_min_severity_gate_drops_lower(capture):
    ch = SlackChannel("https://x", min_severity=EventSeverity.CRITICAL)
    assert ch.send(_event(EventSeverity.WARN)) is False
    assert ch.send(_event(EventSeverity.CRITICAL)) is True
    assert len(capture) == 1


def test_send_once_never_repeats(capture):
    # repeat_after=None -> deliver a given key exactly once.
    ch = SlackChannel("https://x", min_severity=EventSeverity.INFO, repeat_after=None)
    assert ch.send(_event(key="dup")) is True
    assert ch.send(_event(key="dup")) is False
    # A different condition still gets through.
    assert ch.send(_event(key="other")) is True
    assert len(capture) == 2


def test_repeat_after_allows_resend_once_window_elapses(capture):
    ch = SlackChannel(
        "https://x", min_severity=EventSeverity.INFO, repeat_after=timedelta(hours=1)
    )
    assert ch.send(_event(key="dup")) is True
    assert ch.send(_event(key="dup")) is False   # still throttled
    # Simulate time passing by backdating the last-sent timestamp.
    from datetime import UTC, datetime

    ch._last_sent["dup"] = datetime.now(UTC) - timedelta(hours=2)
    assert ch.send(_event(key="dup")) is True


def test_log_channel_delivers_via_logger(caplog):
    ch = LogChannel(repeat_after=timedelta(hours=1), min_severity=EventSeverity.INFO)
    import logging

    with caplog.at_level(logging.INFO, logger="clont.events"):
        assert ch.send(_event(EventSeverity.WARN)) is True
    assert '"key": "k1"' in caplog.text
    assert '"severity": "warn"' in caplog.text
    assert '"resource": "i-123"' in caplog.text


# --- factory ----------------------------------------------------------------


def test_build_defaults_to_log_only():
    channels = build(ChannelsConfig())
    assert [c.name for c in channels] == ["log"]
    assert all(isinstance(c, AbstractChannel) for c in channels)


def test_build_wires_all_enabled_channels():
    cfg = ChannelsConfig(
        log=LogConfig(repeat_hours=2, min_severity=EventSeverity.INFO),
        slack=SlackConfig(webhook_url="https://s", min_severity=EventSeverity.CRITICAL),
        discord=DiscordConfig(webhook_url="https://d"),
        telegram=TelegramConfig(bot_token="t", chat_id="c", repeat_hours=6),
    )
    channels = build(cfg)
    by_name = {c.name: c for c in channels}
    assert set(by_name) == {"log", "slack", "discord", "telegram"}
    assert isinstance(by_name["slack"], SlackChannel)
    assert by_name["slack"].min_severity == EventSeverity.CRITICAL
    # repeat_hours=None on discord -> send-once (no repeat window)
    assert by_name["discord"].repeat_after is None
    assert by_name["telegram"].repeat_after == timedelta(hours=6)
    assert by_name["log"].repeat_after == timedelta(hours=2)


def test_state_file_stops_resend_after_restart(capture, tmp_path):
    from clont.channels.state import SentStore

    path = tmp_path / "state.json"
    ch = SlackChannel("https://x", min_severity=EventSeverity.INFO, store=SentStore(path))
    assert ch.send(_event(key="dup")) is True
    # new process, same file
    again = SlackChannel("https://x", min_severity=EventSeverity.INFO, store=SentStore(path))
    assert again.send(_event(key="dup")) is False
    assert again.send(_event(key="other")) is True
    assert len(capture) == 2


def test_state_file_is_per_channel(capture, tmp_path):
    from clont.channels.state import SentStore

    store = SentStore(tmp_path / "state.json")
    SlackChannel("https://x", min_severity=EventSeverity.INFO, store=store).send(_event())
    discord = DiscordChannel("https://y", min_severity=EventSeverity.INFO, store=store)
    assert discord.send(_event()) is True


def test_state_file_repeat_window_still_applies(capture, tmp_path):
    import json
    from datetime import UTC, datetime

    from clont.channels.state import SentStore

    path = tmp_path / "state.json"
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    path.write_text(json.dumps({"slack": {"dup": old}}))
    ch = SlackChannel(
        "https://x",
        min_severity=EventSeverity.INFO,
        repeat_after=timedelta(hours=1),
        store=SentStore(path),
    )
    assert ch.send(_event(key="dup")) is True


def test_broken_or_stale_state_file_is_ignored(tmp_path):
    import json
    from datetime import UTC, datetime

    from clont.channels.state import SentStore

    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert SentStore(bad).for_channel("slack") == {}

    stale = tmp_path / "stale.json"
    ancient = (datetime.now(UTC) - timedelta(days=365)).isoformat()
    stale.write_text(json.dumps({"slack": {"gone": ancient, "x": "garbage"}}))
    assert SentStore(stale).for_channel("slack") == {}


def test_build_shares_one_state_file(tmp_path):
    cfg = ChannelsConfig(
        slack=SlackConfig(webhook_url="https://x"), state_file=str(tmp_path / "s.json")
    )
    chans = build(cfg)
    stores = {id(c._store) for c in chans}
    assert len(stores) == 1 and None not in {c._store for c in chans}


# --- resolve ----------------------------------------------------------------


def test_resolved_after_missing_cycles(capture):
    ch = TelegramChannel("t", "c")
    assert ch.send(_event(key="spike", title="EC2 spend spike")) is True
    assert ch.resolve_absent({"spike"}, 2) == 0          # still there
    assert ch.resolve_absent(set(), 2) == 0              # one miss is not enough
    assert ch.resolve_absent(set(), 2) == 1
    text = capture[-1][1]["text"]
    assert "RESOLVED: EC2 spend spike" in text
    assert "was: \N{WARNING SIGN} warn, fired" in text
    assert "lasted: 0m" in text
    assert "instance i-123 at 99%" in text
    assert ch.resolve_absent(set(), 2) == 0              # only once


def test_comeback_resets_missing_count(capture):
    ch = SlackChannel("https://x")
    ch.send(_event(key="k"))
    ch.resolve_absent(set(), 2)
    ch.resolve_absent({"k"}, 2)                          # back again
    assert ch.resolve_absent(set(), 2) == 0


def test_resolved_key_alerts_again_on_send_once_channel(capture):
    ch = DiscordChannel("https://x")
    assert ch.send(_event(key="k")) is True
    assert ch.send(_event(key="k")) is False
    assert ch.resolve_absent(set(), 1) == 1
    assert "RESOLVED" in capture[-1][1]["content"]
    assert ch.send(_event(key="k")) is True


def test_info_and_gated_events_never_resolve(capture):
    ch = SlackChannel("https://x", min_severity=EventSeverity.INFO)
    ch.send(_event(EventSeverity.INFO, key="digest"))
    gated = SlackChannel("https://x", min_severity=EventSeverity.CRITICAL)
    gated.send(_event(key="w"))
    assert ch.resolve_absent(set(), 1) == 0
    assert gated.resolve_absent(set(), 1) == 0


def test_resolve_off_with_zero(capture):
    ch = SlackChannel("https://x")
    ch.send(_event())
    assert ch.resolve_absent(set(), 0) == 0


def test_failed_resolve_stays_open(monkeypatch):
    import clont.channels.slack as slack

    ch = SlackChannel("https://x")
    monkeypatch.setattr(slack, "post_json", lambda *a, **k: 200)
    ch.send(_event())

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(slack, "post_json", boom)
    with pytest.raises(RuntimeError):
        ch.resolve_absent(set(), 1)
    sent = []
    monkeypatch.setattr(slack, "post_json", lambda url, p, timeout=10.0: sent.append(p))
    assert ch.resolve_absent(set(), 1) == 1
    assert "RESOLVED" in sent[0]["text"]


def test_open_alert_survives_restart(capture, tmp_path):
    from clont.channels.state import SentStore

    path = tmp_path / "state.json"
    SlackChannel("https://x", store=SentStore(path)).send(_event(key="k", title="disk full"))
    again = SlackChannel("https://x", store=SentStore(path))
    assert again.resolve_absent(set(), 1) == 1
    assert "RESOLVED: disk full" in capture[-1][1]["text"]
    # dropped from disk too
    assert SentStore(path).for_channel("slack") == {}


def test_old_state_format_still_throttles(capture, tmp_path):
    import json
    from datetime import UTC, datetime

    from clont.channels.state import SentStore

    path = tmp_path / "state.json"
    path.write_text(json.dumps({"slack": {"k": datetime.now(UTC).isoformat()}}))
    ch = SlackChannel("https://x", store=SentStore(path))
    assert ch.send(_event(key="k")) is False
    # no title on record, nothing to say what cleared
    assert ch.resolve_absent(set(), 1) == 0


def test_resolved_text_shapes():
    from datetime import UTC, datetime

    from clont.channels.base import resolved_lines
    from clont.channels.state import Sent

    first = datetime(2026, 12, 14, 9, 10, tzinfo=UTC)
    sent = Sent(last=first, first=first, title="t", message="x" * 2000, severity="critical")
    title, facts, was = resolved_lines(sent, datetime(2026, 12, 14, 14, 30, tzinfo=UTC))
    assert title == "RESOLVED: t"
    assert facts == ["was: critical, fired 2026-12-14 09:10 UTC", "lasted: 5h 20m"]
    assert len(was) == 600 and was.endswith("\N{HORIZONTAL ELLIPSIS}")
    _, facts, _ = resolved_lines(sent, datetime(2026, 12, 16, 12, 0, tzinfo=UTC))
    assert facts[1] == "lasted: 2d 2h"
