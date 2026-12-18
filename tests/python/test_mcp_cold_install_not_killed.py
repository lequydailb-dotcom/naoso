"""A stdio MCP server busy with its first start (npx still downloading) must survive a
discovery call that stops waiting for it.

    python tests/run.py mcp_cold_install_not_killed      (no network; spawns a small Python server)

What happened on a Docker VPS: after the container was rebuilt, the Google Search Console
connector (`npx -y mcp-server-gsc@latest`) died with MODULE_NOT_FOUND on every start for three
and a half days. Its npx folder held `node_modules/ajv` and `node_modules/hono` with no
package.json inside.

How it got there:
  1. The rebuild wiped the npm cache, so the first `npx -y` had to download the package. On that
     VPS a cold install of mcp-server-gsc took 19.2 s.
  2. Boot warm-up opens the session with a generous cap (180 s). Any chat turn, Codex job or
     health check listing tools at the same moment shares that pooled session, but with the
     20 s cap of `tran_dial`.
  3. When the short cap ran out, `discover_resolved` invalidated the session, which sends
     SIGKILL to the whole process tree, npm included, while it was unpacking.
  4. The next start saw the half unpacked folder, npx took it as installed, Node could not load
     `ajv`, and every Check just ran npx again on the same broken folder.

The session side is locked here: the handshake lives in its own task, a caller that gives up
leaves the process alone, and the next caller is served by that same process. The reason the
invalidation exists is kept too: a server that hangs inside a request after its handshake is
still discarded, and a handshake that never answers is still bounded.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import glob
import os
import sys
import tempfile
import time
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix='naota-cold-install-'))
os.environ['NAOTA_STATE_DIR'] = str(_TMP / 'state')
os.environ['HOME'] = str(_TMP / 'home')
for _folder in ('state', 'home'):
    (_TMP / _folder).mkdir(parents=True, exist_ok=True)

import mcp_client  # noqa: E402

# A tiny MCP server that sleeps before its handshake and drops marker files as it goes.
HELPER = str(Path(__file__).resolve().parent / '_slow_start_mcp_server.py')
fails = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        fails.append(label)


def slow_source(number, marker_dir, delay, *extra_args):
    """A stored stdio connection that runs HELPER with the given start delay."""
    name = f'cold{number}'
    return {
        'id': name,
        'connector_id': 'custom',
        'label': f'slow source {number}',
        'slug': name,
        'namespace': name,
        'transport': 'stdio',
        'url': '',
        'command': sys.executable,
        'args': [HELPER, '--delay', str(delay), '--marker', str(marker_dir), *extra_args],
        'headers': {},
        'env': {},
        'internal': '',
        'secrets': {},
        'config': {},
        'perm': 'full',
        'deny_tools': [],
        'is_default': False,
        'auth': None,
        'connector': {},
    }


def new_marker_dir(label):
    folder = _TMP / label
    folder.mkdir()
    return folder


def marker_files(marker_dir, kind):
    """`kind.<pid>` files sorted by creation time (sorting by pid breaks when pids grow a digit)."""
    pattern = os.path.join(str(marker_dir), f'{kind}.*')
    return sorted(glob.glob(pattern), key=os.path.getmtime)


def started(marker_dir):
    return marker_files(marker_dir, 'started')


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        return Path(f'/proc/{pid}/stat').read_text().split(')')[-1].split()[0] != 'Z'
    except OSError:
        return True


def pid_in(marker_path):
    return int(marker_path.rsplit('.', 1)[1])


def tool_names(tools):
    return [tool['name'] for tool in tools]


async def wait_until(condition, timeout=10.0, step=0.1):
    """Poll instead of sleeping a fixed time: on a busy CI box a new Python process alone can
    take over a second to start."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        await asyncio.sleep(step)
    return bool(condition())


async def stop_waiting_after(awaitable, seconds):
    """Wait for `awaitable` at most `seconds`, then walk away the way an impatient caller does."""
    try:
        await asyncio.wait_for(awaitable, timeout=seconds)
    except (asyncio.TimeoutError, TimeoutError):
        pass


