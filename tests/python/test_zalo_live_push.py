"""Personal Zalo: an account is read when naota-zalo reports a message, not on a timer (2026-11-10).

    python tests/run.py zalo_live_push      (no network, fake MCP)

The owner, 10/11/2026: "when a message arrives, send it over; do not scan on a timer, some days
there is no message at all." naota-zalo 1.10.0 POSTs a wake-up to /zalo/push; the read loop reads
right away on a wake-up, and makes no naota-zalo call for a pushing account with nothing pending.

What is promised:
  1. zalo_push: two variables per connection, a per-process token, and `active` only for the live
     MCP session.
  2. Read loop: an account that does not push is read every tick, exactly as before.
  3. A pushing account with nothing pending is NOT read and the loop does not tick at all: it
     sleeps until woken. It ticks only while a turn is on hold (released by time), and stops once
     that turn is released.
  4. A wake-up is read at once (well inside one tick); a wake-up arriving during a read causes one
     more read.
  5. A pushing account whose process ended is read at once (the exit listener wakes the loop, and
     that read restarts naota-zalo). A bot taking or leaving its post, and a saved connection, also
     wake the loop.
  6. /zalo/push: local requests carrying this process's bearer only; an unknown connection records
     nothing.
  7. `NAOTA_ZALO_PUSH=0` switches all of it off.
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
    suffix = '' if cond or extra is None else f'  [{extra}]'
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


# ------------------------------------------------------------
# 1. zalo_push on its own
# ------------------------------------------------------------
push_env = zalo_push.env_for('zalo 1/a')
check(
    'the URL points at this machine and names the connection (escaped)',
    push_env.get('NAOTA_ZALO_PUSH_URL') == 'http://127.0.0.1:7791/zalo/push?conn=zalo%201%2Fa',
    push_env,
)
check(
    'the token is long and identical on every call (the session identity must stay put)',
    len(push_env.get('NAOTA_ZALO_PUSH_TOKEN', '')) >= 32
    and zalo_push.env_for('zalo 1/a') == push_env,
)
check('no connection id means no variables', zalo_push.env_for('') == {})
push_token = push_env['NAOTA_ZALO_PUSH_TOKEN']
check(
    "this process's bearer is accepted",
    zalo_push.token_ok('Bearer ' + push_token) and zalo_push.token_ok('bearer ' + push_token),
)
check(
    'a wrong, empty or bare token is refused',
    not any(zalo_push.token_ok(value) for value in ('Bearer nope', '', push_token)),
)

zalo_push.forget()
check(
    'nothing known yet: not active, nothing pending',
    not zalo_push.active('c1', 5) and not zalo_push.pending('c1') and not zalo_push.take('c1'),
)
recorded = zalo_push.note(
    'c1', {'events': ['ready', 'bogus'], 'version': '1.10.0', 'connected': True}, epoch=5
)
check(
    "a wake-up is recorded against the live session's epoch",
    recorded['epoch'] == 5
    and recorded['events'] == ['ready']
    and recorded['version'] == '1.10.0'
    and recorded['connected'] is True
    and recorded['pending'],
)
check(
    'it is active for that session only',
    zalo_push.active('c1', 5)
    and not zalo_push.active('c1', 6)
    and not zalo_push.active('c1', 0)
    and not zalo_push.active('other', 5),
)
check(
    'take hands the pending wake-up out once',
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
    'the variables are set where every caller resolves the connection (stdio zalo only)',
    "if conn.get('connector_id') == 'zalo' and (conn.get('transport') or 'http') == 'stdio':\n"
    "        _add_zalo_push_env(env, conn)" in store_source
    and "zalo_push.env_for(conn['id'])" in store_source,
)

# ------------------------------------------------------------
# 2 to 5. The real read loop with tiny ticks
# ------------------------------------------------------------
ACCOUNT = {'id': 'zalo-1', 'label': 'Zalo một', 'connector_id': 'zalo'}
read_times = []
flush_counts = {'khach': 0, 'chu': 0}
mcp_state = {'alive': True, 'epoch': 3, 'during_read': None}
loop_passes = {'count': 0}
NO_FLUSHES = {'khach': 0, 'chu': 0}


async def fake_read(conn):
    read_times.append(time.time())
    hook = mcp_state['during_read']
    mcp_state['during_read'] = None
    if hook:
        hook()
    await asyncio.sleep(0.01)
    return {'moi': 0, 'trung': 0}


def settings_counting_passes():
    loop_passes['count'] += 1  # the loop reads its settings once per pass, so this counts passes
    return {'zalo-1': True}


def counting_flush(kind):
    def flush(cid, luc=None):
        flush_counts[kind] += 1
        return 0

    return flush


PATCHED_NAMES = (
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
originals = {name: getattr(zc, name) for name in PATCHED_NAMES}
real_push_active = zc.push_active
TICK = 0.2
zc.doc_mot_lan = fake_read
zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._cau_hinh = settings_counting_passes
zc._epoch = lambda conn: mcp_state['epoch'] if mcp_state['alive'] else 0
zc.push_active = lambda cid: mcp_state['alive'] and zalo_push.active(cid, mcp_state['epoch'])
zc._history_turn = lambda conn, tt, now=None: None
zc._soi_tranh_phien = lambda conn: None
zc._nhan_loi_moi = lambda conn: None
zc.xa_hang_cho = counting_flush('khach')
zc.xa_cho_chu = counting_flush('chu')
zc.NHIP, zc.NHIP_NHANH = TICK, 0.05


def snapshot():
    return len(read_times), loop_passes['count']


async def timer_then_push():
    # 2. No wake-up has ever arrived: read on the timer, as before.
    await asyncio.sleep(TICK * 4.5)
    timer_reads = len(read_times)
    check('an account that does not push is read every tick', 4 <= timer_reads <= 7, timer_reads)
    check(
        'on the timer, held turns are released by the read and not by the idle pass',
        flush_counts == NO_FLUSHES,
        flush_counts,
    )

    # 3 and 4. The first wake-up ("ready") turns it into a pushing account: one read, then NOTHING.
    pushed_at = time.time()
    reply = zc.on_push('zalo-1', {'events': ['ready'], 'version': '1.10.0', 'connected': True})
    check(
        'a wake-up for a known connection is accepted', reply == {'ok': True, 'known': True}, reply
    )
    await asyncio.sleep(0.08)
    check(
        'the wake-up is read at once, well inside one tick',
        len(read_times) == timer_reads + 1 and read_times[-1] - pushed_at < TICK / 2,
        (len(read_times) - timer_reads, read_times[-1] - pushed_at),
    )
    reads_before, passes_before = snapshot()
    await asyncio.sleep(TICK * 6)
    check(
        'a pushing account with nothing pending is not read at all',
        len(read_times) == reads_before,
        len(read_times) - reads_before,
    )
    check(
        'and the loop itself does not run: no tick while there is nothing to do',
        loop_passes['count'] == passes_before,
        loop_passes['count'] - passes_before,
    )
    check(
        'with nothing on hold nothing is flushed either', flush_counts == NO_FLUSHES, flush_counts
    )

    pushed_at = time.time()
    zc.on_push('zalo-1', {'events': ['messages'], 'cursor': 9})
    await asyncio.sleep(0.08)
    check(
        'a message wake-up means one read, at once',
        len(read_times) == reads_before + 1 and read_times[-1] - pushed_at < TICK / 2,
        (len(read_times) - reads_before, read_times[-1] - pushed_at),
    )

    # A wake-up arriving WHILE a read runs must lead to one more read, not get swallowed by it.
    reads_before = len(read_times)
    mcp_state['during_read'] = lambda: zc.on_push('zalo-1', {'events': ['messages'], 'cursor': 10})
    zc.on_push('zalo-1', {'events': ['messages'], 'cursor': 9})
    await asyncio.sleep(0.15)
    check(
        'a wake-up during a read is followed by exactly one more read',
        len(read_times) == reads_before + 2,
        len(read_times) - reads_before,
    )
    passes_before = loop_passes['count']
    await asyncio.sleep(TICK * 3)
    check(
        'after that the loop is asleep again',
        len(read_times) == reads_before + 2 and loop_passes['count'] == passes_before,
        (len(read_times) - reads_before, loop_passes['count'] - passes_before),
    )


async def held_turns_tick_the_loop():
    # A turn put on hold (from anywhere; here from outside the loop): the loop ticks only until it
    # has been released.
    reads_before = len(read_times)
    zc._xep_cho('zalo-1', {'external_chat_id': 'u9', 'created_at': time.time(), 'text': 'alo'})
    check('a held turn sits in the queue', ('zalo-1', 'u9') in zc._GOM)
    await asyncio.sleep(0.3)
    check(
        'a turn on hold makes the loop tick and flush, without reading',
        flush_counts['khach'] >= 2 and len(read_times) == reads_before,
        (flush_counts, len(read_times) - reads_before),
    )
    zc._GOM.clear()  # released
    await asyncio.sleep(0.15)
    passes_before = loop_passes['count']
    flushes_before = dict(flush_counts)
    await asyncio.sleep(TICK * 3)
    check(
        'once released the loop goes back to sleep',
        loop_passes['count'] == passes_before and flush_counts == flushes_before,
        (loop_passes['count'] - passes_before, flush_counts),
    )

    zc._giu_cho_chu(
        'zalo-1', {'external_chat_id': 'u7', 'created_at': time.time(), 'text': 'anh ơi'}
    )
    await asyncio.sleep(TICK * 2.5)
    check(
        'a turn held for the owner makes the loop tick on the normal interval',
        flush_counts['chu'] > flushes_before['chu'],
        flush_counts,
    )
    zc._CHO_CHU.clear()
    await asyncio.sleep(TICK * 1.5)


async def other_wake_sources():
    # Anything else that gives the loop work wakes it at once.
    wake_sources = (
        ('a bot taking its post', lambda: zc.dang_ky_bot('zalo-9', object())),
        ('a bot leaving its post', lambda: zc.huy_dang_ky_bot('zalo-9')),
        (
            'a connection saved on the Connections page',
            lambda: [hook() for hook in list(mcp_store.ON_SAVE)],
        ),
    )
    for label, trigger in wake_sources:
        await asyncio.sleep(0.05)
        passes_before = loop_passes['count']
        trigger()
        await asyncio.sleep(0.05)
        check(
            f'{label} wakes the loop',
            loop_passes['count'] > passes_before,
            loop_passes['count'] - passes_before,
        )
    check(
        'the loop subscribed to saved connections and to ended MCP processes',
        zc.wake in mcp_store.ON_SAVE and zc._on_mcp_exit in mcp_client.STDIO_EXIT_LISTENERS,
    )


async def process_exit_and_restart():
    # 5. The process died: the exit listener wakes the loop, which reads at once (that read
    # restarts naota-zalo).
    await asyncio.sleep(0.1)
    reads_before = len(read_times)
    mcp_state['alive'] = False
    exited_at = time.time()
    for listener in list(mcp_client.STDIO_EXIT_LISTENERS):
        listener('zalo-1')
    await asyncio.sleep(0.08)
    check(
        'a pushing account whose process ended is read at once, not on a tick',
        len(read_times) >= reads_before + 1 and read_times[reads_before] - exited_at < TICK / 2,
        (len(read_times) - reads_before, read_times[-1] - exited_at),
    )
    passes_before = loop_passes['count']
    zc._on_mcp_exit('some-other-mcp')
    await asyncio.sleep(0.05)
    check(
        "another MCP server's process ending does not wake the Zalo loop",
        loop_passes['count'] == passes_before,
        loop_passes['count'] - passes_before,
    )
    mcp_state['alive'], mcp_state['epoch'] = (
        True,
        4,
    )  # restarted: a fresh session that has not called yet
    reads_before = len(read_times)
    await asyncio.sleep(TICK * 2.5)
    check(
        'the restarted process is read on the timer until its own wake-up arrives',
        len(read_times) >= reads_before + 2,
        len(read_times) - reads_before,
    )
    zc.on_push('zalo-1', {'events': ['ready']})
    await asyncio.sleep(0.1)
    reads_before, passes_before = snapshot()
    await asyncio.sleep(TICK * 3)
    check(
        'after its wake-up it is a pushing account again: no read, no tick',
        len(read_times) == reads_before and loop_passes['count'] == passes_before,
        (len(read_times) - reads_before, loop_passes['count'] - passes_before),
    )

    reply = zc.on_push('no-such-conn', {'events': ['messages']})
    check(
        'a wake-up for an unknown connection records nothing',
        reply == {'ok': True, 'known': False} and zalo_push.state('no-such-conn') == {},
        (reply, zalo_push.state('no-such-conn')),
    )


async def run_loop_scenarios():
    zalo_push.forget()
    zc._TT.clear()
    zc._GOM.clear()
    zc._CHO_CHU.clear()
    zc.start()
    try:
        await timer_then_push()
        await held_turns_tick_the_loop()
        await other_wake_sources()
        await process_exit_and_restart()
    finally:
        zc.stop()
        zc._GOM.clear()
        zc._CHO_CHU.clear()
        zc._BOTS.pop('zalo-9', None)


asyncio.run(run_loop_scenarios())
for name, value in originals.items():
    setattr(zc, name, value)

check(
    "with no live MCP session an account is never 'pushing' (the real check)",
    real_push_active('zalo-1') is False,
)

# ------------------------------------------------------------
# 6. The HTTP route
# ------------------------------------------------------------
import main  # noqa: E402


class StubRequest:
    def __init__(self, host='127.0.0.1', auth='', body=b'{}', headers=None):
        self.client = type('C', (), {'host': host})()
        self.headers = {'authorization': auth, **(headers or {})}
        self._payload = body

    async def body(self):
        return self._payload


forwarded = []
real_on_push = zc.on_push
zc.on_push = lambda conn, body: forwarded.append((conn, body)) or {'ok': True, 'known': True}


def post_push(conn='zalo-1', **request_fields):
    response = asyncio.run(main.zalo_push_wake(StubRequest(**request_fields), conn=conn))
    return getattr(response, 'status_code', 200), response


bearer = 'Bearer ' + push_token
try:
    status, response = post_push(
        auth=bearer, body=json.dumps({'events': ['messages'], 'cursor': 3}).encode()
    )
    check(
        "a local call with this process's bearer reaches the loop",
        status == 200
        and response == {'ok': True, 'known': True}
        and forwarded == [('zalo-1', {'events': ['messages'], 'cursor': 3})],
        (status, forwarded),
    )
    forwarded.clear()
    check(
        'without the bearer: 401 and nothing recorded',
        post_push(auth='')[0] == 401 and post_push(auth='Bearer wrong')[0] == 401 and not forwarded,
    )
    check(
        'from another machine: 403, bearer or not',
        post_push(host='203.0.113.9', auth=bearer)[0] == 403 and not forwarded,
    )
    check(
        'through a tunnel or proxy on this machine: 403',
        post_push(auth=bearer, headers={'x-forwarded-for': '203.0.113.9'})[0] == 403
        and not forwarded,
    )
    check(
        'an oversized body is refused',
        post_push(auth=bearer, body=b'x' * (main.ZALO_PUSH_MAX_BODY + 1))[0] == 413
        and not forwarded,
    )
    status, _ = post_push(auth=bearer, body=b'not json')
    check(
        'a body that is not JSON still counts as an empty wake-up',
        status == 200 and forwarded == [('zalo-1', {})],
        forwarded,
    )
finally:
    zc.on_push = real_on_push
check(
    'the route works without a session cookie (it does its own checks)',
    '/zalo/push' in main._AUTH_PUBLIC_EXACT,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
