"""Send alerts and resolutions to a Microsoft Teams Workflows webhook."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from itertools import pairwise

from clont.channels._http import post_json
from clont.channels.base import AbstractChannel, resolved_lines
from clont.channels.state import Sent, SentStore
from clont.events.models import Event, EventSeverity

_ITEM = re.compile(r"(?:\d+\.|-) ")


def _breaks(text: str) -> str:
    """teams needs two breaks for a new line, inside a list just one"""
    lines = [line for line in text.splitlines() if line.strip()]
    out = lines[:1]
    for prev, line in pairwise(lines):
        out += ["\n" if _ITEM.match(prev) and _ITEM.match(line) else "\n\n", line]
    return "".join(out)


class TeamsChannel(AbstractChannel):
    name = "teams"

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

    def _post(self, title: str, message: str) -> None:
        card = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard",
            "version": "1.2",
            "body": [
                {"type": "TextBlock", "text": title, "weight": "Bolder", "wrap": True},
                {"type": "TextBlock", "text": _breaks(message), "wrap": True},
            ],
        }
        attachment = {
            "contentType": "application/vnd.microsoft.card.adaptive",
            "contentUrl": None,
            "content": card,
        }
        post_json(self._webhook_url, {"type": "message", "attachments": [attachment]})

    def _deliver(self, event: Event) -> None:
        self._post(f"{event.severity.value.upper()}: {event.title}", event.message)

    def _deliver_resolved(self, key: str, sent: Sent, now: datetime) -> None:
        title, facts, was = resolved_lines(sent, now)
        message = "\n".join(facts)
        if was:
            message += f"\n\n{was}"
        self._post(title, message)