def pooled_session(connection):
    spec = mcp_client._conn_spec(connection)
    return spec, mcp_client.pool._get(spec)[1]


async def scenario_warmup_and_chat_turn():
    """Boot warm-up (long cap) and a chat turn (short cap) hit the same cold source."""
    marker_dir = new_marker_dir('m1')
    source = slow_source(1, marker_dir, 2.0)
    os.environ['NAOTA_MCP_WARM_TIMEOUT'] = '15'
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.4'
    warm_up = asyncio.ensure_future(mcp_client.warm_pool([source]))
    await asyncio.sleep(0.3)
    skipped = set()
    tools, _ = await mcp_client.discover_resolved([source], bo_qua=skipped)
    await asyncio.sleep(0.5)  # the pool closes sessions in the background
    spawned = started(marker_dir)
    check(
        'chat turn during the cold start: source skipped this round, not served half-ready',
        tools == [] and skipped == {'cold1'},
        (tools, skipped),
    )
    check(
        'the cold process is still alive after the chat turn gave up (this was the bug)',
        len(spawned) == 1 and alive(pid_in(spawned[0])),
        spawned,
    )
    warm, cold = await warm_up
    check(
        'boot warm-up finishes on that same process',
        warm == ['cold1'] and cold == [],
        (warm, cold),
    )
    later_tools, _ = await mcp_client.discover_resolved([source])
    check('next chat turn gets the tool', tool_names(later_tools) == ['echo'], later_tools)
    check(
        'one spawn in total: no kill-and-respawn loop',
        len(started(marker_dir)) == 1,
        started(marker_dir),
    )
    await mcp_client.pool.close_all()


async def scenario_short_caps_only():
    """No warm-up: a chat turn and a background Codex job keep discovering with short caps, and
    the cold start outlasts every single one of them."""
    marker_dir = new_marker_dir('m2')
    source = slow_source(2, marker_dir, 1.5)
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.4'
    seen = []
    deadline = time.time() + 8
    while time.time() < deadline:
        chat, background = await asyncio.gather(
            mcp_client.discover_resolved([source]), mcp_client.discover_resolved([source])
        )
        seen = tool_names(chat[0]) + tool_names(background[0])
        if 'echo' in seen:
            break
        await asyncio.sleep(0.2)
    check(
        'short-cap callers only: the source comes up once the download is over',
        'echo' in seen,
        seen,
    )
    check(
        'and it was started exactly once (every round used to kill it again)',
        len(started(marker_dir)) == 1,
        started(marker_dir),
    )
    await mcp_client.pool.close_all()


async def scenario_stuck_request_still_discarded():
    """The other side: a server that completed its handshake and then hangs in tools/list is
    still thrown away, as it always was."""
    marker_dir = new_marker_dir('m3')
    source = slow_source(3, marker_dir, 0.0, '--hang-list')
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.6'
    _, session = pooled_session(source)
    await session.ensure_init()  # the handshake is over
    skipped = set()
    tools, _ = await mcp_client.discover_resolved([source], bo_qua=skipped)
    await wait_until(lambda: not alive(pid_in(started(marker_dir)[0])), timeout=10)
    spawned = started(marker_dir)
    check(
        'stuck in tools/list after the handshake: still skipped',
        tools == [] and skipped == {'cold3'},
        (tools, skipped),
    )
    check(
        'and the stuck process is still killed (the reason the invalidation exists)',
        len(spawned) == 1 and not alive(pid_in(spawned[0])),
        spawned,
    )
    check('the pool forgot the stuck session', 'cold3' not in mcp_client.pool._sessions)
    await mcp_client.pool.close_all()


