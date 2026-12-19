"""Downloads a pack from the network: HTTPS only, zip only, and never aimed inside the house.

Why fetching one file gets its own module
-----------------------------------------
This is where the SERVER ITSELF calls an address it did not choose, which is exactly what SSRF
means. NAOSO runs on the user's machine or their VPS, so it already stands INSIDE the network
perimeter: a request from here to `127.0.0.1` or `10.0.0.5` reaches things an outsider cannot.

Concretely: `mcp_hub` serves the hub at `http://127.0.0.1:7777/hub/mcp`, and the hub holds every
key the user has. On a cloud VM, `169.254.169.254` hands out that VM's own credentials. Without a
fence, "install a pack from a link" becomes a loudspeaker that reads those out.

`ollama_local.chuan_hoa_endpoint` is an earlier guard in the repo, but it judges by HOST NAME.
That is not enough here: a public name can still resolve to an internal address, and a redirect
can lead from a harmless place to a harmful one. So this module judges the RESOLVED ADDRESS, and
judges it again after EVERY hop.

The honest limit
----------------
One narrow gap remains: between the check and the moment the HTTP library resolves the name again
to connect, an attacker-run DNS can change its answer (DNS rebinding). Closing it means connecting
the socket to the checked IP and setting SNI and Host by hand, i.e. rewriting the TLS layer. That
is not done here, and it is written down so nobody thinks this is tighter than it is. The real
gate for packs that carry code is the confirmation screen plus the content signature, not this
downloader.
"""

from __future__ import annotations

import socket
from urllib.parse import urlparse

import ip_safety
import localefmt

MAX_TAI = 25 * 1024 * 1024  # same ceiling as pack_install.MAX_ZIP
MAX_REDIRECTS = 3
CONNECT_TIMEOUT_S = 10.0
TOTAL_TIMEOUT_S = 60.0

_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_AUTH_HEADERS = ('Authorization', 'PRIVATE-TOKEN')

# The store is public, so a 401, 403 or 404 received while a saved token rode along usually means
# the token is the problem (GitHub answers a stale or revoked token with 404, as if the file were
# missing). The same address is then asked once more without it.
_RETRY_WITHOUT_TOKEN = (401, 403, 404)


class LoiTai(ValueError):
    """The message is ready to show in the interface as it is, no translation needed."""


def _say(vi: str, en: str) -> str:
    return localefmt.chu(vi, en)


def _dia_chi_cam(ip: str) -> bool:
    """Whether this address is inside the house.

    Every range that is NOT the public Internet counts, rather than a hand-made list of ranges,
    which always misses one. The standard library's `is_global` already knows loopback, private,
    link-local (including the cloud VM's 169.254.169.254), multicast and reserved ranges."""
    # Text that is no address is blocked; ::ffff:127.0.0.1, 64:ff9b::7f00:1 (NAT64) and the other
    # IPv6 forms that wrap an IPv4 are judged by that IPv4.
    return not ip_safety.is_public_ip(ip)


def _tagged(error: LoiTai, status: int, had_token: bool) -> LoiTai:
    # Lets `tai` know the HTTP status and whether a token was sent, to decide on a retry.
    error.status = status
    error.had_token = had_token
    return error


def _unresolved(host: str) -> LoiTai:
    return LoiTai(
        _say(
            f'Không phân giải được tên máy: {host}',
            f'Could not resolve the host name: {host}',
        )
    )


def kiem_dia_chi(url: str) -> str:
    """Check a URL before calling it. Returns the host once it resolves safely, else raises
    LoiTai.

    EVERY address the name resolves to is checked, not just the first: a name can return many
    records, and one pointing inside is enough."""
    parts = urlparse(str(url or '').strip())
    if parts.scheme != 'https':
        raise LoiTai(_say('Chỉ tải được qua https://', 'Downloads only work over https://'))
    host = parts.hostname
    if not host:
        raise LoiTai(_say('Địa chỉ thiếu tên máy', 'The address is missing a host name'))
    if parts.port not in (None, 443):
        # An unusual port is almost always an internal service; refuse rather than guess.
        raise LoiTai(_say('Chỉ tải được từ cổng 443', 'Downloads only work from port 443'))
    try:
        answers = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise _unresolved(host) from exc
    resolved = {answer[4][0] for answer in answers}
    if not resolved:
        raise _unresolved(host)
    inside = sorted(address for address in resolved if _dia_chi_cam(address))
    if inside:
        raise LoiTai(
            _say(
                f'Địa chỉ này trỏ vào mạng nội bộ ({inside[0]}), không tải được.',
                f'This address points into a private network ({inside[0]}), it cannot be downloaded.',
            )
        )
    return host


_AUTH_HEADERS = ("Authorization", "PRIVATE-TOKEN")

# The store is public: a 401, 403 or 404 that came back while a saved token rode along is most often the token itself
# (GitHub answers a stale or revoked token with 404, as if the file did not exist), so the same address is asked once
# more without it.
_RETRY_WITHOUT_TOKEN = (401, 403, 404)


async def tai(url: str, *, header: dict = None, tran: int = MAX_TAI) -> bytes:
    """Download a URL; a 401/403/404 received with a token attached is asked once more without
    the token."""
    try:
        return await _download(url, header=header, tran=tran, token=True)
    except LoiTai as exc:
        retry = getattr(exc, 'status', None) in _RETRY_WITHOUT_TOKEN
        if not (retry and getattr(exc, 'had_token', False)):
            raise
    return await _download(url, header=header, tran=tran, token=False)


