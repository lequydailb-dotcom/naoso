"""A stale saved token no longer breaks Store downloads.
Run it with: python tests/run.py store_download_fallback

Pack installs failed at the download step with "Không tìm thấy tệp ở địa chỉ này (404)" even
though every pack file answered 200. Store downloads send any saved token for the host, and GitHub
replies to an expired or revoked token with 404, as though the file were missing. Store files are
public, so the downloader now repeats the request once with no token.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import sys

import packs_fetch  # noqa: E402

failed_labels = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('PASS' if passed else 'FAIL') + ': ' + label + note)
    if not passed:
        failed_labels.append(label)


class AsyncScope:
    """`async with` support shared by the response and client doubles."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None


class FakeResponse(AsyncScope):
    def __init__(self, status, body=b''):
        self.status_code = status
        self.body = body
        self.headers = {}

    async def aiter_bytes(self, _chunk_size):
        yield self.body


class FakeClient(AsyncScope):
    """Stands in for httpx.AsyncClient; `answer` decides each reply, `requests` logs them."""

    requests = []
    answer = None

    def __init__(self, *_args, **_kwargs):
        """Accepts and ignores whatever httpx.AsyncClient would be given."""

    def stream(self, _method, url, headers=None):
        sent_headers = headers or {}
        FakeClient.requests.append((url, dict(sent_headers)))
        return FakeClient.answer(url, sent_headers)


saved_tokens = {}

packs_fetch.kiem_dia_chi = lambda url: 'ok'  # skip the DNS safety lookup in tests
packs_fetch.httpx = None
import httpx  # noqa: E402

httpx.AsyncClient = FakeClient
packs_fetch.token_cho = lambda url: next(
    (token for host, token in saved_tokens.items() if host in url), ''
)


def download(url):
    """Run one download; return (body, None) on success or (None, error)."""
    FakeClient.requests = []
    try:
        body = asyncio.run(packs_fetch.tai(url))
    except packs_fetch.LoiTai as error:
        return None, error
    return body, None


def use_tokens(**by_host):
    saved_tokens.clear()
    saved_tokens.update(by_host)


def header_sent(index, name):
    return name in FakeClient.requests[index][1]


GITHUB_ZIP = 'https://raw.githubusercontent.com/vuongtex/naota-store/main/dist/naota-crm-1.1.0.zip'
GITHUB_HOST = 'raw.githubusercontent.com'

# Case 1: the saved GitHub token is stale, so GitHub says 404 with it and 200 without it.
use_tokens(**{GITHUB_HOST: 'ghp_stale'})
FakeClient.answer = lambda url, headers: (
    FakeResponse(404) if 'Authorization' in headers else FakeResponse(200, b'ZIP')
)
body, error = download(GITHUB_ZIP)
check(
    'a 404 with a saved token is asked again without it, and succeeds',
    body == b'ZIP' and error is None,
    error,
)
check(
    'the first request carried the token, the second did not',
    len(FakeClient.requests) == 2
    and header_sent(0, 'Authorization')
    and not header_sent(1, 'Authorization'),
)

# Case 2: no token at all, so a genuine 404 is reported after a single request.
use_tokens()
FakeClient.answer = lambda url, headers: FakeResponse(404)
body, error = download(GITHUB_ZIP)
check(
    'a real 404 without a token is reported, and not asked twice',
    error is not None and getattr(error, 'status', None) == 404 and len(FakeClient.requests) == 1,
    (error, FakeClient.requests),
)

# Case 3: a valid token works on the first try and is not dropped.
saved_tokens[GITHUB_HOST] = 'ghp_good'
FakeClient.answer = lambda url, headers: FakeResponse(200, b'OK')
body, error = download(GITHUB_ZIP)
check(
    'a working token is used once and kept',
    body == b'OK' and len(FakeClient.requests) == 1 and header_sent(0, 'Authorization'),
)

# Case 4: GitLab answers a stale token with 403; that is retried without the token as well.
use_tokens(**{'gitlab.com': 'glpat_stale'})
FakeClient.answer = lambda url, headers: (
    FakeResponse(403) if 'PRIVATE-TOKEN' in headers else FakeResponse(200, b'GL')
)
body, error = download('https://gitlab.com/example/naota-store/-/raw/main/dist/x.zip')
check('a 403 with a GitLab token is asked again without it', body == b'GL', error)

if failed_labels:
    print('\nFAILED:', ', '.join(failed_labels))
    sys.exit(1)
print('\nOK - test_store_download_fallback: all passed')
