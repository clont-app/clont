"""one https request of the proxmox and pbs readers, json back, and who it trusts"""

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
    context = ssl.create_default_context(cafile=ca_bundle)
    if ca_bundle:
        # pve's own ca had no key usage before pve-cluster 9.1.2, python 3.13 and up refuse
        # one like that even when it is named. the chain and the name are still checked
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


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
