"""Prompt-cache keep-warm: a Claude Code chat gets pinged only when the switch is on, only inside
its window, never while busy, and pinging stops after a cold ping or a usage limit.

Run:
    python tests/run.py cache_keepwarm
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio

import cache_keepwarm as ck  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


now = [1_000_000.0]
switch = {'on': False}
busy_chats = set()
BIG_PREFIX = 60000


def advance(seconds=None):
    now[0] += ck.PING_AFTER_S + 1 if seconds is None else seconds


class PingEngine:
    """Answers warm_ping() with a fixed reply and counts the calls."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    async def warm_ping(self):
        self.calls += 1
        return dict(self.reply)


keeper = ck.KeepWarm(
    enabled=lambda: switch['on'],
    window_min=lambda: 120,
    busy=lambda key: key in busy_chats,
    now=lambda: now[0],
)
hot = PingEngine({'ok': True, 'cache_read': 60000, 'cache_write': 50})


async def scheduling():
    keeper.note_turn('s1', hot, prefix_tokens=BIG_PREFIX)
    advance()
    pinged = await keeper.tick()
    check('off by default: nothing pinged', pinged == 0 and hot.calls == 0)
    switch['on'] = True
    busy_chats.add('s1')
    check('busy chat not pinged', await keeper.tick() == 0)
    busy_chats.discard('s1')
    pinged = await keeper.tick()
    check('due chat pinged once', pinged == 1 and hot.calls == 1)
    check('not again right away', await keeper.tick() == 0)
    advance()
    pinged = await keeper.tick()
    check('pinged again after the interval', pinged == 1 and hot.calls == 2)
    advance(121 * 60)
    pinged = await keeper.tick()
    check('window over: no more pings', pinged == 0 and 's1' not in keeper.windows)


async def stopping():
    cold = PingEngine({'ok': True, 'cache_read': 0, 'cache_write': 60000})
    keeper.note_turn('s2', cold, prefix_tokens=BIG_PREFIX)
    advance()
    await keeper.tick()
    advance()
    pinged = await keeper.tick()
    check('cold ping stops the window', pinged == 0 and cold.calls == 1)

    limited = PingEngine({'ok': False, 'limit': True, 'reason': 'usage limit'})
    keeper.note_turn('s3', limited, prefix_tokens=BIG_PREFIX)
    other = PingEngine({'ok': True, 'cache_read': 1, 'cache_write': 0})
    keeper.note_turn('s4', other, prefix_tokens=BIG_PREFIX)
    advance()
    await keeper.tick()
    advance()
    check(
        'usage limit stops every window',
        keeper.limited_until_real and await keeper.tick() == 0,
    )
    keeper.note_turn('s5', hot, prefix_tokens=BIG_PREFIX)
    check('a real message lifts the limit stop', not keeper.limited_until_real)


async def small_and_rules():
    tiny = PingEngine({'ok': True, 'cache_read': 1, 'cache_write': 0})
    keeper.note_turn('s6', tiny, prefix_tokens=500)
    advance()
    await keeper.tick()
    check('small prefix not worth a ping', tiny.calls == 0)
    warm_cases = [((1000, 50), True), ((1000, 500), False), ((0, 0), False)]
    check('warm rule', all(bool(ck.ping_was_warm(*args)) == want for args, want in warm_cases))
    report = keeper.status()
    check('status reports', report['enabled'] is True and isinstance(report['recent'], list))


async def run_all():
    await scheduling()
    await stopping()
    await small_and_rules()


asyncio.run(run_all())

import main as app_main  # noqa: E402
from _paths import moi_duong_dan  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

check('keep-warm off by default', app_main._KEEPWARM.enabled() is False)
check('routes registered', '/cache-keepwarm' in moi_duong_dan(app_main.app))
client = TestClient(app_main.app, base_url='http://127.0.0.1:8080')
saved = client.post('/cache-keepwarm', json={'enabled': True, 'window_min': 5}).json()
check(
    'switch on, window clamped to 30 minutes',
    saved.get('enabled') is True and saved.get('window_min') == 30,
)
check('status reflects the switch', client.get('/cache-keepwarm').json()['enabled'] is True)
client.post('/cache-keepwarm', json={'enabled': False})


def source(name):
    return (ROOT / 'server' / name).read_text(encoding='utf-8')


# Since 2026-11-22 "subscription" also means a plan signed in with a long-lived token
# (claude_auth.on_plan); a chat billed to an API key is still never kept warm.
main_py = source('main.py')
noted_on_plan = 'if claude_auth.on_plan():\n                cli.session_id = run.thread_id'
check(
    'only subscription chats are noted',
    noted_on_plan in main_py and '_KEEPWARM.note_turn(t.sid, cli' in main_py,
)
engine_py = source('claude_sdk_engine.py')
needles = ('fork_session = True', 'no-session-persistence', 'PermissionResultDeny', 'max_turns = 1')
check('ping forks without saving and denies tools', all(n in engine_py for n in needles))

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
