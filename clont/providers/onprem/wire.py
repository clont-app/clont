"""one https request of the proxmox and pbs readers, json back, and who the readers trust"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from typing import Any, NoReturn

from clont.core.errors import ConfigError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> NoReturn:
        # urllib would send the token along, to whatever host the answer names
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect to {newurl}, not followed with the token", headers, fp
        )


def tls_context(*, verify: bool, ca_bundle: str | None) -> ssl.SSLContext:
    if not verify:
        return ssl._create_unverified_context()  # noqa: S323
    try:
        context = ssl.create_default_context(cafile=ca_bundle)
    except FileNotFoundError:
        # ssl's own error doesn't say which file
        raise ConfigError(f"ca_bundle {ca_bundle}: no such file") from None
    except ssl.SSLError as exc:
        raise ConfigError(f"ca_bundle {ca_bundle} is not a pem certificate: {exc}") from None
    except OSError as exc:
        # not readable for clont's user, or the directory docker makes of a missing mount
        raise ConfigError(f"ca_bundle {ca_bundle}: {exc.strerror}") from None
    if ca_bundle:
        # pve's own ca had no key usage before pve-cluster 9.1.2, python 3.13 and up refuse
        # one like that even when it is named. the chain and the name are still checked
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


# openssl's codes for a chain that ends in a ca nobody named
_UNKNOWN_CA = frozenset({18, 19, 20, 21})
_WRONG_NAME = frozenset({62, 64})


def untrusted(
    exc: BaseException, endpoint: str, ca_bundle: str | None, own_ca: str
) -> ConfigError | None:
    """a refused certificate with the way out of it, none when it was something else.
    `own_ca` says where this server keeps the certificate it signs with"""
    # urllib wraps it. an ssl error has a `reason` of its own, a string
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if not isinstance(reason, ssl.SSLCertVerificationError):
        return None
    said = f"{endpoint}: certificate verify failed: {reason.verify_message}"
    if reason.verify_code in _WRONG_NAME:
        return ConfigError(f"{said} use a name or an ip the certificate has")
    if reason.verify_code not in _UNKNOWN_CA:
        return ConfigError(said)
    if ca_bundle:
        return ConfigError(f"{said}. {ca_bundle} didn't sign it, {own_ca}")
    return ConfigError(f"{said}. {own_ca}")


def beyond_reading(permissions: object) -> list[str] | None:
    """what an `/access/permissions` answer holds that isn't an audit privilege, none when
    it isn't one"""
    if not isinstance(permissions, dict):
        return None
    held = {p for privs in permissions.values() if isinstance(privs, dict) for p in privs}
    return sorted(p for p in held if not str(p).endswith(".Audit"))


def _sendable(value: str) -> bool:
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return value.isprintable()


def fetch_json(
    request: urllib.request.Request, *, timeout: float, context: ssl.SSLContext | None
) -> Any:
    # http.client quotes a header it can't send in its error, and the token is in one
    if not all(_sendable(value) for _, value in request.header_items()):
        raise ConfigError(
            "the token has a character that can't be sent, a line break or a curly quote. "
            "copy it again"
        )
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _NoRedirect()
    )
    with opener.open(request, timeout=timeout) as resp:
        return json.loads(resp.read() or b"null")
