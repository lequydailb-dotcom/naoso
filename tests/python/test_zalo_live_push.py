"""Personal Zalo accounts are read when naota-zalo signals a message, not by a timer (2026-11-10).

    python tests/run.py zalo_live_push      (offline, the MCP is faked)

The owner's words on 10/11/2026: "when a message arrives, send it over; do not scan on a timer, some
days there is no message at all." Since naota-zalo 1.10.0 a wake-up is POSTed to /zalo/push. The read
loop reads as soon as one arrives and leaves a pushing account with nothing pending completely alone.

The contract:
  1. zalo_push hands each connection two variables and a per-process token, and reports `active` only
     for the live MCP session.
  2. An account that never pushes is still read on every tick, as before.
  3. A pushing account with nothing pending is NOT read, and the loop does not tick at all: it sleeps
     until woken. Only a turn on hold (released by time) keeps it ticking, until that turn is gone.
  4. A wake-up is read straight away (well within one tick); one that lands mid-read causes exactly
     one more read.
  5. When a pushing account's process exits, the exit listener wakes the loop and the read that
     follows restarts naota-zalo. A bot taking or leaving its post and a saved connection also wake it.
  6. /zalo/push only accepts local requests with this process's bearer; an unknown connection leaves
     no trace.
  7. `NAOTA_ZALO_PUSH=0` turns the whole thing off.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpush-')
os.environ.pop('NAOTA_ZALO_PUSH', None)
os.environ['NAOTA_PORT'] = '7791'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_client  # noqa: E402
import mcp_store  # noqa: E402
import zalo_push  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(name, cond, extra=None):
    detail = f'  [{extra}]' if not cond and extra is not None else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def push_module_alone():
    """Part 1: zalo_push by itself. Returns this process's token for the route checks."""
    variables = zalo_push.env_for('zalo 1/a')
    check(
        'the URL targets this machine and carries the connection, escaped',
        variables.get('NAOTA_ZALO_PUSH_URL') == 'http://127.0.0.1:7791/zalo/push?conn=zalo%201%2Fa',
        variables,
    )
    check(
        'the token is long and the same on every call (the session identity must not move)',
        len(variables.get('NAOTA_ZALO_PUSH_TOKEN', '')) >= 32
        and zalo_push.env_for('zalo 1/a') == variables,
    )
    check('an empty connection id gives no variables', zalo_push.env_for('') == {})
    token = variables['NAOTA_ZALO_PUSH_TOKEN']
    check(
        "this process's bearer passes, in either case",
        zalo_push.token_ok('Bearer ' + token) and zalo_push.token_ok('bearer ' + token),
    )
    check(
        'a wrong token, an empty one and a token without Bearer are all refused',
        not any(zalo_push.token_ok(value) for value in ('Bearer nope', '', token)),
    )

    zalo_push.forget()
    check(
        'before any wake-up: not active and nothing pending',
        not zalo_push.active('c1', 5) and not zalo_push.pending('c1') and not zalo_push.take('c1'),
    )
    entry = zalo_push.note(
        'c1', {'events': ['ready', 'bogus'], 'version': '1.10.0', 'connected': True}, epoch=5
    )
    check(
        "the wake-up is stored under the live session's epoch",
        entry['epoch'] == 5
        and entry['events'] == ['ready']
        and entry['version'] == '1.10.0'
        and entry['connected'] is True
        and entry['pending'],
    )
    check(
        'it counts as active for that one session only',
        zalo_push.active('c1', 5)
        and not zalo_push.active('c1', 6)
        and not zalo_push.active('c1', 0)
        and not zalo_push.active('other', 5),
    )
    check(
        'take returns the pending wake-up a single time',
        zalo_push.take('c1') and not zalo_push.take('c1') and not zalo_push.pending('c1'),
    )
    os.environ['NAOTA_ZALO_PUSH'] = '0'
    check(
        'NAOTA_ZALO_PUSH=0: no variables and never active',
        zalo_push.env_for('c1') == {} and not zalo_push.active('c1', 5),
    )
    os.environ.pop('NAOTA_ZALO_PUSH')

    store_source = (ROOT / 'server' / 'mcp_store.py').read_text(encoding='utf-8')
    check(
        'the variables are added where every caller resolves a connection (stdio zalo only)',
        "if conn.get('connector_id') == 'zalo' and (conn.get('transport') or 'http') == 'stdio':\n"
        '        _add_zalo_push_env(env, conn)'
        in store_source
        and "zalo_push.env_for(conn['id'])" in store_source,
    )
    return token