async def scenario_handshake_still_bounded():
    """A handshake that never arrives is cut by the session's own budget, not the caller's, and
    the process behind it is killed instead of receiving a second `initialize`."""
    marker_dir = new_marker_dir('m4')
    source = slow_source(4, marker_dir, 30.0)
    os.environ['NAOTA_MCP_INIT_TIMEOUT'] = '1'
    _, session = pooled_session(source)
    began = time.time()
    error = None
    try:
        await session.ensure_init()
    except Exception as exc:  # noqa: BLE001
        error = exc
    elapsed = time.time() - began
    spawned = started(marker_dir)
    check(
        "a handshake that never answers fails on the session's own timeout",
        isinstance(error, (asyncio.TimeoutError, TimeoutError)) and elapsed < 5,
        (type(error).__name__ if error else None, round(elapsed, 2)),
    )
    check(
        'and the session no longer counts as starting',
        not getattr(session, 'is_starting', lambda: True)(),
    )
    check(
        'the process that failed its handshake is killed, not kept for a second try',
        len(spawned) == 1 and not alive(pid_in(spawned[0])),
        spawned,
    )
    check(
        'the failure is remembered for the health check',
        bool(getattr(session, 'last_init_error', '')),
    )
    await stop_waiting_after(session.ensure_init(), 0.3)
    await wait_until(lambda: len(started(marker_dir)) == 2)
    check(
        'the next attempt starts a fresh process',
        len(started(marker_dir)) == 2,
        started(marker_dir),
    )
    os.environ.pop('NAOTA_MCP_INIT_TIMEOUT', None)
    await mcp_client.pool.close_all()


async def scenario_hung_at_startup_not_kept_forever():
    """From review: a server frozen at startup must not look "starting" forever. Discovery keeps
    it only for its handshake budget, then it is killed and replaced."""
    marker_dir = new_marker_dir('m6')
    source = slow_source(6, marker_dir, 60.0)
    os.environ['NAOTA_MCP_INIT_TIMEOUT'] = '1'
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.3'
    spec = mcp_client._conn_spec(source)

    def earlier_ones_dead(spawned):
        return len(spawned) >= 2 and all(not alive(pid_in(path)) for path in spawned[:-1])

    deadline = time.time() + 20
    while time.time() < deadline:
        await mcp_client.discover_resolved([source])
        await asyncio.sleep(0.4)
        if earlier_ones_dead(started(marker_dir)):
            break
    spawned = started(marker_dir)
    check(
        'a server hung at startup is replaced after its handshake budget (not kept for good)',
        earlier_ones_dead(spawned),
        spawned,
    )
    init_error = getattr(mcp_client.pool, 'init_error', lambda spec: '')
    check('and health no longer calls it a first start', bool(init_error(spec)))
    os.environ.pop('NAOTA_MCP_INIT_TIMEOUT', None)
    await mcp_client.pool.close_all()


async def scenario_deferred_invalidation():
    """The owner edits the connection (mcp_hub.invalidate_cache) mid download: the process gets
    to finish installing, is closed right after its handshake, and the next use starts a new
    one, since the edit may have changed its credentials."""
    marker_dir = new_marker_dir('m7')
    source = slow_source(7, marker_dir, 1.2)
    spec, session = pooled_session(source)
    await stop_waiting_after(session.ensure_init(), 0.2)
    try:
        mcp_client.pool.invalidate('cold7', defer_if_starting=True)
    except TypeError:  # older code without the fix only knows the plain call
        mcp_client.pool.invalidate('cold7')
    await asyncio.sleep(0.4)
    spawned = started(marker_dir)
    check(
        'connection edit during the download: the downloading process is not killed',
        len(spawned) == 1 and alive(pid_in(spawned[0])),
        spawned,
    )

    def handshake_finished():
        ready_once = len(marker_files(marker_dir, 'ready')) == 1
        if hasattr(mcp_client.pool, 'is_starting_key'):
            return ready_once and not mcp_client.pool.is_starting_key('cold7')
        return ready_once

    await wait_until(handshake_finished)
    check(
        'it finished its handshake (its install completed)',
        len(marker_files(marker_dir, 'ready')) == 1,
        marker_files(marker_dir, 'ready'),
    )
    tools = await mcp_client.pool.list_tools(spec)
    await wait_until(
        lambda: len(started(marker_dir)) == 2 and not alive(pid_in(started(marker_dir)[0]))
    )
    spawned = started(marker_dir)
    check(
        'then the next use runs on a fresh process (the edit applies)',
        len(spawned) == 2 and not alive(pid_in(spawned[0])) and tool_names(tools) == ['echo'],
        (spawned, tools),
    )
    await mcp_client.pool.close_all()


