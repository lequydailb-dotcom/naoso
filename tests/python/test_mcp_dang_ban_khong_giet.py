"""Tool discovery must NOT kill an MCP session that is in the middle of a tool call.

    python tests/run.py mcp_dang_ban_khong_giet      (no network, no processes started)

Seen with Pancake POS: the first order went through, and the second one always
dropped the connection.

How it happened:

  1. Each connection has ONE session in the pool, and a stdio session has a
     lock. `tools/call` holds that lock for the whole call (creating a POS
     order can take a while).
  2. The chat turn's tool discovery called `tools/list` on that SAME session.
     It queued for the lock, waited past `tran_dial()` (20 seconds) and was cut.
  3. The timeout branch called `invalidate` on the session, and closing a stdio
     session SIGKILLs its whole process tree (`McpStdioSession.close`). So the
     order being created was killed along with it.
  4. On the next turn the source was missing from the toolbox, and Naota said
     "the POS connection dropped".

The original reason for that `invalidate` still holds and must stay: cancelling
from outside HALFWAY through an NDJSON request leaves half a reply in the pipe,
and every later read is out of step for good. But that only applies once the
request HAS BEEN SENT. While waiting for the lock not one byte has gone out, so
the pipe is still clean.

This file pins exactly that boundary, plus two consequences: a busy source must
not drop out of the toolbox, and the idle sweep must not close a session that
is still working.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import time

import mcp_client  # noqa: E402

failed_labels = []

ORDER_SECONDS = 0.6  # "create a POS order" takes a while
DISCOVERY_TIMEOUT = '0.15'  # far shorter than ORDER_SECONDS
POS_TOOL = 'pos_tao_don'

# key -> fake session, kept so the test can inspect it after the pool lets go.
sessions_by_key = {}


def verify(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


def connection_row(number, **overrides):
    row = {
        'id': f'c{number}',
        'connector_id': 'x',
        'label': f'nguồn {number}',
        'slug': f's{number}',
        'namespace': f'ns{number}',
        'transport': 'http',
        'url': f'http://127.0.0.1:9/{number}',
        'command': '',
        'args': [],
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
    row.update(overrides)
    return row


def tool_names(tools):
    return [tool['name'] for tool in tools]


class LockedSession:
    """A trimmed-down real session: ONE lock shared by list_tools and call_tool,
    and `close()` means killed (recorded so the test can check it)."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.killed = False
        self.calls_made = 0

    async def list_tools(self):
        async with self.lock:
            return [
                {
                    'name': POS_TOOL,
                    'description': 'lên đơn',
                    'inputSchema': {'type': 'object', 'properties': {}},
                }
            ]

    async def call_tool(self, name, arguments):
        async with self.lock:
            self.calls_made += 1
            await asyncio.sleep(ORDER_SECONDS)
            return 'đã lên đơn'

    async def close(self):
        self.killed = True


class HangingSession(LockedSession):
    """Hangs INSIDE the request rather than waiting for the lock."""

    async def list_tools(self):
        await asyncio.sleep(10)
        return []


def install_pool(session_class):
    """Point mcp_client at a fresh pool that builds `session_class` sessions."""

    def make_session(spec):
        session = session_class()
        sessions_by_key[spec.get('key')] = session
        return session

    mcp_client.SessionPool._make = staticmethod(make_session)
    pool = mcp_client.SessionPool()
    # discover_resolved and warm_pool read the module-level pool.
    mcp_client.pool = pool
    return pool


os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = DISCOVERY_TIMEOUT


# Part 1: discovery lands while an order is being created ----------------------
busy_pool = install_pool(LockedSession)
busy_spec = mcp_client._conn_spec(connection_row(1))


async def discovery_during_a_call():
    # A normal discovery first: the source shows its tool and the pool remembers the list.
    tools, _ = await mcp_client.discover_resolved([connection_row(1)])
    verify(
        'normal discovery: the source lists its tools',
        tool_names(tools) == [POS_TOOL],
        tool_names(tools),
    )
    verify(
        'the pool REMEMBERS the tool list it just found', bool(busy_pool.tool_da_biet(busy_spec))
    )
    verify('while idle it is not considered busy', busy_pool.dang_goi_tool(busy_spec) is False)

    # Start creating an order: the busy flag must come up.
    order = asyncio.create_task(busy_pool.call_tool(busy_spec, POS_TOOL, {'kh': 'Ngọc Bích'}))
    await asyncio.sleep(0.05)
    verify(
        'a tool is running -> the pool knows the session is busy',
        busy_pool.dang_goi_tool(busy_spec) is True,
    )

    # Discovery arrives halfway through the order.
    skipped_ids = set()
    tools_meanwhile, _ = await mcp_client.discover_resolved([connection_row(1)], bo_qua=skipped_ids)
    session = sessions_by_key[busy_spec.get('key')]
    verify('the session creating the order is NOT killed (the whole bug)', session.killed is False)
    verify(
        'the source STAYS in the toolbox (the previous list is reused)',
        tool_names(tools_meanwhile) == [POS_TOOL],
        tool_names(tools_meanwhile),
    )
    verify('and it is not marked as a skipped source', skipped_ids == set(), skipped_ids)

    # The idle sweep must keep its hands off as well.
    entry = busy_pool._sessions.get(busy_spec.get('key'))
    if entry is None:
        # The session was already dropped above, meaning the code under test
        # lacks the fix. Report it plainly instead of crashing with a TypeError
        # that would bury the FAIL lines printed so far.
        verify(
            'a session running a tool is still in the pool to be swept', False, 'pool dropped it'
        )
    else:
        entry['last'] = time.time() - (mcp_client._IDLE_TTL + 60)  # pretend idle for ages
        busy_pool._sweep()
        verify(
            'the idle sweep does NOT close a session that is running a tool',
            session.killed is False and busy_spec.get('key') in busy_pool._sessions,
        )

    # The order must finish untouched.
    order_result = await order
    verify(
        'the order completes normally, never cut off', order_result == 'đã lên đơn', order_result
    )
    verify(
        'the tool ran EXACTLY once (no retry creating a duplicate order)',
        session.calls_made == 1,
        session.calls_made,
    )
    verify('the busy flag drops when done', busy_pool.dang_goi_tool(busy_spec) is False)


asyncio.run(discovery_during_a_call())


# Part 2: a server that REALLY hangs is still dropped as before ----------------
# This is the original reason for the `invalidate`. Without it a hung source
# would be reused forever with an out-of-step stdio pipe, which is far worse
# than the bug being fixed here.
install_pool(HangingSession)
hanging_spec = mcp_client._conn_spec(connection_row(2))


async def discovery_against_a_hung_server():
    skipped_ids = set()
    tools, _ = await mcp_client.discover_resolved([connection_row(2)], bo_qua=skipped_ids)
    session = sessions_by_key[hanging_spec.get('key')]
    verify('a hung server (not busy with a tool) -> session STILL dropped', session.killed is True)
    verify(
        'and the source is skipped this round as before',
        tools == [] and skipped_ids == {'c2'},
        skipped_ids,
    )


asyncio.run(discovery_against_a_hung_server())

os.environ.pop('NAOTA_MCP_DISCOVER_TIMEOUT', None)

print()
if failed_labels:
    print(f'ĐỎ {len(failed_labels)} mục: ' + '; '.join(failed_labels[:4]))
    raise SystemExit(1)
print('Tất cả xanh.')
