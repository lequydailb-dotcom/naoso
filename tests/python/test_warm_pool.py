"""Engine processes kept warm between the owner's chat turns.

Covers warm_pool.py (budget, least recently used eviction, idle reaping, fingerprints, prewarm),
the turn_lane.Lane key that lets a warm process hand the running turn to the hub, what makes a
Claude turn eligible and which option changes its fingerprint ignores, and the wiring in main.py
and the dashboard. Spec: toc-do-luot-chat-spec. The Codex side lives in test_codex_steer_0213.py.

Run the file directly or through tests/run.py.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import sys
import time
import types
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-warm-')

import turn_context  # noqa: E402
import turn_lane  # noqa: E402
import warm_pool  # noqa: E402

failures = []
BUDGET_ENV = 'NAOTA_WARM_BUDGET_MB'
# The slow recipe below takes SLOW_OPEN_S; waiting OPEN_DONE_S lets it finish for sure.
SLOW_OPEN_S = 0.2
OPEN_DONE_S = 0.4


def check(name, cond, detail=None):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + ('' if detail is None else f'  -> {detail!r}'))
    failures.append(name)


def set_budget(megabytes):
    os.environ[BUDGET_ENV] = str(megabytes)


class StubHandle(warm_pool.Handle):
    """A process stand-in that only tracks whether it is alive and whether it was closed."""

    def __init__(self, kind='claude'):
        self.kind = kind
        self.closed = False
        self.is_alive = True

    def alive(self):
        return self.is_alive and not self.closed

    async def close(self):
        self.closed = True


async def drain_loop():
    """A few loop passes, so closes scheduled by the pool get to run."""
    for _ in range(5):
        await asyncio.sleep(0)


def admit_idle(pool, key, kind, fingerprint, handle, **admit_kw):
    """Admit a handle and release it at once, leaving an idle slot behind."""
    slot = pool.admit(key, kind, fingerprint, handle, **admit_kw)
    pool.release(slot)
    return slot


async def pool_basics():
    set_budget(400)
    pool = warm_pool.Pool()
    first = StubHandle('claude')
    first_slot = pool.admit('A', 'claude', 'fpA', first)
    check(
        "a cold turn's process is admitted when it fits", first_slot is not None and first_slot.busy
    )
    pool.release(first_slot)
    check(
        'released: idle, kept',
        not first_slot.busy and not first.closed and pool.status()['used_mb'] == 300,
    )
    reused = pool.take('A', 'claude', 'fpA')
    check('the next turn with the same fingerprint gets it', reused is first_slot and reused.busy)
    pool.release(reused)

    codex = StubHandle('codex')
    admit_idle(pool, 'C', 'codex', 'fpC', codex)
    check(
        'a codex slot fits next to it (300 + 80 <= 400)',
        pool.status()['used_mb'] == 380 and not first.closed,
    )
    second = StubHandle('claude')
    second_slot = pool.admit('B', 'claude', 'fpB', second)
    await drain_loop()
    check(
        'full: the idle slot used longest ago is evicted',
        second_slot is not None and first.closed and not codex.closed,
    )
    # B is still busy, so a further Claude process could only fit by evicting it.
    refused_slot = pool.admit('D', 'claude', 'fpD', StubHandle('claude'))
    await drain_loop()
    check(
        'a busy slot is never evicted: the new process is refused',
        refused_slot is None and not second.closed,
    )
    pool.release(second_slot)
    mismatch = pool.take('B', 'claude', 'other')
    await drain_loop()
    check(
        'another fingerprint: no slot, and the stale process is closed',
        mismatch is None and second.closed,
    )
    dead = StubHandle('claude')
    admit_idle(pool, 'E', 'claude', 'fpE', dead)
    dead.is_alive = False
    check('a dead process is never handed out', pool.take('E', 'claude', 'fpE') is None)

    # An idle expiry keeps the recipe behind, and prewarm uses it to reopen the process.
    reopened = []

    async def reopen():
        handle = StubHandle('claude')
        reopened.append(handle)
        return handle

    expiring = StubHandle('claude')
    admit_idle(pool, 'F', 'claude', 'fpF', expiring, recipe=reopen)
    reaped = pool.reap(now=time.monotonic() + warm_pool.idle_s() + 1)
    await drain_loop()
    check(
        'idle past its time: closed by the reaper',
        reaped >= 1 and expiring.closed and 'F' not in pool._slots,
    )
    check('prewarm reopens a conversation whose process was closed', pool.prewarm('F'))
    for _ in range(20):
        await asyncio.sleep(0.01)
    prewarmed = pool.take('F', 'claude', 'fpF')
    check(
        'the prewarmed process serves the next turn',
        prewarmed is not None and prewarmed.handle is reopened[0] and pool.stats['prewarmed'] == 1,
    )
    pool.release(prewarmed)
    check('no second prewarm while it is open', not pool.prewarm('F'))
    check('prewarm without any recipe does nothing', not pool.prewarm('never-seen'))
    pool.forget('F')
    await drain_loop()
    check(
        'forget closes the slot and drops the recipe',
        reopened[0].closed and not pool.prewarm('F'),
    )

    set_budget(0)
    check(
        'budget 0: nothing taken, nothing prewarmed',
        pool.take('C', 'codex', 'fpC') is None and not pool.prewarm('C'),
    )
    check(
        'budget 0: nothing admitted',
        pool.admit('G', 'claude', 'fpG', StubHandle('claude')) is None,
    )
    set_budget(400)
    await pool.close_all()
    check('close_all closes every slot', codex.closed and pool.status()['slots'] == [])
    del os.environ[BUDGET_ENV]
    check(
        'default budget is a share of free RAM, at most 1200 MB',
        0 < warm_pool.budget_mb() <= warm_pool.MAX_BUDGET_MB and warm_pool.free_ram_mb() > 0,
    )


asyncio.run(pool_basics())


async def late_prewarm_cases():
    """A prewarm that lands after the owner's turn already ran cold must not replace the newer
    process of that turn, and a prewarm never pushes another conversation out."""
    set_budget(400)
    pool = warm_pool.Pool()
    opened_late = []

    async def slow_open():
        await asyncio.sleep(SLOW_OPEN_S)
        handle = StubHandle('claude')
        opened_late.append(handle)
        return handle

    pool.remember('R', 'claude', 'fpR', slow_open)
    check('race: prewarm scheduled', pool.prewarm('R'))
    check('race: the turn arrives first and misses', pool.take('R', 'claude', 'fpR') is None)
    turn_process = StubHandle('claude')
    admit_idle(pool, 'R', 'claude', 'fpR', turn_process)
    await asyncio.sleep(OPEN_DONE_S)
    check(
        "race: the turn's own process stays, the late prewarm is closed (or never opened)",
        pool._slots['R'].handle is turn_process and all(h.closed for h in opened_late),
    )

    # The same race with room for both: this time the prewarm opens, and still has to give way.
    set_budget(1000)
    opened_late.clear()
    pool.remember('R2', 'claude', 'fpR2', slow_open)
    pool.prewarm('R2')
    pool.take('R2', 'claude', 'fpR2')
    newer_process = StubHandle('claude')
    admit_idle(pool, 'R2', 'claude', 'fpR2', newer_process)
    await asyncio.sleep(OPEN_DONE_S)
    check(
        'race with room: the prewarmed process opened, then gave way to the newer one',
        len(opened_late) == 1
        and opened_late[0].closed
        and pool._slots['R2'].handle is newer_process,
    )
    pool.forget('R2')

    set_budget(400)
    bystander = StubHandle('claude')
    pool.remember('Q', 'claude', 'fpQ', slow_open)
    pool.prewarm('Q')
    await asyncio.sleep(OPEN_DONE_S)
    check(
        'prewarm never evicts: R stays, Q is not opened beyond the budget',
        'R' in pool._slots
        and not turn_process.closed
        and 'Q' not in pool._slots
        and not bystander.closed,
    )
    await pool.close_all()
    del os.environ[BUDGET_ENV]


asyncio.run(late_prewarm_cases())


# A warm Claude client has to be quiet before it is handed to the next turn.
import anyio  # noqa: E402
import claude_warm  # noqa: E402


class PendingMessages:
    """The SDK's receive stream, reduced to the non-blocking read that quiet() relies on."""

    def __init__(self, messages):
        self.messages = list(messages)

    def receive_nowait(self):
        if self.messages:
            return self.messages.pop(0)
        raise anyio.WouldBlock


