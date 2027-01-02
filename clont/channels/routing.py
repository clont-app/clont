"""Alert routing: which channels an event goes to.

The log channel gets everything. An event that matches a route goes only to that
route's destinations, the first matching route wins. An event no route matches goes to
the shared channels (the top-level slack/discord/telegram/teams), which is how clont
behaved before routing existed.

Match keys, all case-insensitive, globs allowed, a list is any-of:

* `kind` - see `event_kind`
* `account` - the account/site alias, off the resource or else out of the event key
* `cloud` - aws, onprem, ...
* `owner` - first non-blank tag value under `owner_tags`, else the last path
  segment of the resource's first `place` entry (folder or cluster on own iron)
* `place` - holds if any `place` entry matches

A key the event has no value for never matches.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase

from clont.channels.base import HEARTBEAT_DOMAIN, Channel
from clont.events.models import Event

# key prefixes that are the event domain, the kind is the segment after them
_DOMAINS = ("finops", "monitoring")
# finops:spend:<digest|spike|forecast>:<alias>, one segment deeper
_ALIAS_AT = {"spend": 3}
# finops:k8s:namespaces:<cluster>:... carries a cluster, not an alias
_NO_ALIAS = {"k8s"}


def event_kind(event: Event) -> str:
    """short kind for routing, e.g. spend, budget, idle-ec2, heartbeat"""
    if event.domain == HEARTBEAT_DOMAIN:
        return "heartbeat"
    parts = event.key.split(":")
    if parts[0] in _DOMAINS and len(parts) > 1:
        # finops:rec:alias:cloud:service:<kind>:id, the rec kind says more than "rec"
        if parts[1] == "rec" and len(parts) > 5:
            return parts[5]
        return parts[1]
    # no domain prefix, e.g. cur-setup:<alias>
    return parts[0]


def event_account(event: Event) -> str | None:
    """the alias an event is about, None when it has none"""
    if event.resource is not None and event.resource.alias:
        return event.resource.alias
    parts = event.key.split(":")
    at = _alias_slot(parts)
    if at is None:
        return None
    alias = parts[at] if len(parts) > at else ""
    # detectors write "-" for a resource with no alias
    return alias if alias and alias != "-" else None


def _alias_slot(parts: list[str]) -> int | None:
    if parts[0] in _DOMAINS:
        if len(parts) < 3 or parts[1] in _NO_ALIAS:
            return None
        return _ALIAS_AT.get(parts[1], 2)
    if parts[0] == "clont":
        return None
    # cur-setup:<alias> and the like
    return 1


def event_owner(event: Event, owner_tags: Sequence[str]) -> str | None:
    """owner tag value, else the last segment of the first place entry"""
    res = event.resource
    if res is None:
        return None
    tags = {k.lower(): v for k, v in res.tags}
    for key in owner_tags:
        value = tags.get(key.lower(), "").strip()
        if value:
            return value
    if res.place:
        last = res.place[0].rstrip("/").rsplit("/", 1)[-1].strip()
        return last or None
    return None


def _matches(patterns: str | Sequence[str], values: Sequence[str | None]) -> bool:
    pats = [patterns] if isinstance(patterns, str) else list(patterns)
    vals = [v.lower() for v in values if v]
    return any(fnmatchcase(v, p.lower()) for p in pats for v in vals)


@dataclass(frozen=True)
class Route:
    match: dict[str, str | list[str]]
    channels: tuple[Channel, ...]


class Router:
    """picks the channels for an event. iterating it yields every channel once"""

    def __init__(
        self,
        shared: Sequence[Channel],
        *,
        always: Sequence[Channel] = (),
        routes: Sequence[Route] = (),
        owner_tags: Sequence[str] = (),
    ) -> None:
        self._always = list(always)
        self._shared = list(shared)
        self._routes = list(routes)
        self._owner_tags = list(owner_tags)

    def route_for(self, event: Event) -> Route | None:
        """the first route the event matches, None = shared channels"""
        if not self._routes:
            return None
        facts = self._facts(event)
        for route in self._routes:
            if all(_matches(pat, facts[key]) for key, pat in route.match.items()):
                return route
        return None

    def channels_for(self, event: Event) -> list[Channel]:
        route = self.route_for(event)
        picked = route.channels if route is not None else self._shared
        return [*self._always, *(c for c in picked if c not in self._always)]

    def _facts(self, event: Event) -> dict[str, list[str | None]]:
        res = event.resource
        # the heartbeat carries a cloud only because an event needs one
        cloud = str(event.cloud) if event.cloud is not None else None
        if event.domain == HEARTBEAT_DOMAIN:
            cloud = None
        return {
            "kind": [event_kind(event)],
            "account": [event_account(event)],
            "cloud": [cloud],
            "owner": [event_owner(event, self._owner_tags)],
            "place": list(res.place) if res is not None else [],
        }

    def __iter__(self) -> Iterator[Channel]:
        seen: list[Channel] = []
        for ch in [*self._always, *self._shared, *(c for r in self._routes for c in r.channels)]:
            if not any(ch is s for s in seen):
                seen.append(ch)
        return iter(seen)

    def __len__(self) -> int:
        return sum(1 for _ in self)
