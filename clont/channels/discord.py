"""DiscordChannel: post events to a Discord webhook."""

from __future__ import annotations

from datetime import datetime, timedelta

from clont.channels._http import post_json
from clont.channels.base import AbstractChannel, resolved_lines
from clont.channels.state import Sent, SentStore
from clont.events.models import Event, EventSeverity

_EMOJI = {
    EventSeverity.INFO: ":information_source:",
    EventSeverity.WARN: ":warning:",
    EventSeverity.CRITICAL: ":rotating_light:",
}


class DiscordChannel(AbstractChannel):
    name = "discord"

    def __init__(
        self,
        webhook_url: str,
        min_severity: EventSeverity = EventSeverity.WARN,
        repeat_after: timedelta | None = None,
        store: SentStore | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(
            min_severity=min_severity, repeat_after=repeat_after, store=store, name=name
        )
        self._webhook_url = webhook_url

    def _deliver(self, event: Event) -> None:
        emoji = _EMOJI.get(event.severity, "")
        content = f"{emoji} **{event.title}**\n{event.message}"
        post_json(self._webhook_url, {"content": content})

    def _deliver_resolved(self, key: str, sent: Sent, now: datetime) -> None:
        title, facts, was = resolved_lines(sent, now, _EMOJI)
        content = f":white_check_mark: **{title}**\n" + "\n".join(facts)
        if was:
            content += f"\n\n{was}"
        post_json(self._webhook_url, {"content": content})
