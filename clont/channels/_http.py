"""Tiny stdlib HTTP helper so webhook channels need no extra dependency."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from clont import __version__

# discord's cloudflare 403s python's default "Python-urllib/x.y" agent (error 1010)
USER_AGENT = f"clont/{__version__}"

_MAX_RESPONSE_BYTES = 5_000_000  # cap the reply we'll parse, so a runaway server can't OOM us


def post_json(url: str, payload: dict[str, Any], timeout: float = 10.0) -> int:
    """POST `payload` as JSON to `url`, return the HTTP status code."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (trusted webhook URL)
        return resp.status


def post_json_recv(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:

    """POST `payload` as JSON and return `(status, parsed_json_body)`.

    Unlike `post_json` this reads the response so the API uplink can receive
    server-derived events on the reply. Non-2xx responses raise (sanitized to the
    status code only — the URL/key are never put in the message), and the body we
    parse is capped so a runaway server can't exhaust memory.
    """
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (operator-configured server URL)
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise ValueError(f"server response exceeded {_MAX_RESPONSE_BYTES} bytes")
            body = json.loads(raw) if raw else {}
            return resp.status, body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as exc:
        # exc carries the request URL; re-raise with only the status so callers
        # that log the exception can't leak the endpoint (or anything else).
        raise RuntimeError(f"server returned HTTP {exc.code}") from None


def ping(url: str, timeout: float = 10.0) -> None:
    """GET `url` for a dead-man switch. errors carry no url, it is often the secret"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (operator-configured ping URL)
            resp.read(1024)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"ping returned HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"ping failed: {type(reason).__name__}") from None