class _FakeSession:
    """Pooled session stand in: the test flips `starting`, and `close` is recorded."""

    def __init__(self, name):
        self.name = name
        self.starting = False
        self.closed = False

    def is_starting(self):
        return self.starting

    async def close(self):
        self.closed = True


async def scenario_stale_session_waits_for_running_tool_call():
    """A session marked stale by `invalidate(defer_if_starting=True)` whose handshake is done
    must not be closed by `_get` while a tool call still holds it (`ban`): closing a stdio
    session kills its process tree and the call along with it. After the call returns, the next
    `_get` closes it and hands out a new session."""
    pool = mcp_client.SessionPool()
    created = []

    def make_fake(spec):
        created.append(_FakeSession(f's{len(created) + 1}'))
        return created[-1]

    pool._make = make_fake
    spec = {'key': 'fakeban', 'transport': 'http', 'url': 'http://127.0.0.1:9/mcp', 'headers': {}}
    key, first = pool._get(spec)
    first.starting = True
    release = asyncio.Event()

    async def long_tool_call(session):
        await release.wait()
        return 'done'

    call = asyncio.create_task(pool._chay(key, first, long_tool_call, True))
    await asyncio.sleep(0)
    pool.invalidate(key, defer_if_starting=True)
    check('a starting session is only marked stale', pool._sessions[key].get('stale') is True)
    first.starting = False  # handshake over, yet the tool call still holds `ban`
    _, during_call = pool._get(spec)
    await asyncio.sleep(0)
    check(
        'stale but a tool call is running: _get keeps the same session',
        during_call is first and not first.closed,
        (getattr(during_call, 'name', during_call), first.closed),
    )
    check('and the tool call is not cut', not call.done())
    release.set()
    check('the tool call finishes on that session', await call == 'done')
    _, after_call = pool._get(spec)
    await asyncio.sleep(0)
    check(
        'once the call is over, the next _get closes the stale session',
        first.closed,
        first.closed,
    )
    check(
        'and hands out a fresh one',
        after_call is not first and len(created) == 2,
        (getattr(after_call, 'name', after_call), len(created)),
    )


async def scenario_cancelled_waiter_keeps_handshake():
    """The core mechanism: cancelling one waiter leaves the handshake task running."""
    marker_dir = new_marker_dir('m5')
    source = slow_source(5, marker_dir, 1.0)
    spec, session = pooled_session(source)
    await stop_waiting_after(session.ensure_init(), 0.3)
    session_starting = getattr(session, 'is_starting', lambda: False)
    pool_starting = getattr(mcp_client.pool, 'is_starting', lambda spec: False)
    check('a waiter that gave up leaves the session starting', session_starting())
    check('the pool reports it as starting', pool_starting(spec))
    tools = await session.list_tools()
    check(
        'the next waiter gets the tools from the same process',
        tool_names(tools) == ['echo'] and len(started(marker_dir)) == 1,
        tools,
    )
    check('starting is over once the handshake is done', not pool_starting(spec))
    await mcp_client.pool.close_all()


SCENARIOS = (
    scenario_warmup_and_chat_turn,
    scenario_short_caps_only,
    scenario_stuck_request_still_discarded,
    scenario_handshake_still_bounded,
    scenario_hung_at_startup_not_kept_forever,
    scenario_deferred_invalidation,
    scenario_stale_session_waits_for_running_tool_call,
    scenario_cancelled_waiter_keeps_handshake,
)


async def main():
    for scenario in SCENARIOS:
        await scenario()


asyncio.run(main())
for variable in ('NAOTA_MCP_WARM_TIMEOUT', 'NAOTA_MCP_DISCOVER_TIMEOUT'):
    os.environ.pop(variable, None)

print()
if fails:
    print(f'RED {len(fails)}: ' + '; '.join(fails[:4]))
    raise SystemExit(1)
print('All green.')