def claude_handle_with(messages):
    query = types.SimpleNamespace(_message_receive=PendingMessages(messages))
    return claude_warm.ClaudeHandle(types.SimpleNamespace(_query=query), None)


check('quiet: nothing pending', claude_handle_with([]).quiet())
check(
    'quiet: an end-of-turn system note is drained',
    claude_handle_with([{'type': 'system', 'subtype': 'session_state_changed'}]).quiet(),
)
check(
    "not quiet: a background task's news is pending",
    not claude_handle_with([{'type': 'system', 'subtype': 'task_started'}]).quiet(),
)
check(
    'not quiet: an answer the CLI produced on its own is pending',
    not claude_handle_with([{'type': 'assistant'}]).quiet(),
)
check('not quiet: a result is pending', not claude_handle_with([{'type': 'result'}]).quiet())


def chat_of(key):
    return (turn_context.resolve_key(key) or {}).get('chat_id')


def bind_owner_turn(chat_id):
    return turn_context.bind(turn_context.make('dashboard', chat_id=chat_id, la_chu=True))


lane = turn_lane.Lane()
check(
    'outside a turn the lane attaches to nobody',
    not lane.attach() and turn_context.resolve_key(lane.key) is None,
)
first_turn = bind_owner_turn('s1')
check('inside a turn it points at that turn', lane.attach() and chat_of(lane.key) == 's1')
check(
    'its context sees the running turn (hooks and in-process tools)',
    (lane.context().run(turn_context.current) or {}).get('chat_id') == 's1',
)
lane_minted_key = lane.context().run(turn_context.issue_key)
check('a key minted inside the lane resolves while the turn runs', chat_of(lane_minted_key) == 's1')
turn_context.reset(first_turn)
check(
    'the turn ends: the lane key and its minted keys resolve to nobody',
    turn_context.resolve_key(lane.key) is None
    and turn_context.resolve_key(lane_minted_key) is None
    and lane.context().run(turn_context.current) is None,
)
second_turn = bind_owner_turn('s2')
lane.attach()
check('the next turn on the same process is the one it carries', chat_of(lane.key) == 's2')
lane.detach()
check(
    'detach at the end of the query: nobody at once, before the turn resets',
    turn_context.resolve_key(lane.key) is None and lane.context().run(turn_context.current) is None,
)
turn_context.reset(second_turn)
lane.close()
check('a closed lane never resolves again', turn_context.resolve_key(lane.key) is None)
check(
    'turn_context.py is untouched (pinned by the native qualification evidence)',
    'Lane' not in (SERVER / 'turn_context.py').read_text(encoding='utf-8'),
)


