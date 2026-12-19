"""A source that just failed to start gets an instant error, not a fresh spawn per call.

Run with `python tests/run.py mcp_fast_fail`; no network.

Previously every `tools/call` to a dead MCP source built a new session. A stdio server stuck
in `initialize` can take up to 90 seconds to give up, and models like to retry the same tool
two or three times, so one loop iteration could hang for minutes while paying for turns that
could never succeed. `connect_health` knew the source was down, but only showed it; the call
path never asked.

Now the pool remembers a failure DURING STARTUP (the request was never sent) for `_DOWN_TTL`
seconds and answers calls to that source at once. A failure IN THE MIDDLE of a call is not
remembered: the server may only be slow, and that case has its own rule already (a tool that
may have run is never sent twice).
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-mcp-fast-fail-'))
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import mcp_client  # noqa: E402

failures = []

POS = {'key': 'pos-1', 'label': 'POS', 'transport': 'stdio', 'command': 'npx', 'args': ['pos-mcp']}


def expect(label, passed, detail=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{detail!r}]'))
    if not passed:
        failures.append(label)


class Script:
    """What the next fake session does, shared by every session the pool builds."""

    starts = 0  # how many times the pool built and started a session
    fail_on_start = None  # raised by ensure_init, so the start never finishes
    fail_in_call = None  # raised by call_tool once the start went fine


class FakeSession:
    def __init__(self):
        self.started = False

    async def ensure_init(self):
        if self.started:
            return
        Script.starts += 1
        if Script.fail_on_start:
            raise Script.fail_on_start
        self.started = True

    async def call_tool(self, name, arguments):
        await self.ensure_init()
        if Script.fail_in_call:
            raise Script.fail_in_call
        return {'content': [{'type': 'text', 'text': 'ok'}]}

    async def list_tools(self):
        await self.ensure_init()
        return [{'name': 't'}]

    async def close(self):
        pass


def new_pool(fail_on_start=None, fail_in_call=None):
    """A fresh pool of FakeSessions with the script reset."""
    Script.starts = 0
    Script.fail_on_start = fail_on_start
    Script.fail_in_call = fail_in_call
    pool = mcp_client.SessionPool()
    pool._make = lambda spec: FakeSession()
    return pool


def call_orders(pool, spec=POS):
    return asyncio.run(pool.call_tool(spec, 'list_orders', {}))


# The startup failure is remembered for the next call.
pool = new_pool(fail_on_start=RuntimeError('process closed stdout (ModuleNotFoundError: mcp)'))
first = call_orders(pool)
starts_after_first = Script.starts
second = call_orders(pool)
expect('the first call reports the startup error', str(first).startswith('ERROR'), first)
expect(
    'the second call within the window does not start the source again',
    Script.starts == starts_after_first,
    (starts_after_first, Script.starts),
)
expect(
    'the fast answer is an error that names the real cause',
    str(second).startswith('ERROR') and 'ModuleNotFoundError' in str(second),
    second,
)

# With the window closed, the source gets another try.
window = mcp_client._DOWN_TTL
mcp_client._DOWN_TTL = 0
call_orders(pool)
expect('after the window the source is tried again', Script.starts > starts_after_first)
mcp_client._DOWN_TTL = window

# A good tools/list (what Check and the health sweep run) wipes the mark.
pool = new_pool(fail_on_start=RuntimeError('process closed stdout'))
call_orders(pool)
Script.fail_on_start = None
tools = asyncio.run(pool.list_tools(POS))
answer = call_orders(pool)
expect(
    'a good tools/list (Check button, health sweep) clears the mark',
    tools and 'ok' in str(answer),
    answer,
)

# A spec with new credentials or settings is tried right away.
pool = new_pool(fail_on_start=RuntimeError('401 unauthorized'))
call_orders(pool)
Script.fail_on_start = None
starts_before = Script.starts
answer = call_orders(pool, dict(POS, env={'POS_TOKEN': 'new'}))
expect(
    'a changed spec (new token, new env) is not blocked by the old mark',
    Script.starts == starts_before + 1 and 'ok' in str(answer),
    answer,
)

# A failure after the start, inside the call, leaves no mark.
pool = new_pool(fail_in_call=TimeoutError('tool did not answer after 120s'))
call_orders(pool)
Script.fail_in_call = None
answer = call_orders(pool)
expect('a mid-call timeout does not block the next call', 'ok' in str(answer), answer)

with open(__file__, encoding='utf-8') as this_file:
    own_text = this_file.read()
expect('no em dash in the new source (CLAUDE.md rule)', chr(0x2014) not in own_text)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
