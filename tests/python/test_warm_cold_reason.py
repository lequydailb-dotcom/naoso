"""A cold chat turn explains why it was cold, and a thread about to rotate gets its new process early.

From two weeks of real turns: 65% of Claude turns were cold, and the `engine.first_output` event
gave no reason. Replaying the history showed that 38% of all turns were cold because Naota had just
rotated the thread (a new thread never matched the process held for the old one), 13% because the
process had idled out, and 9% were first turns.

What this file holds the code to:
  - warm_pool.take names why it missed (nothing held, idle expired, evicted, config changed,
    process died...);
  - claude_warm separates an ineligible engine from a pool miss and names which fingerprint parts
    changed;
  - for a new thread the fingerprint skips the system prompt text, just as for a resumed one (a
    warm process keeps the prompt it started with), except on the one turn whose context travels
    in the system prompt;
  - swap_recipe closes the idle resumed process first, then opens the new-thread process in the
    same slot (no extra RAM);
  - the forecast of a rotation on the next turn is the real rule, applied one message ahead;
  - main records the reason in the event and asks for the new-thread process when the next turn
    will rotate.

Run the file directly or through tests/run.py.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import asyncio
import dataclasses
import os
import re
import tempfile
import time
import types

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-warm-why-')

import compaction  # noqa: E402
import warm_pool  # noqa: E402

failures = []
LONG_DASHES = '\u2013\u2014'
# Long enough for a background prewarm or swap to open its fake process.
START_WAIT_S = 0.05
# A prewarm that is still starting when the owner sends, and the wait until it has finished.
SLOW_START_S = 0.2
SLOW_START_DONE_S = 0.3


def check(name, cond, detail=None):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + ('' if detail is None else f'  -> {detail!r}'))
    failures.append(name)


def set_budget(megabytes):
    """400 MB leaves room for exactly one Claude process (300 MB); 0 switches the pool off."""
    os.environ['NAOTA_WARM_BUDGET_MB'] = str(megabytes)


@dataclasses.dataclass(eq=False)
class StubHandle(warm_pool.Handle):
    """A process stand-in; `log`, when given, records each close under `name`."""

    kind: str = 'claude'
    log: list = None
    name: str = ''
    is_alive: bool = True
    closed: bool = False

    def alive(self):
        return self.is_alive and not self.closed

    async def close(self):
        self.closed = True
        if self.log is not None:
            self.log.append(f'close {self.name}')


async def drain_loop(passes=5):
    """Give pending callbacks (closes, evictions) a few loop passes to run."""
    for _ in range(passes):
        await asyncio.sleep(0)


def new_pool():
    set_budget(400)
    return warm_pool.Pool()


async def expire_idle(pool):
    """Reap as if the idle limit had just passed, then let the closes run."""
    pool.reap(now=time.monotonic() + warm_pool.idle_s() + 1)
    await drain_loop()


def miss(pool, key, kind='claude', fp='fp'):
    """Try to take a process; return (slot, reason given for the miss)."""
    reasons = {}
    slot = pool.take(key, kind, fp, reasons)
    return slot, reasons.get('cold')


def park(pool, key, fp, handle, **admit_kw):
    """Admit `handle` for `key` and hand it straight back to the pool as idle."""
    pool.release(pool.admit(key, 'claude', fp, handle, **admit_kw))


def stays_cold(pool, key, fp, reason):
    return miss(pool, key, fp=fp) == (None, reason)


async def miss_reason_cases():
    pool = new_pool()
    check('nothing was ever kept for this conversation', miss(pool, 'new') == (None, 'not_held'))

    park(pool, 'A', 'fpA', StubHandle())
    hit_reasons = {}
    hit = pool.take('A', 'claude', 'fpA', hit_reasons)
    check('a hit carries no reason', hit is not None and 'cold' not in hit_reasons)
    check(
        'the conversation is already running on its process', stays_cold(pool, 'A', 'fpA', 'busy')
    )
    pool.release(hit)
    check('another fingerprint', stays_cold(pool, 'A', 'other', 'config_changed'))
    await drain_loop()

    park(pool, 'B', 'fpB', StubHandle())
    check(
        'another engine kind', miss(pool, 'B', kind='codex', fp='fpB') == (None, 'engine_changed')
    )
    await drain_loop()

    dying = StubHandle()
    park(pool, 'C', 'fpC', dying)
    dying.is_alive = False
    check('the kept process died', stays_cold(pool, 'C', 'fpC', 'process_died'))
    await drain_loop()

    idle = StubHandle()
    park(pool, 'D', 'fpD', idle)
    await expire_idle(pool)
    check('the process idled out', idle.closed and stays_cold(pool, 'D', 'fpD', 'idle_expired'))

    evicted = StubHandle()
    park(pool, 'E', 'fpE', evicted)
    busy_slot = pool.admit('F', 'claude', 'fpF', StubHandle())  # 300 + 300 > 400: E has to go
    await drain_loop()
    check(
        'pushed out by another conversation',
        evicted.closed and stays_cold(pool, 'E', 'fpE', 'evicted'),
    )
    check('no room: the busy slot stays', pool.admit('G', 'claude', 'fpG', StubHandle()) is None)
    check('the pool had no room when the last turn ended', stays_cold(pool, 'G', 'fpG', 'no_room'))
    pool.release(busy_slot, keep=False)
    await drain_loop()
    check(
        'the last turn ended in a state that cannot be reused',
        stays_cold(pool, 'F', 'fpF', 'turn_not_clean'),
    )

    pool.detach(pool.admit('H', 'claude', 'fpH', StubHandle()))
    check('kept aside for its background tasks', stays_cold(pool, 'H', 'fpH', 'background_tasks'))

    park(pool, 'I', 'fpI', StubHandle())
    pool.drop_kind('claude')
    await drain_loop()
    check('a sign-in closed it', stays_cold(pool, 'I', 'fpI', 'account_changed'))

    async def slow_start():
        await asyncio.sleep(SLOW_START_S)
        return StubHandle()

    pool.remember('P', 'claude', 'fpP', slow_start)
    pool.prewarm('P')
    check(
        'the owner sent before the prewarm was ready',
        stays_cold(pool, 'P', 'fpP', 'prewarm_not_ready'),
    )
    await asyncio.sleep(SLOW_START_DONE_S)

    async def failing_start():
        raise RuntimeError('no start')

    pool.remember('Q', 'claude', 'fpQ', failing_start)
    pool.prewarm('Q')
    await asyncio.sleep(START_WAIT_S)
    check('the prewarm failed to start', stays_cold(pool, 'Q', 'fpQ', 'prewarm_failed'))

    pool.forget('D')
    check(
        'a forgotten conversation leaves no reason behind', stays_cold(pool, 'D', 'fpD', 'not_held')
    )
    for index in range(warm_pool.MAX_RECIPES + 20):
        pool._note_gone(f'k{index}', 'evicted')
    check('the reasons kept are capped', len(pool._gone) <= warm_pool.MAX_RECIPES)
    set_budget(0)
    check('pool switched off', stays_cold(pool, 'A', 'fpA', 'pool_off'))
    set_budget(400)
    await pool.close_all()


asyncio.run(miss_reason_cases())


async def swap_recipe_cases():
    pool = new_pool()
    events = []

    async def open_new_thread():
        events.append('open new')
        return StubHandle(log=events, name='new')

    def swap(key='S'):
        return pool.swap_recipe(key, 'claude', 'fp-new', open_new_thread)

    def park_resumed():
        park(pool, 'S', 'fp-resume', StubHandle(log=events, name='old'), recipe=lambda: None)

    busy = pool.admit(
        'S', 'claude', 'fp-resume', StubHandle(log=events, name='old'), recipe=lambda: None
    )
    check('a busy slot is never swapped', not swap())
    pool.release(busy)
    check('the idle slot is swapped', swap())
    check(
        'meanwhile a turn would know the process is on its way',
        miss(pool, 'S', fp='fp-new')[1] == 'prewarm_not_ready',
    )
    await asyncio.sleep(START_WAIT_S)
    check(
        'that turn came first, so the new process gave way (same rule as any prewarm)',
        events == ['close old', 'open new', 'close new'],
        events,
    )

    events.clear()
    park_resumed()
    check('swap again, with nobody in the way', swap())
    await asyncio.sleep(START_WAIT_S)
    check(
        'the old process is closed BEFORE the new one opens (never two at once)',
        events[:2] == ['close old', 'open new'],
        events,
    )
    check('one slot, same RAM as before', pool.status()['used_mb'] == 300)
    check(
        'the old fingerprint no longer matches',
        stays_cold(pool, 'S', 'fp-resume', 'config_changed'),
    )
    await drain_loop()

    events.clear()
    park_resumed()
    swap()
    await asyncio.sleep(START_WAIT_S)
    reasons = {}
    taken = pool.take('S', 'claude', 'fp-new', reasons)
    check(
        "the new thread's turn is served by the process opened ahead",
        taken is not None and taken.handle.name == 'new' and 'cold' not in reasons,
    )
    pool.release(taken)
    await expire_idle(pool)
    check('idled out: typing reopens the NEW-thread process, not the old one', pool.prewarm('S'))
    await asyncio.sleep(START_WAIT_S)
    check('reopened from the swapped recipe', pool.take('S', 'claude', 'fp-new') is not None)
    check('no slot, nothing to swap', not pool.swap_recipe('none', 'claude', 'fp', open_new_thread))
    await pool.close_all()
    del os.environ['NAOTA_WARM_BUDGET_MB']


asyncio.run(swap_recipe_cases())


# ---- the rotation forecast is the real rule applied one message ahead ----
THREAD_LIMIT = compaction.SUBSCRIPTION_THREAD_MAX_TOKENS
rotates_next = compaction.next_turn_rotates
check('a light turn: the next one keeps the thread', not rotates_next(THREAD_LIMIT - 1, 10, 0))
check(
    'a heavy turn on a thread never rotated: the next one rotates',
    rotates_next(THREAD_LIMIT + 1, 10, 0),
)
check(
    'heavy, rotated 3 messages ago: the next message makes it 4, so it rotates',
    rotates_next(THREAD_LIMIT + 1, 13, 10)
    and compaction.nen_mach_thue_bao(THREAD_LIMIT + 1, msg_count=14, rotated_at=10),
)
check(
    'heavy, rotated 2 messages ago: the next turn does not rotate yet',
    not rotates_next(THREAD_LIMIT + 1, 12, 10)
    and not compaction.nen_mach_thue_bao(THREAD_LIMIT + 1, msg_count=13, rotated_at=10),
)
check(
    'junk values never forecast a rotation',
    not rotates_next(None, None, None) and not rotates_next('x', 'y', 'z'),
)
forecast_matches_rule = all(
    rotates_next(tokens, messages, rotated_at)
    == compaction.nen_mach_thue_bao(tokens, msg_count=messages + 1, rotated_at=rotated_at)
    for tokens in (0, THREAD_LIMIT, THREAD_LIMIT + 1, 5 * THREAD_LIMIT)
    for messages in range(0, 12)
    for rotated_at in range(0, 12)
)
check('the forecast never disagrees with the rule', forecast_matches_rule)


# ---- Claude: why an engine is ineligible, and the fingerprint of a new thread ----
import turn_context  # noqa: E402
import claude_warm  # noqa: E402
from claude_cli import claude_engine  # noqa: E402

set_budget(400)
engine = claude_engine(system_prompt='rules v1', cwd=tempfile.mkdtemp(), tag='chat:abc:1')
if type(engine).__name__ == 'ClaudeSDK':
    check(
        'an eligible engine has no reason',
        claude_warm.ineligible_reason(engine) == '' and claude_warm.eligible(engine),
    )
    engine.tag = 'loop:x'
    check(
        'background work',
        claude_warm.ineligible_reason(engine) == 'not_owner_chat'
        and not claude_warm.eligible(engine),
    )
    engine.tag = 'chat:abc:1'
    engine.allowed_tools = ['Read']
    check('a gated engine', claude_warm.ineligible_reason(engine) == 'gated_engine')
    engine.allowed_tools = None
    set_budget(0)
    check('budget 0', claude_warm.ineligible_reason(engine) == 'pool_off')
    set_budget(400)
else:
    print('skip eligibility: claude-agent-sdk not installed')


def opts(**overrides):
    """SDK options as claude_warm sees them; resumed thread S1 unless overridden."""
    hub_server = {
        'type': 'http',
        'url': 'http://h/mcp',
        'headers': {turn_context.HEADER: 'k1'},
    }
    fields = dict(
        cli_path='',
        cwd=engine.cwd,
        model='sonnet',
        effort=None,
        settings='{}',
        permission_mode='x',
        setting_sources=['user'],
        disallowed_tools=[],
        include_partial_messages=True,
        include_hook_events=True,
        system_prompt={'type': 'preset'},
        env={},
        hooks=None,
        resume='S1',
        mcp_servers={'naota': hub_server},
    )
    fields.update(overrides)
    return types.SimpleNamespace(**fields)


def parts_with_prompt(prompt, options, **kw):
    engine.system_prompt = prompt
    return claude_warm.fingerprint_parts(engine, options, **kw)


resumed = claude_warm.fingerprint_parts(engine, opts())
check(
    'a resumed thread ignores the system prompt text, as before',
    parts_with_prompt('rules v2', opts()) == resumed and resumed.get('new_thread_prompt') == '',
)
new_v1 = parts_with_prompt('rules v1', opts(resume=None))
new_v2 = parts_with_prompt('rules v2', opts(resume=None))
check(
    'neither does a new thread: same rule as every warm turn, the process runs on the prompt it'
    ' started with',
    new_v1 == new_v2 and claude_warm.changed_parts(resumed, new_v2) == ['resume'],
)
ahead_parts = claude_warm.new_thread_parts(resumed)
check(
    'the parts of a process opened ahead equal what the rotated turn computes',
    claude_warm._hash_parts(ahead_parts) == claude_warm._hash_parts(new_v2),
    claude_warm.changed_parts(ahead_parts, new_v2),
)
own_prompt_v2 = claude_warm.fingerprint_parts(engine, opts(resume=None), own_prompt=True)
check(
    'a turn whose context rides in the system prompt never matches a process opened ahead',
    claude_warm.changed_parts(ahead_parts, own_prompt_v2) == ['new_thread_prompt'],
)
check(
    'and its mark follows the prompt text',
    parts_with_prompt('rules v3', opts(resume=None), own_prompt=True) != own_prompt_v2,
)
check(
    'on a resumed thread that flag changes nothing',
    claude_warm.fingerprint_parts(engine, opts(), own_prompt=True) == resumed,
)


async def prepare_new_thread_cases():
    pool = warm_pool.POOL
    opened_ahead = []

    async def open_ahead():
        handle = StubHandle()
        opened_ahead.append(handle)
        return handle

    check('no slot: nothing prepared', not await claude_warm.prepare_new_thread('conv-none'))
    resumed_handle = StubHandle()
    resumed_handle.new_thread = None
    park(pool, 'conv-1', 'fp-resume', resumed_handle)

    async def prepare_refused():
        return not await claude_warm.prepare_new_thread('conv-1') and not resumed_handle.closed

    check('a slot without a new-thread recipe is left alone', await prepare_refused())
    resumed_handle.new_thread = (ahead_parts, open_ahead)
    os.environ['NAOTA_WARM_NEW_THREAD'] = '0'
    check('switched off: nothing prepared', await prepare_refused())
    del os.environ['NAOTA_WARM_NEW_THREAD']
    check('a slot with one is swapped', await claude_warm.prepare_new_thread('conv-1'))
    await asyncio.sleep(START_WAIT_S)
    taken = pool.take('conv-1', 'claude', claude_warm._hash_parts(new_v2))
    check(
        'the rotated turn gets the process opened ahead',
        resumed_handle.closed and taken is not None and taken.handle is opened_ahead[0],
    )
    pool.release(taken, keep=False)
    await pool.close_all()


asyncio.run(prepare_new_thread_cases())
del os.environ['NAOTA_WARM_BUDGET_MB']


# ---- wiring in the source ----
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
warm_source = (SERVER / 'claude_warm.py').read_text(encoding='utf-8')
check(
    'claude_warm: a turn without a thread may use a process opened ahead',
    # _claim_slot: only a failed warm start skips the pool; the take itself is not gated on a session id.
    re.search(
        r"def _claim_slot\(.*?if not allow_warm:\s*return None, \{'cold': 'warm_start_failed'\}"
        r"(?:(?!\ndef ).)*?warm_pool\.POOL\.take\(key, 'claude', digest, notes\)",
        warm_source,
        re.S,
    )
    is not None
    and not re.search(
        r"if [^\n]*session_id[^\n]*:\s*\n\s*\w+ = warm_pool\.POOL\.take\(key, 'claude'",
        warm_source,
    ),
)
check(
    'claude_warm: the warm event carries the reason',
    '"cold": why.get("cold")' in warm_source or '_warm_event(' in warm_source,
)
check(
    'main: the reason is stored in the first-output event',
    '"cold"' in main_source and '_cold_reason(' in main_source,
)
check(
    'main: a rotated, a lost and a first thread are told apart',
    all(label in main_source for label in ('"thread_rotated"', '"thread_lost"', '"new_chat"')),
)
check('main: the Codex turn passes its reason too', 'ev.get("cold")' in main_source)
check(
    "main: the new thread's process is asked for when the next turn will rotate",
    'compaction.next_turn_rotates(' in main_source
    and 'claude_warm.prepare_new_thread(t.sid)' in main_source,
)
# Run the helper straight from the source, so the test does not pay for importing main.
helper_node = next(
    node
    for node in ast.parse(main_source).body
    if isinstance(node, ast.FunctionDef) and node.name == '_cold_reason'
)
helper_namespace = {}
exec(
    compile(ast.Module(body=[helper_node], type_ignores=[]), 'main._cold_reason', 'exec'),
    helper_namespace,
)
cold_reason = helper_namespace['_cold_reason']
check(
    'no thread, Naota rotated it this turn',
    cold_reason('new_thread', rotated=True) == 'thread_rotated',
)
check('no thread, a new chat', cold_reason('new_thread') == 'new_chat')
check(
    'the old thread was gone and the turn was retried',
    cold_reason('turn_not_clean', lost=True) == 'thread_lost',
)
check(
    'a pool reason is kept as it is, rotated or not',
    cold_reason('idle_expired', rotated=True) == 'idle_expired'
    and cold_reason('config_changed') == 'config_changed',
)
check('an engine that gave no reason', cold_reason(None) == 'unknown')
codex_source = (SERVER / 'codex_steer.py').read_text(encoding='utf-8')
check(
    "codex: the session event carries the pool's reason",
    'warm_pool.POOL.take(pool_key, _POOL_KIND, opened_with, pool_note)' in codex_source
    and "opening['cold'] = pool_note.get('cold')" in codex_source,
)
for module_file in ('warm_pool.py', 'claude_warm.py', 'compaction.py'):
    module_text = (SERVER / module_file).read_text(encoding='utf-8')
    check(f'no long dashes in {module_file}', not any(c in module_text for c in LONG_DASHES))

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
