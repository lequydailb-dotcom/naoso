"""A "/" smuggled into the Host header must NOT get past the login gate.

Run with: python tests/run.py host_header     (no network)

Background: _auth_guard decided whether a route is public from `request.url.path`. Starlette,
however, builds request.url by GLUING "{scheme}://{Host header}{path}" together and parsing it
again, without validating the Host header at all (PYSEC-2026-161). So:

    GET /agents  with  Host: vps-cua-toi.com/static
    -> request.url.path == "/static/agents"  -> the guard sees the public prefix "/static"
    -> the router still picks          /agents -> the real endpoint runs, NO login needed

Measured on this very app (uvicorn with a raw socket, and TestClient too): that request answered
200 with the agent list instead of 401. Every Naota exposed to the Internet (VPS, Docker, any box
with a password) could have its API read and written with a single header.

Two defences, both tested:
  1. The guard asks scope["path"] (the path the ROUTER uses), not url.path.
  2. A malformed Host header is rejected with 400 straight away.
Plus a canary: `request.url.path` must never come back in the two gatekeeping middlewares.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-hosthdr-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'  # turns the login gate on without setting a password

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import web_security  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


client = TestClient(main.app, base_url='http://127.0.0.1:7777')


def status_of(path, host=None):
    headers = {'host': host} if host else None
    return client.get(path, headers=headers).status_code


# Part 1: the login gate stays shut, even when Host carries a public path.
check('not logged in: GET /agents answers 401', status_of('/agents') == 401)

# Demand exactly 401, not merely "not 200": 401 is the signature of DEFENCE ONE (the login guard
# reading scope["path"]). Defence two answers 400 for a bad Host and sits AFTER _auth_guard in the
# middleware stack, so a 400 would mean defence one opened and only defence two held. Both keep
# the request away from the endpoint, but the test has to measure each one on its own.
SMUGGLED_HOSTS = (
    '127.0.0.1:7777/static',  # a prefix listed in _AUTH_PUBLIC_PREFIX
    '127.0.0.1:7777/health',
    '127.0.0.1:7777/static/..',  # sneaking in with a step back
    '127.0.0.1:7777/',  # "/" itself, listed in _AUTH_PUBLIC_EXACT
    '127.0.0.1:7777/auth/login',  # a public route in _AUTH_PUBLIC_EXACT
)
for smuggled in SMUGGLED_HOSTS:
    check(
        f'Host {smuggled!r}: /agents still answers 401 (defence one holds)',
        status_of('/agents', smuggled) == 401,
    )

# Again exactly 401. Accepting "anything but 200" would let the unpatched case pass: the guard has
# already opened and the endpoint returns 422 for a missing field, which looks blocked at a glance.
post_status = client.post(
    '/kanban/task', headers={'host': '127.0.0.1:7777/static'}, json={'title': 'x'}
).status_code
check(
    'a bad Host on POST /kanban/task gets 401 (stopped at the guard, not a 422 from the endpoint)',
    post_status == 401,
)

# Part 2: web_security rejects a malformed Host outright, not just "does not let it through".
MALFORMED_HOSTS = (
    '127.0.0.1:7777/static',
    'a.com@evil.com',
    'a.com\\static',
    'a b.com',
    'a.com?x=1',
    'a.com#f',
)
for bad_host in MALFORMED_HOSTS:
    check(f'host_hop_le({bad_host!r}) is False', web_security.host_hop_le(bad_host) is False)

for good_host in ('127.0.0.1:7777', 'localhost', '[::1]:7777', 'naota.example.com', ''):
    check(f'host_hop_le({good_host!r}) is True', web_security.host_hop_le(good_host) is True)

verdict = web_security.csrf_decision('GET', '127.0.0.1:7777/static', None, True)
check('csrf_decision rejects a bad Host with 400', bool(verdict) and verdict[0] == 400)
check(
    'csrf_decision still lets a normal Host through',
    web_security.csrf_decision('GET', '127.0.0.1:7777', None, True) is None,
)

# Part 3: ordinary public paths are NOT locked by mistake.
check('/health is still open without login', status_of('/health') == 200)
check('/auth/status is still open without login', status_of('/auth/status') == 200)
check('/static/app.js is still open without login', status_of('/static/app.js') == 200)

# Part 4, canary: the gatekeeping middlewares never read request.url.path again.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8', errors='replace')


def function_body(name):
    """Body of an async middleware with comments REMOVED.

    A comment there deliberately mentions 'url.path' to warn future readers; counting comments
    would turn the canary red because of the very warning it wants to keep.
    """
    found = re.search(r'async def ' + name + r'\(request.*?\n(?=\n\n)', main_source, re.S)
    if not found:
        return ''
    code_lines = [row.split('#', 1)[0] for row in found.group(0).split('\n')]
    return '\n'.join(code_lines)


for guard_name in ('_auth_guard', '_csrf_guard'):
    body = function_body(guard_name)
    check(f'the body of {guard_name} could be extracted', bool(body))
    check(
        f'{guard_name} does NOT use request.url.path (it must ask duong_dan_router)',
        'url.path' not in body,
    )

check(
    "duong_dan_router reads scope['path']",
    'scope.get("path")' in main_source or "scope['path']" in main_source,
)

if failed_checks:
    print('\nFAIL:', len(failed_checks), failed_checks)
    raise SystemExit(1)
print('\nOK - host_header_khong_lach_dang_nhap')