# Which Claude engines may use the pool, and what goes into their fingerprint.
from claude_cli import claude_engine  # noqa: E402

engine = claude_engine(system_prompt='x', cwd=tempfile.mkdtemp(), tag='chat:abc:1')
set_budget(400)
if type(engine).__name__ == 'ClaudeSDK':
    check("the owner's chat engine is eligible", claude_warm.eligible(engine))
    engine.tag = 'loop:x'
    check('background work is not', not claude_warm.eligible(engine))
    engine.tag = 'chat:abc:1'
    engine.allowed_tools = ['Read']
    check('a gated engine is not', not claude_warm.eligible(engine))
    engine.allowed_tools = None
    set_budget(0)
    check('budget 0: no engine is', not claude_warm.eligible(engine))
    set_budget(400)
else:
    print('skip eligibility: claude-agent-sdk not installed')


def hub_server(turn_key):
    headers = {'Authorization': 'x', turn_context.HEADER: turn_key}
    return {'naota': {'type': 'http', 'url': 'http://h/mcp', 'headers': headers}}


def sdk_options(**overrides):
    """SDK options as claude_warm reads them: resumed session S1 unless overridden."""
    fields = {
        'cli_path': '',
        'cwd': engine.cwd,
        'model': 'sonnet',
        'effort': None,
        'settings': '{"fastMode": false}',
        'permission_mode': 'bypassPermissions',
        'setting_sources': ['user'],
        'disallowed_tools': [],
        'include_partial_messages': True,
        'include_hook_events': True,
        'system_prompt': {'type': 'preset'},
        'env': {},
        'hooks': None,
        'resume': 'S1',
        'mcp_servers': hub_server('k1'),
    }
    fields.update(overrides)
    return types.SimpleNamespace(**fields)


