"""GET /domain/status must never block the server.

    python tests/run.py domain_status_loop      (no network: lookups are replaced by slow fakes)

The report: "Bị mất kết nối khi 1 người khác truy cập vào naota ở máy khác". Each dashboard load
calls /domain/status (branding.js loadExtras), and the route used to look up the server's
public IP (three HTTPS services, DNS plus a 4 s timeout each, failures not cached) and resolve
the saved domain ON THE EVENT LOOP. On a server with slow DNS or slow outbound HTTPS, a single
visitor froze everything for 12 to 24 s (Playwright showed the other tab's ping going
unanswered past its 20 s wait, then dropping with code "ping"). Locked in here:

1. the event loop keeps turning while /domain/status waits on slow lookups, so other pages
   still get their pong;
2. a failed public IP lookup is remembered for a while, so later visitors skip it;
3. pages opened at the same moment share one lookup.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.request

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-domain-loop-test-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '0'
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
os.environ.pop('NAOTA_DEPLOY_TARGET', None)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402
import config as c  # noqa: E402
import main  # noqa: E402
import routes.domain as dom  # noqa: E402

_failures = []


def expect(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  ({detail})' if detail and not cond else ''))
    if not cond:
        _failures.append(name)


# Seconds each fake lookup sleeps. The old route ran three IP lookups plus the DNS one on the loop.
LOOKUP_S = 0.4
SAVED_DOMAIN_IP = '203.0.113.7'
lookup_counts = {'urlopen': 0, 'dns': 0}
_count_lock = threading.Lock()


def count_lookup(kind):
    with _count_lock:
        lookup_counts[kind] += 1


def slow_failing_urlopen(url, timeout=None, **kw):
    count_lookup('urlopen')
    time.sleep(LOOKUP_S)
    raise OSError('network unreachable (test)')


def slow_gethostbyname(name):
    count_lookup('dns')
    time.sleep(LOOKUP_S)
    return SAVED_DOMAIN_IP


async def https_probe_unreachable(domain, hostinger=False):
    return False, 'test', 'unreachable'


def reset_ip_cache(ip=None, ts=0.0):
    dom._PUBLIC_IP_CACHE.update(ip=ip, ts=ts, miss_ts=0.0)


urllib.request.urlopen = slow_failing_urlopen
socket.gethostbyname = slow_gethostbyname
dom._probe_https = https_probe_unreachable
c.update_settings({'domain': {'custom': 'naota.example.com'}})


async def hit_status(concurrent_requests):
    """Send several /domain/status requests at once and measure the worst event-loop stall.

    A ticker wakes every 20 ms; any gap much longer than that means something blocked the loop.
    """
    gaps = []
    done = asyncio.Event()

    async def ticker():
        previous = time.monotonic()
        while not done.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            gaps.append(now - previous)
            previous = now

    ticking = asyncio.create_task(ticker())
    transport = httpx.ASGITransport(app=main.app, client=('127.0.0.1', 50000))
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:7777') as client:
        replies = await asyncio.gather(
            *[client.get('/domain/status') for _ in range(concurrent_requests)]
        )
    done.set()
    await ticking
    return replies, max(gaps or [0.0])


def urlopen_calls_during(concurrent_requests):
    before = lookup_counts['urlopen']
    replies, worst_stall = asyncio.run(hit_status(concurrent_requests))
    return replies, worst_stall, lookup_counts['urlopen'] - before


# 1. Slow failing lookups: the route answers and the loop keeps turning.
reset_ip_cache()
replies, worst_stall = asyncio.run(hit_status(1))
status = replies[0].json()
expect(
    '/domain/status answers while the lookups fail',
    replies[0].status_code == 200 and status.get('server_ip') is None,
    replies[0].text[:200],
)
expect('the saved domain is still resolved', status.get('dns_ip') == SAVED_DOMAIN_IP, status)
expect(
    f'the event loop keeps turning during slow lookups (longest stall {worst_stall:.2f}s, lookups take '
    f'{LOOKUP_S * 3 + LOOKUP_S:.1f}s)',
    worst_stall < LOOKUP_S,
    f'{worst_stall:.2f}s',
)

# 2. The next visitor does not pay again for a lookup that just failed.
replies, worst_stall, extra_calls = urlopen_calls_during(1)
expect(
    'the next visitor does not repeat a lookup that just failed',
    extra_calls == 0,
    f'{extra_calls} more requests',
)

# 3. Three pages at once share a single round of lookups.
reset_ip_cache()
replies, worst_stall, extra_calls = urlopen_calls_during(3)
expect(
    'three pages opened together cost one round of lookups (3 services)',
    extra_calls == 3,
    f'{extra_calls} requests',
)
expect('and none of them stalls the loop', worst_stall < LOOKUP_S, f'{worst_stall:.2f}s')

# A successful lookup is still cached as before.
reset_ip_cache(ip='198.51.100.4', ts=time.time())
replies, worst_stall, extra_calls = urlopen_calls_during(1)
expect(
    'a found address is served from the cache',
    replies[0].json().get('server_ip') == '198.51.100.4' and extra_calls == 0,
    replies[0].text[:200],
)

if _failures:
    print(f'\n{len(_failures)} FAIL')
    sys.exit(1)
print('\nOK - test_domain_status_loop: all pass')