push_token = push_module_alone()

# ---- Parts 2 to 5: the real read loop, with very short ticks --------------------------------------
ACCOUNT = {'id': 'zalo-1', 'label': 'Zalo một', 'connector_id': 'zalo'}
TICK = 0.2
reads = []  # time of every read
flushes = {'khach': 0, 'chu': 0}
NO_FLUSHES = {'khach': 0, 'chu': 0}
fake_session = {'alive': True, 'epoch': 3, 'during_read': None}
passes = {'count': 0}


async def fake_read(conn):
    reads.append(time.time())
    side_effect = fake_session['during_read']
    fake_session['during_read'] = None
    if side_effect:
        side_effect()
    await asyncio.sleep(0.01)
    return {'moi': 0, 'trung': 0}


def settings_per_pass():
    passes['count'] += 1  # the loop loads its settings once per pass, so this counts the passes
    return {'zalo-1': True}


def flush_counter(kind):
    def flush(cid, luc=None):
        flushes[kind] += 1
        return 0

    return flush


REPLACED = (
    'doc_mot_lan',
    '_ket_noi',
    '_cau_hinh',
    'push_active',
    '_epoch',
    '_history_turn',
    '_soi_tranh_phien',
    '_nhan_loi_moi',
    'xa_hang_cho',
    'xa_cho_chu',
    'NHIP',
    'NHIP_NHANH',
)
saved_attributes = {name: getattr(zc, name) for name in REPLACED}
genuine_push_active = zc.push_active
zc.doc_mot_lan = fake_read
zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._cau_hinh = settings_per_pass
zc._epoch = lambda conn: fake_session['epoch'] if fake_session['alive'] else 0
zc.push_active = lambda cid: fake_session['alive'] and zalo_push.active(cid, fake_session['epoch'])
zc._history_turn = lambda conn, tt, now=None: None
zc._soi_tranh_phien = lambda conn: None
zc._nhan_loi_moi = lambda conn: None
zc.xa_hang_cho = flush_counter('khach')
zc.xa_cho_chu = flush_counter('chu')
zc.NHIP = TICK
zc.NHIP_NHANH = 0.05


def counters():
    return len(reads), passes['count']


async def from_timer_to_push():
    # Part 2: with no wake-up ever received the account is read on the timer.
    await asyncio.sleep(TICK * 4.5)
    timer_reads = len(reads)
    check('an account that never pushes is read on every tick', 4 <= timer_reads <= 7, timer_reads)
    check(
        'on the timer the read releases held turns, the idle pass does not',
        flushes == NO_FLUSHES,
        flushes,
    )

    # Parts 3 and 4: the first wake-up ("ready") makes it a pushing account, one read, then silence.
    woken_at = time.time()
    reply = zc.on_push('zalo-1', {'events': ['ready'], 'version': '1.10.0', 'connected': True})
    check(
        'a wake-up for a known connection is accepted', reply == {'ok': True, 'known': True}, reply
    )
    await asyncio.sleep(0.08)
    check(
        'that wake-up is read immediately, well inside one tick',
        len(reads) == timer_reads + 1 and reads[-1] - woken_at < TICK / 2,
        (len(reads) - timer_reads, reads[-1] - woken_at),
    )
    reads_before, passes_before = counters()
    await asyncio.sleep(TICK * 6)
    check(
        'a pushing account with nothing pending is never read',
        len(reads) == reads_before,
        len(reads) - reads_before,
    )
    check(
        'and the loop does not even run: no tick without work',
        passes['count'] == passes_before,
        passes['count'] - passes_before,
    )
    check('nothing on hold, so nothing is flushed', flushes == NO_FLUSHES, flushes)

    woken_at = time.time()
    zc.on_push('zalo-1', {'events': ['messages'], 'cursor': 9})
    await asyncio.sleep(0.08)
    check(
        'a message wake-up causes one immediate read',
        len(reads) == reads_before + 1 and reads[-1] - woken_at < TICK / 2,
        (len(reads) - reads_before, reads[-1] - woken_at),
    )

    # A wake-up that lands DURING a read must trigger one more read instead of being lost.
    reads_before = len(reads)
    fake_session['during_read'] = lambda: zc.on_push(
        'zalo-1', {'events': ['messages'], 'cursor': 10}
    )
    zc.on_push('zalo-1', {'events': ['messages'], 'cursor': 9})
    await asyncio.sleep(0.15)
    check(
        'a wake-up during a read is followed by exactly one extra read',
        len(reads) == reads_before + 2,
        len(reads) - reads_before,
    )
    passes_before = passes['count']
    await asyncio.sleep(TICK * 3)
    check(
        'afterwards the loop sleeps again',
        len(reads) == reads_before + 2 and passes['count'] == passes_before,
        (len(reads) - reads_before, passes['count'] - passes_before),
    )


