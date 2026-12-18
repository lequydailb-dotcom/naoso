"""An MCP source that has just failed to start answers immediately instead of being
respawned on every call.

    python tests/run.py mcp_fast_fail      (no network)

Before this, each `tools/call` to a dead source opened a brand new session. A
stuck stdio server can sit in `initialize` for up to 90 seconds, and models
tend to retry the same tool two or three times, so a single loop iteration
could hang for minutes and pay tokens for turns that had no chance.
`connect_health` already knew the source was down, but only reported it;
nothing on the call path looked.

The pool now remembers a STARTUP failure (the request never went out) for
`_DOWN_TTL` seconds and answers such calls straight away. A failure in the
MIDDLE of a call is not remembered: the server might just be slow, and that
case already has its own rule (never resend a tool that may have taken effect).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-mcp-fast-fail-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_client  # noqa: E402

failed_labels = []

POS_SPEC = {
    'key': 'pos-1',
    'transport': 'stdio',
    'command': 'npx',
    'args': ['pos-mcp'],
    'label': 'POS',
}


def expect(label, passed, detail=''):
    suffix = f'  [{detail!r}]' if not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


class ScriptedSession:
    """A session stand-in steered through class attributes.

    `start_count` counts how often the pool had to build and start a session.
    `startup_failure` is raised from ensure_init (the start never completes);
    `midcall_failure` is raised from call_tool after a successful start.
    """

    start_count = 0
    startup_failure = None
    midcall_failure = None

    def __init__(self):
        self._ready = False

    async def ensure_init(self):
        if self._ready:
            return
        ScriptedSession.start_count += 1
        if ScriptedSession.startup_failure:
            raise ScriptedSession.startup_failure
        self._ready = True

    async def call_tool(self, name, arguments):
        await self.ensure_init()
        if ScriptedSession.midcall_failure:
            raise ScriptedSession.midcall_failure
        return {'content': [{'type': 'text', 'text': 'ok'}]}

    async def list_tools(self):
        await self.ensure_init()
        return [{'name': 't'}]

    async def close(self):
        pass


def fresh_pool(startup_failure=None, midcall_failure=None):
    """A new pool that builds ScriptedSessions, with the script reset and re-armed."""
    pool = mcp_client.SessionPool()
    pool._make = lambda spec: ScriptedSession()
    ScriptedSession.start_count = 0
    ScriptedSession.startup_failure = startup_failure
    ScriptedSession.midcall_failure = midcall_failure
    return pool


def call(pool, spec=POS_SPEC):
    return asyncio.run(pool.call_tool(spec, 'list_orders', {}))


# A startup failure is remembered ---------------------------------------------
pool = fresh_pool(startup_failure=RuntimeError('process closed stdout (ModuleNotFoundError: mcp)'))
first_reply = call(pool)
starts_after_first = ScriptedSession.start_count
second_reply = call(pool)
expect(
    'the first call reports the startup error', str(first_reply).startswith('ERROR'), first_reply
)
expect(
    'the second call within the window does not start the source again',
    ScriptedSession.start_count == starts_after_first,
    (starts_after_first, ScriptedSession.start_count),
)
expect(
    'the fast answer is an error that names the real cause',
    str(second_reply).startswith('ERROR') and 'ModuleNotFoundError' in str(second_reply),
    second_reply,
)

# Once the window is over the source is tried again ---------------------------
saved_ttl = mcp_client._DOWN_TTL
mcp_client._DOWN_TTL = 0
call(pool)
expect(
    'after the window the source is tried again', ScriptedSession.start_count > starts_after_first
)
mcp_client._DOWN_TTL = saved_ttl

# A successful tools/list clears the mark --------------------------------------
pool = fresh_pool(startup_failure=RuntimeError('process closed stdout'))
call(pool)
ScriptedSession.startup_failure = None
# This is what the Check button and the health sweep do.
listed = asyncio.run(pool.list_tools(POS_SPEC))
reply = call(pool)
expect(
    'a good tools/list (Check button, health sweep) clears the mark',
    listed and 'ok' in str(reply),
    reply,
)

# New credentials or settings are tried at once -------------------------------
pool = fresh_pool(startup_failure=RuntimeError('401 unauthorized'))
call(pool)
ScriptedSession.startup_failure = None
starts_before = ScriptedSession.start_count
reply = call(pool, {**POS_SPEC, 'env': {'POS_TOKEN': 'new'}})
expect(
    'a changed spec (new token, new env) is not blocked by the old mark',
    ScriptedSession.start_count == starts_before + 1 and 'ok' in str(reply),
    reply,
)

# A failure halfway through a call is not remembered --------------------------
pool = fresh_pool(midcall_failure=TimeoutError('tool did not answer after 120s'))
call(pool)
ScriptedSession.midcall_failure = None
reply = call(pool)
expect('a mid-call timeout does not block the next call', 'ok' in str(reply), reply)

expect(
    'no em dash in the new source (CLAUDE.md rule)',
    chr(0x2014) not in open(__file__, encoding='utf-8').read(),
)

print()
if failed_labels:
    print(f'{len(failed_labels)} FAIL')
    sys.exit(1)
print('ALL PASS')