def fingerprint_with(**overrides):
    return claude_warm.fingerprint(engine, sdk_options(**overrides))


baseline = claude_warm.fingerprint(engine, sdk_options())
check(
    'the per-turn hub key is not part of the fingerprint',
    fingerprint_with(mcp_servers=hub_server('k2')) == baseline,
)
check(
    'another system prompt text is not either (Claude keeps the first one on resume)',
    fingerprint_with(system_prompt={'type': 'preset', 'append': 'new'}) == baseline,
)
check('another model is', fingerprint_with(model='opus') != baseline)
check('another session is', fingerprint_with(resume='S2') != baseline)
check('another effort is', fingerprint_with(effort='high') != baseline)
check(
    'another hub URL is',
    fingerprint_with(mcp_servers={'naota': {'url': 'http://other'}}) != baseline,
)
# A process warmed without `--chrome` once kept serving the chat after Claude in Chrome was
# switched on, so CLI flags must count while the per-turn prompt file path must not.
prompt_file_a = {'append-system-prompt-file': '/tmp/a'}
check(
    'the per-turn prompt file path is not',
    fingerprint_with(extra_args=prompt_file_a)
    == fingerprint_with(extra_args={'append-system-prompt-file': '/tmp/b'}),
)
check(
    'turning Claude in Chrome on is (CLI flags are read at start-up only)',
    fingerprint_with(extra_args={**prompt_file_a, 'chrome': None})
    != fingerprint_with(extra_args=prompt_file_a),
)
Path(engine.cwd, 'CLAUDE.md').write_text('edited')
check(
    'an edited CLAUDE.md is (Claude Code reads it at start-up only)',
    claude_warm.fingerprint(engine, sdk_options()) != baseline,
)

# This once stopped a release from ever reusing a process on a real brain: Claude Code rewrites
# its credentials file on every run, and the fingerprint used to include that file's stat, so
# each turn looked like a fresh config.
config_dir = tempfile.mkdtemp(prefix='naota-claude-conf-')
credentials = Path(config_dir, '.credentials.json')
credentials.write_text('{"claudeAiOauth": {"accessToken": "a1"}}')
with_config = fingerprint_with(env={'CLAUDE_CONFIG_DIR': config_dir})
time.sleep(0.05)
credentials.write_text('{"claudeAiOauth": {"accessToken": "a2-refreshed-longer"}}')
check(
    'Claude Code rewriting its credentials file does not change the fingerprint',
    fingerprint_with(env={'CLAUDE_CONFIG_DIR': config_dir}) == with_config,
)
check(
    'another config folder (another plan account) does',
    fingerprint_with(env={'CLAUDE_CONFIG_DIR': config_dir + '-2'}) != with_config,
)
sonnet_parts = claude_warm.fingerprint_parts(engine, sdk_options())
opus_parts = claude_warm.fingerprint_parts(engine, sdk_options(model='opus'))
check('a miss names what changed', claude_warm.changed_parts(sonnet_parts, opus_parts) == ['model'])

import codex_steer  # noqa: E402

codex_home = tempfile.mkdtemp(prefix='naota-codex-home-')
codex_cli = types.SimpleNamespace(
    cli_path=sys.executable,
    codex_home=codex_home,
    cwd=engine.cwd,
    sandbox=None,
    model='gpt-5.5',
    session_id='th1',
)
APP_SERVER_ARGS = ['codex', 'app-server']


def write_codex_auth(account, stamp):
    Path(codex_home, 'auth.json').write_text(
        f'{{"tokens": {{"account_id": "{account}", "access_token": "t{stamp}"}}, '
        f'"last_refresh": "{stamp}"}}'
    )


