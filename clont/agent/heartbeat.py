"""clont's own pulse: an "alive" line every N hours, and an optional ping url.

the line proves the loop runs and says how well. the ping covers the case the line
can't: a dead clont sends nothing, and nobody notices a message that never came.
a healthchecks.io style service does — it alerts when the pings stop.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Callable

from clont import __version__
from clont.channels._http import ping
from clont.channels.base import HEARTBEAT_DOMAIN
from clont.core.logging import get_logger
from clont.core.models import Cloud
from clont.events.models import Event, EventSeverity

log = get_logger("clont.heartbeat")

# channels let this domain past their severity gate and repeat throttle:
# the operator asked for it by turning the heartbeat on, the cadence lives here
DOMAIN = HEARTBEAT_DOMAIN
KEY = "clont:heartbeat"


class Heartbeat:
    def __init__(
        self,
        every_hours: float | None = None,
        ping_url: str | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        pinger: Callable[[str], None] = ping,
    ) -> None:
        self._every = every_hours * 3600 if every_hours else None
        self._ping_url = ping_url
        self._clock = clock
        self._pinger = pinger
        self._started = clock()
        self._last_beat: float | None = None
        self._cycles = 0
        self._failed_cycles = 0
        self._events = 0
        self._failing: set[str] = set()

    def cycle_ok(self, errors: list[str], events: int) -> None:
        self._cycles += 1
        self._events += events
        # "finops X collect failed: boom" -> "finops X collect", one name per collector
        self._failing.update(e.split(" failed:", 1)[0] for e in errors)
        if self._ping_url:
            try:
                self._pinger(self._ping_url)
            except Exception as exc:  # noqa: BLE001 - a dead ping service must not stop the loop
                log.warning("heartbeat ping failed: %s", exc)

    def cycle_failed(self) -> None:
        # no ping: a loop that keeps failing should go silent on the ping service
        self._cycles += 1
        self._failed_cycles += 1

    def due(self) -> Event | None:
        """the alive event if a beat is due, else None. the first cycle always beats"""
        if self._every is None:
            return None
        now = self._clock()
        if self._last_beat is not None and now - self._last_beat < self._every:
            return None
        first = self._last_beat is None
        since = now - (self._last_beat if self._last_beat is not None else self._started)
        event = self._event(first, since)
        self._last_beat = now
        self._cycles = self._failed_cycles = self._events = 0
        self._failing = set()
        return event

    def _event(self, first: bool, since: float) -> Event:
        if first:
            title = f"clont {__version__} started"
        else:
            title = f"clont alive, {_hours(since)}"
        parts = [
            f"{self._cycles} cycle(s), {self._failed_cycles} failed",
            f"{self._events} event(s) evaluated",
        ]
        if self._failing:
            names = sorted(self._failing)
            shown = ", ".join(names[:5]) + (f" +{len(names) - 5} more" if len(names) > 5 else "")
            parts.append(f"{len(names)} collector(s) failing: {shown}")
        else:
            parts.append("no collector failed")
        return Event(
            key=KEY,
            severity=EventSeverity.INFO,
            domain=DOMAIN,
            cloud=Cloud.AWS,  # an event needs one, this is about clont itself
            title=title,
            message="; ".join(parts),
            payload={
                "cycles": self._cycles,
                "failed_cycles": self._failed_cycles,
                "events": self._events,
                "failing_collectors": sorted(self._failing),
                "at": datetime.now(UTC).isoformat(),
            },
        )


def _hours(seconds: float) -> str:
    h = seconds / 3600
    return f"last {h:.0f}h" if h >= 1 else f"last {seconds / 60:.0f}m"
