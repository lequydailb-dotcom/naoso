"""When an MCP server drops the session, Naota must redo the handshake, never return an empty toolbox.

    python tests/run.py mcp_phien_het_han      (no network, httpx is faked)

The incident, seen again and again on Pancake POS "Quán Cơm Mẫu": the Connections page showed a
GREEN dot, permissions were complete, `naota_connections` said everything was fine, yet no brain
could find a single POS tool. People went hunting in the token, the permissions and the brain,
and all three were correct.

The root cause was one missing check in `McpHttpSession._rpc`: the HTTP status was never read.

Streamable HTTP lets a server forget a session whenever it likes (expiry, redeploy, a load
balancer switching machines). The server then answers **404** and the **client must handshake
again**. Because Naota ignored the status, `r.json()` swallowed the 404 and its JSON-RPC error
body as if it were a normal reply:

    tools/list -> {"error": {...}}  ->  ((res).get("result") or {}).get("tools", [])  ->  []

Nothing was raised, and every layer above treated "no exception" as "all good":

  - `SessionPool._retry` only rebuilds a session on an exception, so the dead one stayed in the
    pool, and each reuse refreshed its `last` stamp, so the 15 minute idle sweep never reached
    it. Retrying made it last longer, which is why it "fixed itself after 15-20 minutes".
  - `discover_resolved` skipped a 0-tool source with `continue` and never added it to
    `bo_qua`, so the hub believed the scan was complete and froze the short list for 60 s.
  - `connect_health` saw no exception, reported `ok=True, tools=0`, and the dot said
    "Hoạt động bình thường (0 công cụ)".

Pancake dropping sessions is exactly what the spec allows. The fault was on Naota's side, so the
whole fix lives there too, and this test pins all four parts of it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-phien-'))

import httpx  # noqa: E402
import mcp_client  # noqa: E402
import connect_health  # noqa: E402

POS_URL = 'https://mcp-pos.pancake.biz/mcp'
failures = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def http_reply(status, body=None, text='', sid=None):
    """Build an httpx.Response the way the POS server would send it."""
    headers = {'mcp-session-id': sid} if sid else {}
    request = httpx.Request('POST', POS_URL)
    if body is None:
        return httpx.Response(status, text=text, headers=headers, request=request)
    return httpx.Response(status, json=body, headers=headers, request=request)


def rpc_result(request_id, result):
    return {'jsonrpc': '2.0', 'id': request_id, 'result': result}


def route_post_to(handler):
    """Send every httpx.AsyncClient.post in this process to `handler(url, **kwargs)`."""
    httpx.AsyncClient.post = lambda self, url, **kwargs: handler(url, **kwargs)


# Part 1: tell a dropped session apart from a real error.
# Both directions matter. Miss one and the old bug is back; over-match and a wrong key (401)
# gets an endless re-handshake while the user never learns the key is wrong.
probe = mcp_client.McpHttpSession(POS_URL)
session_gone = {'error': {'message': 'Session not found'}}
check(
    'a 404 before any session is held is NOT a dropped session (the URL is wrong)',
    probe._la_phien_chet(http_reply(404, session_gone)) is False,
)

probe.session_id = 'sid-1'
check(
    'a 404 while holding a session means it was dropped (Streamable HTTP rule)',
    probe._la_phien_chet(http_reply(404, session_gone)) is True,
)
# The TypeScript SDK, which most MCP servers are built on, sends 400 rather than 404.
check(
    'a 400 that mentions the session also counts as dropped',
    probe._la_phien_chet(http_reply(400, text='Bad Request: No valid session ID provided')) is True,
)
check(
    'CANARY: a 401 is never a dropped session (a bad key must be reported as a bad key)',
    probe._la_phien_chet(http_reply(401, {'error': {'message': 'Unauthorized'}})) is False,
)
bad_params = {'error': {'message': 'Invalid params: missing action'}}
check(
    'a 400 about bad parameters is not a dropped session either',
    probe._la_phien_chet(http_reply(400, bad_params)) is False,
)
check(
    'a 500 is not a dropped session',
    probe._la_phien_chet(http_reply(500, text='upstream error')) is False,
)


# Part 2: the server drops the session mid-use; Naota reconnects and the user notices nothing.
class SpecServer:
    """An MCP server that follows the spec: unknown session -> 404, initialize -> new session."""

    TOOLS = [{'name': 'pos_order'}, {'name': 'pos_statistics'}, {'name': 'pos_shop'}]

    def __init__(self):
        self.live_sessions = set()
        self.sessions_issued = 0
        self.methods_seen = []
        self.tool_runs = 0

    def _new_session(self):
        self.sessions_issued += 1
        sid = f'sid-{self.sessions_issued}'
        self.live_sessions.add(sid)
        return sid

    async def post(self, url, headers=None, json=None, **kwargs):
        message = json or {}
        method = message.get('method')
        sid = (headers or {}).get('Mcp-Session-Id')
        self.methods_seen.append(method)
        if sid and sid not in self.live_sessions:
            gone = {'code': -32001, 'message': 'Session not found'}
            return http_reply(404, {'jsonrpc': '2.0', 'id': message.get('id'), 'error': gone})
        if method == 'initialize':
            return http_reply(
                200, rpc_result(1, {'protocolVersion': '2025-06-18'}), sid=self._new_session()
            )
        if method == 'tools/list':
            return http_reply(200, rpc_result(2, {'tools': self.TOOLS}))
        if method == 'tools/call':
            self.tool_runs += 1
            revenue = [{'type': 'text', 'text': '{"doanh_thu":128500000}'}]
            return http_reply(200, rpc_result(3, {'content': revenue}))
        return http_reply(202, text='')


server = SpecServer()
route_post_to(server.post)

POS_SPEC = {
    'key': 'conn-lcx',
    'transport': 'http',
    'url': POS_URL,
    'headers': {'Authorization': 'Bearer k'},
    'label': 'Pancake POS - Quán Cơm Mẫu',
}
POS_CONN = dict(
    POS_SPEC, id='conn-lcx', namespace='lang-chai-xua', perm='full', connector_id='pancake-pos'
)
VIRTUAL_CONN = {
    'id': 'conn-ao',
    'label': 'Meta Ads (connector ảo)',
    'namespace': 'meta',
    'transport': 'http',
    'url': '',
    'command': '',
    'perm': 'full',
}


async def session_dropped_mid_use():
    tools = await mcp_client.pool.list_tools(POS_SPEC)
    check('healthy session: all tools are listed', len(tools) == 3, len(tools))

    # Pancake redeploys or the session expires.
    server.live_sessions.clear()
    server.methods_seen.clear()
    # fresh=True matters: a plain list_tools is served from the live session's cached list
    # (SessionPool.cached_tools) without touching the server. The health check and the Test
    # button ask for real, and that is the request which hits the dropped session.
    tools = await mcp_client.pool.list_tools(POS_SPEC, fresh=True)
    check(
        'CANARY: right after the server drops the session the tools are STILL all there',
        len(tools) == 3,
        len(tools),
    )
    check(
        'and a new initialize was really sent, not a lucky hit',
        'initialize' in server.methods_seen,
        server.methods_seen,
    )

    skipped = set()
    found, _resolved = await mcp_client.discover_resolved([POS_CONN], bo_qua=skipped)
    check(
        "the hub's tool scan recovers too, the source does not vanish",
        len(found) == 3 and not skipped,
        (len(found), skipped),
    )

    health = await connect_health.check_one(POS_CONN)
    check(
        'health dot is green and counts the right number of tools',
        health['ok'] and health['tools'] == 3,
        health,
    )

    # A real tool call (place an order, read revenue) lands just as the session goes. A 404
    # means the server refused BEFORE running the tool, so sending again cannot double an order.
    server.live_sessions.clear()
    server.tool_runs = 0
    reply = await mcp_client.pool.call_tool(POS_SPEC, 'pos_statistics', {'action': 'list'})
    check(
        'a tool call during the drop still returns its result',
        '128500000' in str(reply),
        str(reply)[:80],
    )
    check(
        'CANARY: and the tool RAN EXACTLY ONCE (no duplicate order)',
        server.tool_runs == 1,
        server.tool_runs,
    )


asyncio.run(session_dropped_mid_use())


# Part 3: safety net for a server that answers 200 with an EMPTY toolbox.
# There is no error to catch here, so these two guards are all that keeps "green but empty"
# from coming back by another road.
class EmptyServer(SpecServer):
    async def post(self, url, headers=None, json=None, **kwargs):
        method = (json or {}).get('method')
        if method == 'tools/list':
            return http_reply(200, rpc_result(2, {'tools': []}))
        if method == 'initialize':
            return http_reply(200, rpc_result(1, {}), sid='sid-rong')
        return http_reply(202, text='')


empty_server = EmptyServer()
route_post_to(empty_server.post)
mcp_client.pool.invalidate('conn-lcx')


async def server_with_no_tools():
    skipped = set()
    found, _resolved = await mcp_client.discover_resolved([POS_CONN, VIRTUAL_CONN], bo_qua=skipped)
    check(
        'CANARY: a source with 0 tools is recorded as MISSING (hub caches 10 s, not frozen 60 s)',
        found == [] and 'conn-lcx' in skipped,
        skipped,
    )
    check(
        'but a VIRTUAL connector is not (it never has tools, flagging it would be wrong)',
        'conn-ao' not in skipped,
        skipped,
    )

    health = await connect_health.check_one(POS_CONN)
    check(
        "CANARY: 0 tools is NOT painted green as 'Hoạt động bình thường (0 công cụ)'",
        health['ok'] is False and health['kind'] == 'empty',
        health,
    )
    health = await connect_health.check_one(VIRTUAL_CONN)
    check('the virtual connector stays green as before', health['ok'] is True, health)


asyncio.run(server_with_no_tools())


# Part 4: a genuine problem must still be named correctly.
async def rejects_the_key(url, headers=None, json=None, **kwargs):
    return http_reply(401, {'error': {'message': 'Unauthorized: invalid api key'}})


route_post_to(rejects_the_key)
mcp_client.pool.invalidate('conn-lcx')


async def wrong_api_key():
    health = await connect_health.check_one(POS_CONN)
    check(
        'wrong key -> red, classed as auth (the UI shows the Reconnect button)',
        health['ok'] is False and health['kind'] == 'auth',
        health,
    )

    # If a broken initialize still set the "handshake done" flag, that session would carry the
    # wrong flag forever and every later request would go out with nobody rebuilding it.
    fresh_session = mcp_client.McpHttpSession(POS_URL)
    try:
        await fresh_session.ensure_init()
    except Exception:
        pass
    check(
        'CANARY: a broken initialize does NOT mark the handshake as done',
        fresh_session._init_done is False,
    )


asyncio.run(wrong_api_key())


# Part 5: source canary, so nobody removes the status check again.
client_source = (SERVER / 'mcp_client.py').read_text(encoding='utf-8')
rpc_head = '    async def _rpc(self, method, params=None, notify=False'
rpc_body = client_source.split(rpc_head, 1)[1].split('\n    async def ', 1)[0]
check('CANARY: the HTTP _rpc reads status_code', 'reply.status_code >= 400' in rpc_body)
check(
    'CANARY: and an HTTP error is RAISED rather than turned into an empty result',
    'raise McpHttpError' in rpc_body,
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures[:4]))
    raise SystemExit(1)
print('Tất cả xanh.')
