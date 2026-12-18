"""Credential-safe redirects for stdlib urllib requests.

urllib's default redirect handler copies every request header, `Authorization` included, onto the
request it sends to whatever host a 3xx reply names. httpx already drops `Authorization` when a
redirect leaves the origin, so only the few urllib callers that carry a key need this.

`open_credentialed(req, timeout)` behaves like `urllib.request.urlopen` except that a redirect to
another origin keeps only harmless headers (Accept, User-Agent). The one exception is a plain
http -> https upgrade on the same host, which keeps its headers (httpx does the same).
"""
# Adapted from Hermes Agent (MIT, Nous Research): hermes_cli/urllib_security.py

from __future__ import annotations

import urllib.parse
import urllib.request

SAFE_CROSS_ORIGIN_HEADERS = frozenset({'accept', 'user-agent'})
_DEFAULT_PORTS = {'http': 80, 'https': 443}


def url_origin(url: str) -> tuple:
    """Normalized (scheme, host, effective port). A malformed port raises ValueError (fail closed)."""
    p = urllib.parse.urlsplit(url)
    scheme = (p.scheme or '').lower()
    port = p.port
    return (
        scheme,
        (p.hostname or '').lower().rstrip('.'),
        port if port is not None else _DEFAULT_PORTS.get(scheme),
    )


def same_origin_or_upgrade(old_url: str, new_url: str) -> bool:
    """True when headers may follow: the same origin, or http -> https on the same host at default ports."""
    try:
        a, b = url_origin(old_url), url_origin(new_url)
    except ValueError:
        return False
    if a == b:
        return True
    return a[1] == b[1] and a == ('http', a[1], 80) and b == ('https', b[1], 443)


def _strip_headers(request: urllib.request.Request) -> None:
    for name, _value in list(request.header_items()):
        if name.lower() not in SAFE_CROSS_ORIGIN_HEADERS:
            request.remove_header(name)


class SafeCredentialRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Keep request headers only while redirects stay on the origin the caller asked for."""

    def __init__(self, original_url: str):
        self._original = original_url

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not same_origin_or_upgrade(self._original, target):
            _strip_headers(redirected)
        return redirected


def build_credentialed_opener(original_url: str, *extra_handlers):
    return urllib.request.build_opener(SafeCredentialRedirectHandler(original_url), *extra_handlers)


def open_credentialed(req: urllib.request.Request, timeout: float = None):
    """urlopen for a request that carries a key: the key never follows a redirect to another server."""
    opener = build_credentialed_opener(req.full_url)
    if timeout is None:
        return opener.open(req)
    return opener.open(req, timeout=timeout)