async def held_turns_keep_ticking():
    # A turn put on hold from outside the loop: ticks continue only until it is released.
    reads_before = len(reads)
    zc._xep_cho('zalo-1', {'external_chat_id': 'u9', 'created_at': time.time(), 'text': 'alo'})
    check('the held turn is in the queue', ('zalo-1', 'u9') in zc._GOM)
    await asyncio.sleep(0.3)
    check(
        'a held turn makes the loop tick and flush without reading',
        flushes['khach'] >= 2 and len(reads) == reads_before,
        (flushes, len(reads) - reads_before),
    )
    zc._GOM.clear()  # the turn is released
    await asyncio.sleep(0.15)
    passes_before = passes['count']
    flushes_before = dict(flushes)
    await asyncio.sleep(TICK * 3)
    check(
        'with the turn released the loop goes back to sleep',
        passes['count'] == passes_before and flushes == flushes_before,
        (passes['count'] - passes_before, flushes),
    )

    zc._giu_cho_chu(
        'zalo-1', {'external_chat_id': 'u7', 'created_at': time.time(), 'text': 'anh ơi'}
    )
    await asyncio.sleep(TICK * 2.5)
    check(
        'a turn held for the owner keeps the loop ticking at the normal interval',
        flushes['chu'] > flushes_before['chu'],
        flushes,
    )
    zc._CHO_CHU.clear()
    await asyncio.sleep(TICK * 1.5)


def run_save_hooks():
    for hook in list(mcp_store.ON_SAVE):
        hook()


async def other_wake_ups():
    # Anything that hands the loop new work wakes it immediately.
    triggers = (
        ('a bot taking its post', lambda: zc.dang_ky_bot('zalo-9', object())),
        ('a bot leaving its post', lambda: zc.huy_dang_ky_bot('zalo-9')),
        ('a connection saved on the Connections page', run_save_hooks),
    )
    for label, trigger in triggers:
        await asyncio.sleep(0.05)
        passes_before = passes['count']
        trigger()
        await asyncio.sleep(0.05)
        check(
            f'{label} wakes the loop',
            passes['count'] > passes_before,
            passes['count'] - passes_before,
        )
    check(
        'the loop listens for saved connections and for MCP processes that exit',
        zc.wake in mcp_store.ON_SAVE and zc._on_mcp_exit in mcp_client.STDIO_EXIT_LISTENERS,
    )


