"""A stdio MCP server still on its first start (npx downloading) must not be killed just because
one discovery call stopped waiting for it.

Run with `python tests/run.py mcp_cold_install_not_killed`. No network; it spawns a small
Python MCP server from `_slow_start_mcp_server.py`.

The incident, on a Docker VPS: after a container rebuild the Google Search Console connector
(`npx -y mcp-server-gsc@latest`) failed with MODULE_NOT_FOUND on every start for three and a half
days. Its npx folder had `node_modules/ajv` and `node_modules/hono` without a package.json in
either.

The chain of events:
  1. The rebuild emptied the npm cache, so the first `npx -y` downloaded the package; a cold
     install of mcp-server-gsc took 19.2 s on that machine.
  2. The boot warm-up opened the session with a long cap (180 s). A chat turn, a Codex job or a
     health check listing tools at the same time used that same pooled session, but with the
     20 s cap from `tran_dial`.
  3. When the short cap ran out, `discover_resolved` invalidated the session. That SIGKILLs the
     whole process tree, npm included, in the middle of unpacking.
  4. On the next start npx found the half-unpacked folder, treated it as installed, Node failed
     to load `ajv`, and every Check reran npx against the same broken folder.

What is pinned on the session side: the handshake runs in a task of its own, a caller that
gives up does not touch the process, and the next caller is served by that process. The reason
for the invalidation is pinned as well: a server that hangs inside a request after its
handshake is still thrown away, and a handshake that never answers still has a limit.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import asyncio
import glob
import os
import sys
import tempfile
import time
from pathlib import Path

WORK = Path(tempfile.mkdtemp(prefix='naota-cold-install-'))
for sub in ('state', 'home'):
    (WORK / sub).mkdir(parents=True, exist_ok=True)
os.environ['NAOTA_STATE_DIR'] = str(WORK / 'state')
os.environ['HOME'] = str(WORK / 'home')

import mcp_client  # noqa: E402

# Small MCP server that waits `--delay` seconds before answering the handshake and writes
# `started.<pid>` / `ready.<pid>` marker files into `--marker`.
SLOW_SERVER = str(Path(__file__).resolve().parent / '_slow_start_mcp_server.py')
failures = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def stdio_connection(number, marker_dir, delay, *flags):
    """A saved stdio connection that launches SLOW_SERVER with the given handshake delay."""
    ident = f'cold{number}'
    launch = [SLOW_SERVER, '--delay', str(delay), '--marker', str(marker_dir), *flags]
    return {
        # identity
        'id': ident,
        'slug': ident,
        'namespace': ident,
        'connector_id': 'custom',
        'connector': {},
        'label': f'slow source {number}',
        'is_default': False,
        # how it is started
        'transport': 'stdio',
        'command': sys.executable,
        'args': launch,
        'env': {},
        'url': '',
        'headers': {},
        'internal': '',
        # access
        'auth': None,
        'secrets': {},
        'config': {},
        'perm': 'full',
        'deny_tools': [],
    }


def fresh_dir(name):
    path = WORK / name
    path.mkdir()
    return path


def markers(marker_dir, kind):
    """Marker files of one kind, oldest first (by mtime: pid order breaks once pids gain a digit)."""
    return sorted(glob.glob(os.path.join(str(marker_dir), f'{kind}.*')), key=os.path.getmtime)


def spawns(marker_dir):
    return markers(marker_dir, 'started')


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        state = Path(f'/proc/{pid}/stat').read_text().split(')')[-1].split()[0]
    except OSError:
        return True
    return state != 'Z'


def marker_pid(path):
    return int(path.rsplit('.', 1)[1])


def first_spawn_alive(marker_dir):
    spawned = spawns(marker_dir)
    return len(spawned) == 1 and process_alive(marker_pid(spawned[0]))


def first_spawn_dead(marker_dir):
    spawned = spawns(marker_dir)
    return len(spawned) == 1 and not process_alive(marker_pid(spawned[0]))


def names(tools):
    return [tool['name'] for tool in tools]


async def poll(condition, timeout=10.0, step=0.1):
    """Wait for `condition` by polling; a fixed sleep is too short on a busy CI box, where
    starting one Python process can take more than a second."""
    give_up_at = time.monotonic() + timeout
    while time.monotonic() < give_up_at:
        if condition():
            return True
        await asyncio.sleep(step)
    return bool(condition())


async def impatient(awaitable, seconds):
    """Await at most `seconds` and then drop it, like a caller with a short cap."""
    try:
        await asyncio.wait_for(awaitable, timeout=seconds)
    except (asyncio.TimeoutError, TimeoutError):
        pass


def session_for(connection):
    spec = mcp_client._conn_spec(connection)
    return spec, mcp_client.pool._get(spec)[1]


async def warm_up_and_chat_share_a_cold_start():
    """Boot warm-up (long cap) and a chat turn (short cap) reach the same cold source."""
    marker_dir = fresh_dir('m1')
    connection = stdio_connection(1, marker_dir, 2.0)
    os.environ['NAOTA_MCP_WARM_TIMEOUT'] = '15'
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.4'
    warming = asyncio.ensure_future(mcp_client.warm_pool([connection]))
    await asyncio.sleep(0.3)
    left_out = set()
    tools, _ = await mcp_client.discover_resolved([connection], bo_qua=left_out)
    await asyncio.sleep(0.5)  # the pool closes sessions in the background
    spawned = spawns(marker_dir)
    check(
        'chat turn during the cold start: source skipped this round, not served half-ready',
        tools == [] and left_out == {'cold1'},
        (tools, left_out),
    )
    check(
        'the cold process is still alive after the chat turn gave up (this was the bug)',
        first_spawn_alive(marker_dir),
        spawned,
    )
    warm, cold = await warming
    check(
        'boot warm-up finishes on that same process',
        warm == ['cold1'] and cold == [],
        (warm, cold),
    )
    tools, _ = await mcp_client.discover_resolved([connection])
    check('next chat turn gets the tool', names(tools) == ['echo'], tools)
    check(
        'one spawn in total: no kill-and-respawn loop',
        len(spawns(marker_dir)) == 1,
        spawns(marker_dir),
    )


async def only_short_caps_still_finish_the_install():
    """No warm-up at all: a chat turn and a Codex job keep discovering with short caps, each one
    shorter than the cold start."""
    marker_dir = fresh_dir('m2')
    connection = stdio_connection(2, marker_dir, 1.5)
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.4'
    seen = []
    give_up_at = time.monotonic() + 8
    while time.monotonic() < give_up_at:
        chat, job = await asyncio.gather(
            mcp_client.discover_resolved([connection]), mcp_client.discover_resolved([connection])
        )
        seen = names(chat[0]) + names(job[0])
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
        len(spawns(marker_dir)) == 1,
        spawns(marker_dir),
    )


async def request_hang_after_handshake_is_discarded():
    """The opposite case: a server that finished its handshake and then hangs in tools/list
    is still thrown out, as before."""
    marker_dir = fresh_dir('m3')
    connection = stdio_connection(3, marker_dir, 0.0, '--hang-list')
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.6'
    _, session = session_for(connection)
    await session.ensure_init()
    left_out = set()
    tools, _ = await mcp_client.discover_resolved([connection], bo_qua=left_out)
    await poll(lambda: not process_alive(marker_pid(spawns(marker_dir)[0])), timeout=10)
    check(
        'stuck in tools/list after the handshake: still skipped',
        tools == [] and left_out == {'cold3'},
        (tools, left_out),
    )
    check(
        'and the stuck process is still killed (the reason the invalidation exists)',
        first_spawn_dead(marker_dir),
        spawns(marker_dir),
    )
    check('the pool forgot the stuck session', 'cold3' not in mcp_client.pool._sessions)


async def silent_handshake_hits_its_own_limit():
    """A handshake that never comes is cut by the session's budget (not the caller's), and the
    process is killed rather than sent a second `initialize`."""
    marker_dir = fresh_dir('m4')
    connection = stdio_connection(4, marker_dir, 30.0)
    os.environ['NAOTA_MCP_INIT_TIMEOUT'] = '1'
    _, session = session_for(connection)
    started_at = time.time()
    error = None
    try:
        await session.ensure_init()
    except Exception as exc:  # noqa: BLE001
        error = exc
    took = time.time() - started_at
    check(
        "a handshake that never answers fails on the session's own timeout",
        isinstance(error, (asyncio.TimeoutError, TimeoutError)) and took < 5,
        (type(error).__name__ if error else None, round(took, 2)),
    )
    check(
        'and the session no longer counts as starting',
        not getattr(session, 'is_starting', lambda: True)(),
    )
    check(
        'the process that failed its handshake is killed, not kept for a second try',
        first_spawn_dead(marker_dir),
        spawns(marker_dir),
    )
    check(
        'the failure is remembered for the health check',
        bool(getattr(session, 'last_init_error', '')),
    )
    await impatient(session.ensure_init(), 0.3)
    await poll(lambda: len(spawns(marker_dir)) == 2)
    check(
        'the next attempt starts a fresh process',
        len(spawns(marker_dir)) == 2,
        spawns(marker_dir),
    )
    os.environ.pop('NAOTA_MCP_INIT_TIMEOUT', None)


async def frozen_start_is_replaced():
    """Raised in review: a server frozen during startup must not count as "starting" for ever.
    Discovery gives it its handshake budget, then kills and replaces it."""
    marker_dir = fresh_dir('m6')
    connection = stdio_connection(6, marker_dir, 60.0)
    os.environ['NAOTA_MCP_INIT_TIMEOUT'] = '1'
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.3'
    spec = mcp_client._conn_spec(connection)

    def replaced(spawned):
        older = spawned[:-1]
        return len(spawned) >= 2 and not any(process_alive(marker_pid(path)) for path in older)

    give_up_at = time.monotonic() + 20
    while time.monotonic() < give_up_at:
        await mcp_client.discover_resolved([connection])
        await asyncio.sleep(0.4)
        if replaced(spawns(marker_dir)):
            break
    spawned = spawns(marker_dir)
    check(
        'a server hung at startup is replaced after its handshake budget (not kept for good)',
        replaced(spawned),
        spawned,
    )
    init_error = getattr(mcp_client.pool, 'init_error', lambda spec: '')
    check('and health no longer calls it a first start', bool(init_error(spec)))
    os.environ.pop('NAOTA_MCP_INIT_TIMEOUT', None)


async def edit_during_download_waits_for_handshake():
    """The owner edits the connection (mcp_hub.invalidate_cache) while it downloads: the process
    may finish installing, is closed right after its handshake, and the next use gets a new
    process because the edit may have changed its credentials."""
    marker_dir = fresh_dir('m7')
    connection = stdio_connection(7, marker_dir, 1.2)
    spec, session = session_for(connection)
    await impatient(session.ensure_init(), 0.2)
    try:
        mcp_client.pool.invalidate('cold7', defer_if_starting=True)
    except TypeError:  # code from before the fix only has the plain form
        mcp_client.pool.invalidate('cold7')
    await asyncio.sleep(0.4)
    check(
        'connection edit during the download: the downloading process is not killed',
        first_spawn_alive(marker_dir),
        spawns(marker_dir),
    )

    def handshake_done():
        if len(markers(marker_dir, 'ready')) != 1:
            return False
        if not hasattr(mcp_client.pool, 'is_starting_key'):
            return True
        return not mcp_client.pool.is_starting_key('cold7')

    await poll(handshake_done)
    check(
        'it finished its handshake (its install completed)',
        len(markers(marker_dir, 'ready')) == 1,
        markers(marker_dir, 'ready'),
    )
    tools = await mcp_client.pool.list_tools(spec)

    def old_gone_new_up():
        spawned = spawns(marker_dir)
        return len(spawned) == 2 and not process_alive(marker_pid(spawned[0]))

    await poll(old_gone_new_up)
    spawned = spawns(marker_dir)
    check(
        'then the next use runs on a fresh process (the edit applies)',
        old_gone_new_up() and names(tools) == ['echo'],
        (spawned, tools),
    )


class StubSession:
    """Stands in for a pooled session: the test sets `starting`, `close` just records itself."""

    def __init__(self, name):
        self.name = name
        self.starting = False
        self.closed = False

    def is_starting(self):
        return self.starting

    async def close(self):
        self.closed = True


def label_of(session):
    return getattr(session, 'name', session)


async def stale_session_outlives_running_call():
    """A session marked stale through `invalidate(defer_if_starting=True)` whose handshake has
    finished must survive `_get` while a tool call still holds it (`ban`): closing a stdio session
    kills its process tree, and the call with it. Once the call returns, the following `_get`
    closes it and hands out a new one."""
    pool = mcp_client.SessionPool()
    made = []

    def build(spec):
        made.append(StubSession(f's{len(made) + 1}'))
        return made[-1]

    pool._make = build
    spec = {'key': 'fakeban', 'transport': 'http', 'url': 'http://127.0.0.1:9/mcp', 'headers': {}}
    key, original = pool._get(spec)
    original.starting = True
    release = asyncio.Event()

    async def slow_call(session):
        await release.wait()
        return 'done'

    running = asyncio.create_task(pool._chay(key, original, slow_call, True))
    await asyncio.sleep(0)
    pool.invalidate(key, defer_if_starting=True)
    check('a starting session is only marked stale', pool._sessions[key].get('stale') is True)
    original.starting = False  # the handshake is over but the call still holds `ban`
    _, while_running = pool._get(spec)
    await asyncio.sleep(0)
    check(
        'stale but a tool call is running: _get keeps the same session',
        while_running is original and not original.closed,
        (label_of(while_running), original.closed),
    )
    check('and the tool call is not cut', not running.done())
    release.set()
    check('the tool call finishes on that session', await running == 'done')
    _, afterwards = pool._get(spec)
    await asyncio.sleep(0)
    check(
        'once the call is over, the next _get closes the stale session',
        original.closed,
        original.closed,
    )
    check(
        'and hands out a fresh one',
        afterwards is not original and len(made) == 2,
        (label_of(afterwards), len(made)),
    )


async def cancelled_waiter_leaves_handshake_running():
    """The mechanism underneath it all: cancelling one waiter does not cancel the handshake."""
    marker_dir = fresh_dir('m5')
    connection = stdio_connection(5, marker_dir, 1.0)
    spec, session = session_for(connection)
    await impatient(session.ensure_init(), 0.3)
    session_starting = getattr(session, 'is_starting', lambda: False)
    pool_starting = getattr(mcp_client.pool, 'is_starting', lambda spec: False)
    check('a waiter that gave up leaves the session starting', session_starting())
    check('the pool reports it as starting', pool_starting(spec))
    tools = await session.list_tools()
    check(
        'the next waiter gets the tools from the same process',
        names(tools) == ['echo'] and len(spawns(marker_dir)) == 1,
        tools,
    )
    check('starting is over once the handshake is done', not pool_starting(spec))


# (scenario, whether it uses the shared pool and must close it afterwards)
SCENARIOS = (
    (warm_up_and_chat_share_a_cold_start, True),
    (only_short_caps_still_finish_the_install, True),
    (request_hang_after_handshake_is_discarded, True),
    (silent_handshake_hits_its_own_limit, True),
    (frozen_start_is_replaced, True),
    (edit_during_download_waits_for_handshake, True),
    (stale_session_outlives_running_call, False),
    (cancelled_waiter_leaves_handshake_running, True),
)


async def run_all():
    for scenario, uses_shared_pool in SCENARIOS:
        await scenario()
        if uses_shared_pool:
            await mcp_client.pool.close_all()


asyncio.run(run_all())
os.environ.pop('NAOTA_MCP_WARM_TIMEOUT', None)
os.environ.pop('NAOTA_MCP_DISCOVER_TIMEOUT', None)

print()
if failures:
    print(f'RED {len(failures)}: ' + '; '.join(failures[:4]))
    raise SystemExit(1)
print('All green.')
