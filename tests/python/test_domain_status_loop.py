"""GET /domain/status must never hold up the server.

Run: python tests/run.py domain_status_loop   (no network: every lookup is a slow fake)

The bug report read "Bị mất kết nối khi 1 người khác truy cập vào naota ở máy khác". Every
dashboard load calls /domain/status (loadExtras in branding.js), and that route used to look up
the server's public IP (three HTTPS services, each with DNS and a 4 s timeout, failures never
cached) and resolve the saved domain right ON THE EVENT LOOP. On a box with slow DNS or slow
outgoing HTTPS, one visitor could freeze everyone for 12 to 24 s: in Playwright the other tab's
ping went unanswered past its 20 s wait and the socket dropped with code "ping". This file pins:

1. while /domain/status waits on slow lookups, the event loop keeps running, so other pages
   still get their pong;
2. a failed public IP lookup is remembered for a while, so the next visitors skip it;
3. pages that open at the same moment share a single lookup.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import os
import socket
import sys
import time
import urllib.request
from collections import Counter
from tempfile import mkdtemp
from threading import Lock

os.environ.update(
    NAOTA_STATE_DIR=mkdtemp(prefix='naota-domain-loop-test-'), NAOTA_REQUIRE_LOGIN='0'
)
for unwanted in ('NAOTA_ADMIN_PASSWORD', 'NAOTA_DEPLOY_TARGET'):
    os.environ.pop(unwanted, None)

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import httpx  # noqa: E402
import config  # noqa: E402
import main  # noqa: E402
import routes.domain as domain_routes  # noqa: E402

failures = []


def expect(name, cond, detail=''):
    note = f'  ({detail})' if detail and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{note}")
    if not cond:
        failures.append(name)


# How long every fake lookup sleeps. The old route did three IP lookups and one DNS lookup, all on
# the loop.
LOOKUP_S = 0.4
SAVED_DOMAIN_IP = '203.0.113.7'
calls = Counter()
calls_lock = Lock()


def slow(kind, outcome):
    """A blocking fake that counts its calls, sleeps LOOKUP_S, then runs `outcome`."""

    def fake(*args, **kwargs):
        with calls_lock:
            calls[kind] += 1
        time.sleep(LOOKUP_S)
        return outcome()

    return fake


def unreachable():
    raise OSError('network unreachable (test)')


async def https_probe_unreachable(domain, hostinger=False):
    return False, 'test', 'unreachable'


def reset_ip_cache(ip=None, ts=0.0):
    domain_routes._PUBLIC_IP_CACHE.update(ip=ip, ts=ts, miss_ts=0.0)


urllib.request.urlopen = slow('urlopen', unreachable)
socket.gethostbyname = slow('dns', lambda: SAVED_DOMAIN_IP)
domain_routes._probe_https = https_probe_unreachable
config.update_settings({'domain': {'custom': 'naota.example.com'}})


async def hit_status(concurrent_requests):
    """Fire several /domain/status requests together and report the worst event-loop stall.

    A ticker wakes up every 20 ms; a gap much longer than that means the loop was blocked."""
    stalls = []
    finished = asyncio.Event()

    async def watch_loop():
        last = time.monotonic()
        while not finished.is_set():
            await asyncio.sleep(0.02)
            stalls.append(time.monotonic() - last)
            last += stalls[-1]

    watcher = asyncio.create_task(watch_loop())
    transport = httpx.ASGITransport(app=main.app, client=('127.0.0.1', 50000))
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:7777') as client:
        requests = (client.get('/domain/status') for _ in range(concurrent_requests))
        replies = await asyncio.gather(*requests)
    finished.set()
    await watcher
    return replies, max(stalls, default=0.0)


def ip_lookups_during(concurrent_requests):
    """Run hit_status and also say how many IP lookups it caused."""
    start = calls['urlopen']
    replies, worst = asyncio.run(hit_status(concurrent_requests))
    return replies, worst, calls['urlopen'] - start


# 1. Lookups that are slow and fail: the route still answers and the loop keeps running.
reset_ip_cache()
replies, worst = asyncio.run(hit_status(1))
first = replies[0]
status = first.json()
expect(
    '/domain/status answers while the lookups fail',
    first.status_code == 200 and status.get('server_ip') is None,
    first.text[:200],
)
expect('the saved domain is still resolved', status.get('dns_ip') == SAVED_DOMAIN_IP, status)
blocking_total = LOOKUP_S * 4  # three IP services plus the DNS lookup, back to back
expect(
    f'the event loop keeps turning during slow lookups (longest stall {worst:.2f}s, lookups take '
    f'{blocking_total:.1f}s)',
    worst < LOOKUP_S,
    f'{worst:.2f}s',
)

# 2. A lookup that just failed is not paid for again by the next visitor.
replies, worst, extra = ip_lookups_during(1)
expect(
    'the next visitor does not repeat a lookup that just failed',
    extra == 0,
    f'{extra} more requests',
)

# 3. Three pages at once share one round of lookups.
reset_ip_cache()
replies, worst, extra = ip_lookups_during(3)
expect(
    'three pages opened together cost one round of lookups (3 services)',
    extra == 3,
    f'{extra} requests',
)
expect('and none of them stalls the loop', worst < LOOKUP_S, f'{worst:.2f}s')

# A lookup that worked is still cached, as before.
reset_ip_cache(ip='198.51.100.4', ts=time.time())
replies, worst, extra = ip_lookups_during(1)
expect(
    'a found address is served from the cache',
    replies[0].json().get('server_ip') == '198.51.100.4' and extra == 0,
    replies[0].text[:200],
)

if failures:
    print(f'\n{len(failures)} FAIL')
    raise SystemExit(1)
print('\nOK - test_domain_status_loop: all pass')
