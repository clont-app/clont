"""Outbound delivery channels and a factory to build them from config."""

from __future__ import annotations

from datetime import timedelta

from clont.channels.base import Channel
from clont.channels.discord import DiscordChannel
from clont.channels.log import LogChannel
from clont.channels.routing import Route, Router
from clont.channels.slack import SlackChannel
from clont.channels.state import SentStore
from clont.channels.teams import TeamsChannel
from clont.channels.telegram import TelegramChannel
from clont.core.config import ChannelsConfig


def _repeat(hours: float | None) -> timedelta | None:
    """Config hours -> repeat window. None/0 means 'notify once, never repeat'."""
    return timedelta(hours=hours) if hours else None


def _notify(kind: str, cfg, store: SentStore | None, name: str | None = None) -> Channel:
    """one slack/discord/telegram/teams channel from its config section"""
    common = {
        "min_severity": cfg.min_severity,
        "repeat_after": _repeat(cfg.repeat_hours),
        "store": store,
        "name": name,
    }
    if kind == "slack":
        return SlackChannel(cfg.webhook_url, **common)
    if kind == "discord":
        return DiscordChannel(cfg.webhook_url, **common)
    if kind == "teams":
        return TeamsChannel(cfg.webhook_url, **common)
    return TelegramChannel(cfg.bot_token, cfg.chat_id, **common)


def build(config: ChannelsConfig) -> Router:
    """Construct the enabled channels behind a router. LogChannel is always present.

    Iterating the router yields every channel, so callers that only want the list
    still get it.
    """
    store = SentStore(config.state_file) if config.state_file else None
    log_channel = LogChannel(
        repeat_after=timedelta(hours=config.log.repeat_hours),
        min_severity=config.log.min_severity,
        store=store,
    )
    shared = [
        _notify(kind, section, store)
        for kind in ("slack", "discord", "telegram", "teams")
        if (section := getattr(config, kind)) is not None
    ]
    # own name per destination, e.g. slack:payments, so its sent state stays its own
    dests = {
        name: _notify(d.kind, getattr(d, d.kind), store, f"{d.kind}:{name}")
        for name, d in config.destinations.items()
    }
    routes = [
        Route(match=dict(r.match), channels=tuple(dests[n] for n in dict.fromkeys(r.to)))
        for r in config.routing.routes
    ]
    return Router(
        shared,
        always=[log_channel],
        routes=routes,
        owner_tags=config.routing.owner_tags,
    )


__all__ = [
    "Channel",
    "DiscordChannel",
    "LogChannel",
    "Route",
    "Router",
    "SentStore",
    "SlackChannel",
    "TeamsChannel",
    "TelegramChannel",
    "build",
]