async def process_ends_and_restarts():
    # Part 5: the exit listener wakes the loop, which reads at once and so restarts naota-zalo.
    await asyncio.sleep(0.1)
    reads_before = len(reads)
    fake_session['alive'] = False
    ended_at = time.time()
    for listener in list(mcp_client.STDIO_EXIT_LISTENERS):
        listener('zalo-1')
    await asyncio.sleep(0.08)
    check(
        'a pushing account whose process ended is read at once rather than on a tick',
        len(reads) >= reads_before + 1 and reads[reads_before] - ended_at < TICK / 2,
        (len(reads) - reads_before, reads[-1] - ended_at),
    )
    passes_before = passes['count']
    zc._on_mcp_exit('some-other-mcp')
    await asyncio.sleep(0.05)
    check(
        'the exit of some other MCP process leaves the Zalo loop asleep',
        passes['count'] == passes_before,
        passes['count'] - passes_before,
    )
    # Restarted: a new session that has not pushed anything yet.
    fake_session['alive'] = True
    fake_session['epoch'] = 4
    reads_before = len(reads)
    await asyncio.sleep(TICK * 2.5)
    check(
        'the restarted process is read on the timer until it sends its own wake-up',
        len(reads) >= reads_before + 2,
        len(reads) - reads_before,
    )
    zc.on_push('zalo-1', {'events': ['ready']})
    await asyncio.sleep(0.1)
    reads_before, passes_before = counters()
    await asyncio.sleep(TICK * 3)
    check(
        'after that wake-up it is a pushing account again: no reads, no ticks',
        len(reads) == reads_before and passes['count'] == passes_before,
        (len(reads) - reads_before, passes['count'] - passes_before),
    )

    reply = zc.on_push('no-such-conn', {'events': ['messages']})
    check(
        'a wake-up for an unknown connection stores nothing',
        reply == {'ok': True, 'known': False} and zalo_push.state('no-such-conn') == {},
        (reply, zalo_push.state('no-such-conn')),
    )


async def loop_scenarios():
    zalo_push.forget()
    zc._TT.clear()
    zc._GOM.clear()
    zc._CHO_CHU.clear()
    zc.start()
    try:
        await from_timer_to_push()
        await held_turns_keep_ticking()
        await other_wake_ups()
        await process_ends_and_restarts()
    finally:
        zc.stop()
        zc._GOM.clear()
        zc._CHO_CHU.clear()
        zc._BOTS.pop('zalo-9', None)


asyncio.run(loop_scenarios())
for name, value in saved_attributes.items():
    setattr(zc, name, value)

check(
    "without a live MCP session no account is 'pushing' (the genuine check)",
    genuine_push_active('zalo-1') is False,
)

# ---- Part 6: the HTTP route ----------------------------------------------------------------------
import main  # noqa: E402


class FakeRequest:
    def __init__(self, host='127.0.0.1', auth='', body=b'{}', headers=None):
        self.client = type('C', (), {'host': host})()
        self.headers = {'authorization': auth, **(headers or {})}
        self._payload = body

    async def body(self):
        return self._payload


delivered = []
genuine_on_push = zc.on_push
zc.on_push = lambda conn, body: delivered.append((conn, body)) or {'ok': True, 'known': True}


def post_wake(conn='zalo-1', **request_fields):
    response = asyncio.run(main.zalo_push_wake(FakeRequest(**request_fields), conn=conn))
    return getattr(response, 'status_code', 200), response


def status_only(**request_fields):
    return post_wake(**request_fields)[0]


bearer = 'Bearer ' + push_token
try:
    payload = json.dumps({'events': ['messages'], 'cursor': 3}).encode()
    status, response = post_wake(auth=bearer, body=payload)
    check(
        "a local call with this process's bearer reaches the loop",
        status == 200
        and response == {'ok': True, 'known': True}
        and delivered == [('zalo-1', {'events': ['messages'], 'cursor': 3})],
        (status, delivered),
    )
    delivered.clear()
    check(
        'without the right bearer: 401 and nothing delivered',
        status_only(auth='') == 401 and status_only(auth='Bearer wrong') == 401 and not delivered,
    )
    check(
        'from another machine: 403 whatever the bearer',
        status_only(host='203.0.113.9', auth=bearer) == 403 and not delivered,
    )
    check(
        'via a tunnel or proxy on this machine: 403',
        status_only(auth=bearer, headers={'x-forwarded-for': '203.0.113.9'}) == 403
        and not delivered,
    )
    check(
        'a body above the size limit is refused',
        status_only(auth=bearer, body=b'x' * (main.ZALO_PUSH_MAX_BODY + 1)) == 413
        and not delivered,
    )
    status = status_only(auth=bearer, body=b'not json')
    check(
        'a body that is not JSON is treated as an empty wake-up',
        status == 200 and delivered == [('zalo-1', {})],
        delivered,
    )
finally:
    zc.on_push = genuine_on_push
check(
    'the route needs no session cookie because it checks callers itself',
    '/zalo/push' in main._AUTH_PUBLIC_EXACT,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
