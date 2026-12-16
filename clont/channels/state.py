"""what each channel sent, on disk, so a restart neither re-alerts nor forgets to resolve."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

# a key not seen for this long is a condition that went away
_KEEP = timedelta(days=90)


@dataclass(frozen=True, slots=True)
class Sent:
    """one delivered condition: when, and enough of it to say what got resolved"""

    last: datetime
    first: datetime
    title: str = ""
    message: str = ""
    severity: str = ""

    def to_json(self) -> dict[str, str]:
        return {
            "last": self.last.isoformat(),
            "first": self.first.isoformat(),
            "title": self.title,
            "message": self.message,
            "severity": self.severity,
        }

    @classmethod
    def from_json(cls, raw: object) -> Sent | None:
        # pre-lifecycle files hold a bare timestamp per key
        if isinstance(raw, str):
            last = _stamp(raw)
            return None if last is None else cls(last=last, first=last)
        if not isinstance(raw, dict):
            return None
        last = _stamp(raw.get("last"))
        if last is None:
            return None
        return cls(
            last=last,
            first=_stamp(raw.get("first")) or last,
            title=str(raw.get("title") or ""),
            message=str(raw.get("message") or ""),
            severity=str(raw.get("severity") or ""),
        )


def _stamp(value: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when


class SentStore:
    """channel name -> event key -> `Sent`, kept in one json file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._data: dict[str, dict[str, Sent]] = self._load()

    def _load(self) -> dict[str, dict[str, Sent]]:
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            # a broken file costs one round of repeats, not the agent
            log.warning("ignoring unreadable alert state %s: %s", self.path, exc)
            return {}
        cutoff = datetime.now(UTC) - _KEEP
        data: dict[str, dict[str, Sent]] = {}
        for channel, keys in (raw.items() if isinstance(raw, dict) else ()):
            if not isinstance(keys, dict):
                continue
            for key, item in keys.items():
                sent = Sent.from_json(item)
                if sent is not None and sent.last >= cutoff:
                    data.setdefault(channel, {})[key] = sent
        return data

    def for_channel(self, channel: str) -> dict[str, datetime]:
        return {k: s.last for k, s in self._data.get(channel, {}).items()}

    def sent_for(self, channel: str) -> dict[str, Sent]:
        return dict(self._data.get(channel, {}))

    def mark(self, channel: str, key: str, when: datetime) -> None:
        old = self._data.get(channel, {}).get(key)
        self.put(channel, key, replace(old, last=when) if old else Sent(last=when, first=when))

    def put(self, channel: str, key: str, sent: Sent) -> None:
        self._data.setdefault(channel, {})[key] = sent
        self._save()

    def drop(self, channel: str, key: str) -> None:
        if self._data.get(channel, {}).pop(key, None) is not None:
            self._save()

    def _save(self) -> None:
        payload = {
            ch: {k: s.to_json() for k, s in keys.items()} for ch, keys in self._data.items()
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
            try:
                with os.fdopen(fd, "w") as fh:
                    json.dump(payload, fh)
                os.replace(tmp, self.path)  # never a half-written file
            except BaseException:
                # disk full mid-write would otherwise leave a temp file per send
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError as exc:
            # delivery already happened, losing the stamp only means a repeat later
            log.warning("could not save alert state %s: %s", self.path, exc)