def _without_auth(headers: dict) -> dict:
    return {name: value for name, value in headers.items() if name not in _AUTH_HEADERS}


def _refusal(status: int, had_token: bool) -> LoiTai:
    if status == 404:
        message = _say(
            'Không tìm thấy tệp ở địa chỉ này (404)', 'No file found at this address (404)'
        )
        return _tagged(LoiTai(message), 404, had_token)
    if status in (401, 403):
        template = _say(
            'Không có quyền tải tệp này (%d)', 'No permission to download this file (%d)'
        )
        return _tagged(LoiTai(template % status), status, had_token)
    return LoiTai(_say(f'Máy chủ trả lỗi {status}', f'The server returned error {status}'))


async def _read_capped(response, limit: int) -> bytes:
    # The ceiling counts BYTES ACTUALLY RECEIVED and ignores Content-Length: the other side
    # declares that header, and declaring one size while sending another is common.
    chunks = []
    received = 0
    async for chunk in response.aiter_bytes(1 << 16):
        received += len(chunk)
        if received > limit:
            megabytes = limit // 1024 // 1024
            raise LoiTai(
                _say(
                    f'Tệp quá lớn, trần {megabytes}MB',
                    f'File too large, limit {megabytes}MB',
                )
            )
        chunks.append(chunk)
    return b''.join(chunks)


async def _download(
    url: str, *, header: dict = None, tran: int = MAX_TAI, token: bool = True
) -> bytes:
    """Fetch one URL, following redirects one hop at a time and checking the address again at
    every hop.

    The library's `follow_redirects` is NOT used: letting it walk on its own loses the check in
    between, and a redirect is the classic detour (a public domain answering 302 to
    `169.254.169.254` makes the first check worthless).
    """
    import httpx

    target = str(url or '').strip()
    headers = {'User-Agent': 'NAOSO pack fetcher'}
    if token:
        headers.update(header_xac_thuc(target))
    headers.update(header or {})
    if not token:
        headers = _without_auth(headers)
    limits = httpx.Timeout(TOTAL_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(follow_redirects=False, timeout=limits) as client:
        for _ in range(MAX_REDIRECTS + 1):
            kiem_dia_chi(target)
            try:
                async with client.stream('GET', target, headers=headers) as response:
                    status = response.status_code
                    if status in _REDIRECT_CODES:
                        location = response.headers.get('location')
                        if not location:
                            raise LoiTai(
                                _say(
                                    'Máy chủ chuyển hướng nhưng không nói đi đâu',
                                    'The server redirected but did not say where',
                                )
                            )
                        previous_host = httpx.URL(target).host
                        target = str(httpx.URL(target).join(location))
                        if httpx.URL(target).host != previous_host:
                            # A different host drops the Authorization and PRIVATE-TOKEN headers:
                            # forwarding the old host's token to a new one is the classic leak,
                            # since one redirect the other side controls carries it along.
                            headers = _without_auth(headers)
                            if token:
                                headers.update(header_xac_thuc(target))
                        continue
                    if status >= 400:
                        sent_token = any(name in headers for name in _AUTH_HEADERS)
                        raise _refusal(status, sent_token)
                    return await _read_capped(response, tran)
            except httpx.HTTPError as exc:
                kind = type(exc).__name__
                raise LoiTai(_say(f'Không tải được: {kind}', f'Download failed: {kind}')) from exc
    raise LoiTai(_say('Chuyển hướng quá nhiều lần', 'Too many redirects'))


def _host_of(url) -> str:
    return (urlparse(str(url or '')).hostname or '').lower()


def token_cho(url: str) -> str:
    """The token saved for this URL's host, or an empty string.

    Saved per HOST, not per URL: one GitHub token works for every repo it can reach, so asking the
    user to paste it again for each pack would be pointless.

    The token travels in a HEADER and is never put in the URL. In a URL it would end up in a
    child process's argv, in proxy logs and in `Referer` on a redirect, which is why
    `git_brain._redact` exists for the git path."""
    try:
        import config as cfgmod

        host = _host_of(url)
        if not host:
            return ''
        saved = (cfgmod.read_settings().get('packs') or {}).get('tokens') or {}
        return str(saved.get(host) or '')
    except Exception:
        return ''


def header_xac_thuc(url: str) -> dict:
    """Auth header for this host, empty when no token is saved.

    GitHub and GitLab expect different headers, so the host decides; an unknown host gets
    `Authorization: Bearer`, the most common form."""
    secret = token_cho(url)
    if not secret:
        return {}
    if 'gitlab' in _host_of(url):
        return {'PRIVATE-TOKEN': secret}
    return {'Authorization': 'Bearer ' + secret}


def url_zip_github(raw: str) -> str:
    """Turn a few familiar spellings into a direct download URL. Only clear shapes are
    recognised, nothing is guessed.

    Accepts `owner/repo@ref` and GitHub Release links, the two forms people paste most;
    everything else is returned unchanged for `kiem_dia_chi` to judge."""
    text = str(raw or '').strip()
    if not text:
        raise LoiTai(_say('Chưa nhập địa chỉ', 'No address entered'))
    if text.startswith('https://'):
        return text
    plain = '/' in text and '://' not in text and ' ' not in text
    if plain:
        repo, _, ref = text.partition('@')
        if repo.count('/') == 1:
            return f'https://codeload.github.com/{repo}/zip/refs/heads/{ref or "main"}'
    raise LoiTai(
        _say(
            'Địa chỉ phải là https://, hoặc dạng owner/repository@nhánh',
            'The address must be https://, or of the form owner/repository@branch',
        )
    )