write_codex_auth('acct-1', '1')
codex_baseline = codex_steer._fingerprint(codex_cli, APP_SERVER_ARGS)
time.sleep(0.05)
write_codex_auth('acct-1', '2')
check(
    'Naota rewriting auth.json each Codex turn (same account) does not change the fingerprint',
    codex_steer._fingerprint(codex_cli, APP_SERVER_ARGS) == codex_baseline,
)
write_codex_auth('acct-2', '3')
check(
    'another ChatGPT account does',
    codex_steer._fingerprint(codex_cli, APP_SERVER_ARGS) != codex_baseline,
)


async def drop_and_cap_cases():
    set_budget(1000)
    pool = warm_pool.Pool()
    claude_process = StubHandle('claude')
    codex_process = StubHandle('codex')
    admit_idle(pool, 'A', 'claude', 'x', claude_process, recipe=lambda: None)
    admit_idle(pool, 'B', 'codex', 'y', codex_process)
    dropped = pool.drop_kind('claude')
    await drain_loop()
    check(
        'a sign-in drops every Claude slot and recipe, and only those',
        dropped == 1
        and claude_process.closed
        and not codex_process.closed
        and not pool.prewarm('A')
        and 'B' in pool._slots,
    )
    for index in range(warm_pool.MAX_RECIPES + 5):
        pool.remember(f'k{index}', 'claude', 'f', lambda: None)
    check(
        'recipes are capped, oldest dropped first',
        len(pool._recipes) == warm_pool.MAX_RECIPES
        and 'k0' not in pool._recipes
        and f'k{warm_pool.MAX_RECIPES + 4}' in pool._recipes,
    )
    await pool.close_all()
    del os.environ[BUDGET_ENV]


asyncio.run(drop_and_cap_cases())
check('a recipe lives long enough for a chat left over lunch', warm_pool.RECIPE_TTL_S >= 6 * 3600)

lane_handle = claude_warm.ClaudeHandle(None, turn_lane.Lane())
warm_headers = claude_warm._warm_options(engine, sdk_options(), lane_handle).mcp_servers['naota'][
    'headers'
]
check(
    'warm options carry the lane key in the hub header',
    warm_headers[turn_context.HEADER] == lane_handle.lane.key
    and warm_headers['Authorization'] == 'x',
)
lane_handle.lane.close()


main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'main: the dashboard Claude turn runs through claude_warm',
    main_src.count('claude_warm.query(cli, prompt, t.sid)') == 1,
)
check(
    'main: only the web chat Codex engine gets a warm key',
    main_src.count('codex.warm_key = t.sid') == 1,
)
check(
    'main: the first output of a turn is timed',
    '"engine.first_output"' in main_src and '[turn timing]' in main_src,
)
check(
    'main: typing asks the pool to prewarm',
    'action == "typing"' in main_src and 'warm_pool.POOL.prewarm(' in main_src,
)
check('main: warm processes close at shutdown', 'await warm_pool.POOL.close_all()' in main_src)
# A warm `claude` keeps the credentials and the binary it started with, so every place that
# changes them drops the warm Claude processes: both sign-in paths, saving or removing the
# long-lived token (claude_auth.TOKEN), an extra account getting its own token, sign-out, and the
# `claude update` that runs before a sign-in (main._claude_signin_ready).
check(
    "main: Claude sign-in (both ways), the long-lived tokens (saved, removed, an extra account's),"
    ' sign-out and the update before a sign-in drop the warm Claude processes',
    main_src.count('warm_pool.POOL.drop_kind("claude")') == 7,
)
check(
    'main: ChatGPT disconnect drops the warm Codex processes',
    main_src.count('warm_pool.POOL.drop_kind("codex")') == 1,
)
app_src = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8', errors='replace')
check(
    'dashboard: the composer sends a throttled typing hint',
    "action: 'typing'" in app_src and '20000' in app_src,
)
for module_file in ('warm_pool.py', 'claude_warm.py', 'codex_steer.py', 'turn_context.py'):
    module_text = (SERVER / module_file).read_text(encoding='utf-8')
    check(
        f'no long dashes in {module_file}',
        not any(dash in module_text for dash in '\u2013\u2014'),
    )

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
