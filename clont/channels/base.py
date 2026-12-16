"""Channel protocol + a base that handles severity gating and repeat throttling.
Each channel decides for itself whether to deliver a given event *now*, based
on two knobs:

* `min_severity` — drop events below this level.
* `repeat_after` — how long to wait before re-sending the same condition
  (keyed by `event.key`). `None` means "send once, never repeat" (used by
  notification channels). A timedelta means "send, then repeat at most that
  often" (used by the log so a standing condition isn't logged every cycle).

A warn/critical alert that was delivered stays open until its key is missing from
`resolve_after` clean cycles in a row, then the channel sends a "resolved" line that
repeats what the alert was, and forgets the key so a comeback alerts again.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

from clont.channels.state import Sent, SentStore
from clont.events.models import Event, EventSeverity, severity_rank

HEARTBEAT_DOMAIN = "heartbeat"

# only these get a resolved line, info is a report, not a problem
_RESOLVABLE = {EventSeverity.WARN.value, EventSeverity.CRITICAL.value}
_MAX_WAS = 600  # the original text, cut so a long alert doesn't double the reply


@runtime_checkable
class Channel(Protocol):
    name: str

    def send(self, event: Event) -> bool: ...


class AbstractChannel(ABC):
    """Base channel: applies severity gating + repeat throttling, then delivers."""

    name: str = "channel"

    def __init__(
        self,
        min_severity: EventSeverity = EventSeverity.WARN,
        repeat_after: timedelta | None = None,
        store: SentStore | None = None,
        name: str | None = None,
    ) -> None:
        # a routed destination gets its own name, so its state never mixes with the shared one
        if name is not None:
            self.name = name
        self.min_severity = min_severity
        self.repeat_after = repeat_after
        # key -> last delivery time. with a store it survives a restart,
        # without one it lives in memory only
        self._store = store
        self._last_sent: dict[str, datetime] = store.for_channel(self.name) if store else {}
        # delivered problems waiting for their resolve, and how many cycles each was missing
        self._open: dict[str, Sent] = {
            k: s
            for k, s in (store.sent_for(self.name) if store else {}).items()
            if s.severity in _RESOLVABLE and s.title
        }
        self._missing: dict[str, int] = {}

    def send(self, event: Event) -> bool:
        """Deliver the event if it passes the severity gate and isn't throttled.

        Returns True if it was actually delivered.
        """
        # the heartbeat keeps its own cadence and is info on purpose, so it skips both gates
        if event.domain != HEARTBEAT_DOMAIN:
            if severity_rank(event.severity) < severity_rank(self.min_severity):
                return False
            if not self._should_send(event.key):
                return False
        self._deliver(event)
        now = datetime.now(UTC)
        self._last_sent[event.key] = now
        old = self._open.get(event.key)
        sent = Sent(
            last=now,
            first=old.first if old else now,
            title=event.title,
            message=event.message,
            severity=str(event.severity),
        )
        if event.domain != HEARTBEAT_DOMAIN and sent.severity in _RESOLVABLE:
            self._open[event.key] = sent
        if self._store is not None:
            self._store.put(self.name, event.key, sent)
        return True

    def resolve_absent(self, present: set[str], after: int) -> int:
        """Send a resolved line for open alerts missing `after` cycles in a row.

        Returns how many went out. a failed delivery keeps the alert open, so the
        next cycle tries again.
        """
        if after <= 0:
            return 0
        resolved = 0
        for key, sent in list(self._open.items()):
            if key in present:
                self._missing.pop(key, None)
                continue
            missing = self._missing.get(key, 0) + 1
            self._missing[key] = missing
            if missing < after:
                continue
            self._deliver_resolved(key, sent, datetime.now(UTC))
            del self._open[key]
            self._missing.pop(key, None)
            # forget it, so if it comes back it is a new alert, even on a send-once channel
            self._last_sent.pop(key, None)
            if self._store is not None:
                self._store.drop(self.name, key)
            resolved += 1
        return resolved

    def _should_send(self, key: str) -> bool:
        last = self._last_sent.get(key)
        if last is None:
            return True                       # first time -> always send
        if self.repeat_after is None:
            return False                      # send-once channels never repeat
        return datetime.now(UTC) - last >= self.repeat_after

    @abstractmethod
    def _deliver(self, event: Event) -> None: ...

    def _deliver_resolved(self, key: str, sent: Sent, now: datetime) -> None:  # noqa: B027
        """say the alert cleared. a channel that can't just forgets the key"""


def resolved_lines(
    sent: Sent, now: datetime, emoji: dict[EventSeverity, str] | None = None
) -> tuple[str, list[str], str]:
    """(title, facts, original text) for a resolved message, markup left to the channel"""
    title = f"RESOLVED: {sent.title}"
    mark = (emoji or {}).get(EventSeverity(sent.severity), "")
    level = f"{mark} {sent.severity}".strip()
    facts = [
        f"was: {level}, fired {sent.first.astimezone(UTC):%Y-%m-%d %H:%M} UTC",
        f"lasted: {_duration(now - sent.first)}",
    ]
    was = sent.message
    if len(was) > _MAX_WAS:
        was = was[: _MAX_WAS - 1].rstrip() + "\N{HORIZONTAL ELLIPSIS}"
    return title, facts, was


def _duration(span: timedelta) -> str:
    minutes = max(int(span.total_seconds() // 60), 0)
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m"
