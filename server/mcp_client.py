"""
How every Naota brain talks to MCP servers, whichever engine it runs on.

Sessions live in one pool and survive from one chat message to the next, so a tool call reuses
an open connection instead of paying for a new handshake each time. Three kinds of server:

- http / sse : Streamable HTTP, JSON-RPC 2.0 over a long-lived httpx client that keeps the
  Mcp-Session-Id the server handed out.
- stdio      : a child process speaking newline-delimited JSON-RPC on stdin/stdout (on Windows a
  .cmd launcher is resolved to node directly, or run through cmd.exe /c as a last resort).
- internal   : a Python module shipped in this repo (see `_INTERNAL`).

When a call fails, the session is thrown away and rebuilt, and the call is tried exactly once
more before the caller gets an "ERROR: ..." string back.
"""

import asyncio
import contextlib
import hashlib
import importlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

import httpx

import child_env
import mcp_orphans
import tool_images
import winproc

PROTOCOL = '2025-06-18'

# Seconds an unused session stays open. This MUST stay above connect_health.HEALTH_INTERVAL
# (600): with equal values the idle sweep closed each session just before the next health round,
# so every round spawned a brand new stdio server (and uvx asked PyPI again each time). One VPS
# piled up 100 mcp-google-sheets processes and 6.9 GB of RAM that way. With a longer TTL the
# health round itself keeps the session warm.
_IDLE_TTL = 900

# Seconds a tools/list answer is reused on the same live session. Each tool list the hub keeps
# (per mode, plugin set, bot or coding session) was rebuilt every minute by asking every server
# for all its tools and parsing the answer on the event loop, which showed up on /health/loop
# several times an hour at over a second each. A server's tools only change with a new process or
# config (both mean a new session) or when it sends `notifications/tools/list_changed`. Health
# checks and the Test button bypass this and ask for real.
_TOOLS_TTL = 600

# Seconds during which a source whose start just failed is answered with an error at once,
# without spawning it again (see SessionPool.call_tool).
_DOWN_TTL = 60

# Transport "internal": connection name -> module imported by McpInternalSession. Doubles as the
# allowlist in front of importlib.import_module.
_INTERNAL = {'botcake': 'botcake_mcp', 'substack': 'substack_mcp', 'http_api': 'http_api_mcp'}

# How many connections a chat turn's discovery opens at the same time, so that thirty `npx`
# processes do not all start together.
_DIAL_SONG_SONG = 8

# The start-up warm pass opens even fewer at once. Nobody waits for it, and it runs while the
# server is still answering its first requests: eight Node or Python runtimes starting together,
# some installing packages into a cold cache, used up a small VPS's disk and memory right after
# an update and the server dropped requests. NAOTA_MCP_WARM_PARALLEL overrides it.
_WARM_DEFAULT = '3'

# Per-connection caps in seconds, for discovery (NAOTA_MCP_DISCOVER_TIMEOUT) and for the warm pass
# (NAOTA_MCP_WARM_TIMEOUT). Zero or less means no cap.
_DISCOVER_CAP_DEFAULT = '20'
_WARM_CAP_DEFAULT = '180'

# Budget for the stdio handshake, measured by the session itself rather than by whoever waits on
# it. A cold start, when npx has never installed the package, includes the download and gets the
# longer one. See McpStdioSession.ensure_init.
_HANDSHAKE_TIMEOUT = '90'
_INSTALL_TIMEOUT = '300'

# Room for this many stderr lines per stdio session: a nested Python traceback (uvx failing at
# import) easily runs past 20 lines, and the line naming the cause comes last.
_STDERR_KEPT = 50

# Functions called with the session key (the connection id) when a stdio MCP process ends. They
# run on the event loop, so they must be quick and must not raise.
STDIO_EXIT_LISTENERS: list = []

# Ever increasing session numbers. Unlike id(obj) they are never handed out twice.
_SESSION_NUMBERS = itertools.count(1)

# Characters a model accepts in a function name: ^[a-zA-Z0-9_-]{1,64}$.
_UNSAFE_FN_CHARS = re.compile(r'[^a-zA-Z0-9_-]')

# Phrases a server uses to say our session is gone. The spec answers 404 for a deleted session,
# but the TypeScript SDK most servers are built on answers 400 with one of these in the body.
_DEAD_SESSION_HINTS = (
    'session not found',
    'no valid session',
    'session expired',
    'invalid session',
    'session id',
    'mcp-session-id',
    'session has expired',
)

# Failures that certainly happened before the request reached the server.
_UNSENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, ConnectionError)

_TIMEOUT_ERRORS = (asyncio.TimeoutError, TimeoutError)

# A stdio line that is not a JSON-RPC message (npx progress, log noise).
_NOISE = object()

# Returned by one connection's discovery when it produced nothing usable this round.
_MISSED = object()


def _owner_tz_env(own_env) -> dict:
    """The `TZ` a local MCP server should run with: the timezone chosen in Settings.

    A POS or chat server that decides what "today" is reads its own process clock, and on a VPS
    that clock is UTC: "orders today" asked at 6am in Vietnam returned yesterday's orders. Giving it
    the owner's zone lines its days up with Naota's. A connector with its own `TZ` keeps it.
    Skipped on Windows, whose C runtime expects the POSIX "EST5EDT" form and would misread an IANA
    name, which is worse than leaving the machine's local time alone.
    """
    if os.name == 'nt' or 'TZ' in (own_env or {}):
        return {}
    zone = ''
    # A missing or broken setting must never keep an MCP server from starting.
    with contextlib.suppress(Exception):
        import localefmt

        zone = localefmt.valid_tz(localefmt.ten_tz())
    return {'TZ': zone} if zone else {}


def _env_number(variable, fallback, cast=float):
    """`cast` of an environment variable (or of `fallback` when unset); None when unreadable."""
    try:
        return cast(os.getenv(variable, fallback))
    except (TypeError, ValueError):
        return None


def _env_seconds(variable, fallback):
    """A positive number of seconds from the environment, else `fallback`."""
    seconds = _env_number(variable, fallback)
    return seconds if seconds is not None and seconds > 0 else float(fallback)


def _optional_cap(variable, fallback):
    """Seconds from the environment, or None (no cap) when the value is zero or less."""
    seconds = _env_number(variable, fallback)
    if seconds is None:
        seconds = float(fallback)
    return seconds if seconds > 0 else None


def _mark_exception_seen(future):
    """Done callback: fetch a background task's exception so asyncio does not warn about it."""
    if not future.cancelled():
        future.exception()


def _running_loop_or_none():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _json_or(text, fallback):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return fallback


def _initialize_params():
    return {
        'protocolVersion': PROTOCOL,
        'capabilities': {},
        'clientInfo': {'name': 'naota', 'version': '1.0'},
    }


def _build_message(method, params, request_id):
    """A JSON-RPC message; `request_id` None makes it a notification."""
    message = {'jsonrpc': '2.0', 'method': method}
    if request_id is not None:
        message['id'] = request_id
    if params is not None:
        message['params'] = params
    return message


def _call_params(name, arguments):
    return {'name': name, 'arguments': arguments or {}}


def _tools_of(reply):
    """The tool list inside a tools/list answer ([] when there is none)."""
    result = (reply or {}).get('result') or {}
    return result.get('tools', []) or []


async def _ask_tools(session):
    return await session.list_tools()


def sanitize_fn(name):
    """A function name a model accepts (see `_UNSAFE_FN_CHARS`)."""
    return _UNSAFE_FN_CHARS.sub('_', name)[:64]


def _mk_fn(namespace, tool_name, taken):
    """The model-facing function name for `tool_name` of connection `namespace`, not yet in
    `taken`.

    The limit is 64 characters, and simply cutting `ns__tool` at 64 let a long namespace swallow
    the tool part, so every tool of that connection ended up with the same name. The tool part is
    kept whole instead; the namespace is shortened and tagged with 4 hex characters of its hash.
    A name already taken gets a numeric suffix.
    """
    tool_part = _UNSAFE_FN_CHARS.sub('_', str(tool_name))
    ns_part = _UNSAFE_FN_CHARS.sub('_', str(namespace))
    name = f'{ns_part}__{tool_part}'
    if len(name) > 64:
        tag = hashlib.md5(ns_part.encode('utf-8')).hexdigest()[:4]
        room = max(4, 58 - len(tool_part))
        name = f'{ns_part[:room]}{tag}__{tool_part}'[:64]
    candidate, number = name, 2
    while candidate in taken:
        suffix = f'_{number}'
        candidate = name[: 64 - len(suffix)] + suffix
        number += 1
    return candidate


def _content_text(item):
    """Text of one content block of a tool result."""
    if item.get('type') == 'text':
        return item.get('text', '')
    # Images land in the brain and show up in the chat (tool_images.py); anything else is
    # passed on as JSON.
    note = tool_images.note_for(item)
    return note if note is not None else json.dumps(item, ensure_ascii=False)


def _format_result(reply):
    """A JSON-RPC tools/call answer as the text a model reads."""
    reply = reply or {}
    if 'error' in reply:
        return 'ERROR: ' + json.dumps(reply['error'], ensure_ascii=False)[:500]
    outcome = reply.get('result') or {}
    blocks = outcome.get('content') or []
    pieces = [_content_text(block) for block in blocks if isinstance(block, dict)]
    text = '\n'.join(piece for piece in pieces if piece)
    if outcome.get('isError'):
        return 'ERROR: ' + (text or 'tool error')
    return text or json.dumps(outcome, ensure_ascii=False)[:2000]


class McpHttpError(Exception):
    """The MCP server answered with an HTTP error status (401, 5xx...).

    This has to be an exception and not a quiet empty answer: everything above decides from
    "did it raise" whether to rebuild the session, report the source as missing and paint the
    health light red. Turning an HTTP error into an empty tool list hides a loud failure behind a
    green light; `_la_phien_chet` tells what that cost once.
    """


def _error_sentence(body):
    """The reason a refused request gives in its JSON body ('' when it gives none)."""
    body = body or {}
    message = (body.get('error') or {}).get('message')
    if message:
        return str(message)
    # Some servers send an error status together with a tool result that holds the reason
    # (Google Maps: 400 with an isError result saying the API key is not valid).
    outcome = body.get('result')
    if isinstance(outcome, dict) and outcome.get('isError'):
        blocks = [block for block in outcome.get('content') or [] if isinstance(block, dict)]
        return ' '.join(str(block.get('text') or '') for block in blocks).strip()
    return ''


def _match_sse(text, wanted_id):
    """The event-stream message answering request `wanted_id` ({} when none does)."""
    for row in (text or '').splitlines():
        row = row.strip()
        if not row.startswith('data:'):
            continue
        event = _json_or(row[5:].strip(), _NOISE)
        if event is not _NOISE and event.get('id') == wanted_id:
            return event
    return {}


def _read_http_reply(response, wanted_id):
    kind = (response.headers.get('content-type') or '').lower()
    if 'text/event-stream' in kind:
        return _match_sse(response.text, wanted_id)
    try:
        return response.json()
    except Exception:
        return {'error': {'code': response.status_code, 'message': (response.text or '')[:300]}}


class McpHttpSession:
    """One HTTP MCP server: a long-lived httpx client plus the session id the server gave us."""

    def __init__(self, endpoint, headers=None):
        self.url = endpoint
        self.base_headers = dict(headers or {})
        self.session_id = None
        self._seq = 0
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10))
        self._init_done = False
        self._lock = asyncio.Lock()

    def _request_headers(self):
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json, text/event-stream',
            **self.base_headers,
        }
        if self.session_id:
            headers['Mcp-Session-Id'] = self.session_id
            headers['MCP-Protocol-Version'] = PROTOCOL
        return headers

    def _la_phien_chet(self, response) -> bool:
        """Does this error status mean "shake hands again" rather than a real failure?

        A server may drop our session whenever it likes: it expired, they redeployed, or a load
        balancer moved us to another machine. The spec then answers 404 and expects the client to
        start a new session. Naota used to ignore the status code, so a 404 with a JSON-RPC body
        was read as a normal answer and tools/list came back empty without any error. That case
        hit a real shop's POS connection, and nothing anywhere said so:
          - `SessionPool._retry` only rebuilds on an exception, so the dead session stayed in the
            pool, and each use refreshed its idle clock, so the 15 minute sweep never reached it
            while the user kept trying.
          - discovery skipped a source with zero tools without reporting it missing, so the hub
            froze an incomplete tool list for a minute at a time.
          - the health check saw no exception and showed the connection green with 0 tools.
        The user saw a green connection, full permissions, no POS tools in any brain, and the
        problem "fixing itself" after 15 to 20 minutes, when the idle sweep finally closed it.
        """
        # Without a session a 404 means a wrong URL, not a dropped session.
        held = bool(self.session_id)
        status = response.status_code
        if not held or status not in (400, 404):
            return False
        if status == 404:
            return True
        body = (response.text or '').lower()
        return any(hint in body for hint in _DEAD_SESSION_HINTS)

    @staticmethod
    def _tom_tat_loi(response) -> str:
        """A short reason for a person: the JSON-RPC message if there is one, else the raw body."""
        try:
            reason = _error_sentence(response.json())
        except Exception:
            reason = ''
        return reason[:300] if reason else (response.text or '').strip()[:300]

    async def _handshake(self):
        """`initialize` then `notifications/initialized`. Takes no lock and never reopens.

        `_init_done` is set only once initialize really succeeded. Setting it regardless meant one
        failed initialize (a wrong key, a 5xx while the server was booting) marked the session as
        ready for good, and every later request was sent into a session that never existed.
        """
        reply = await self._rpc('initialize', _initialize_params(), allow_reopen=False)
        if isinstance(reply, dict) and reply.get('error'):
            detail = json.dumps(reply['error'], ensure_ascii=False)[:300]
            raise McpHttpError('initialize lỗi: ' + detail)
        await self._rpc('notifications/initialized', notify=True, allow_reopen=False)
        self._init_done = True

    async def _reopen(self, seen_session):
        """Start a new session after the server said ours is gone. `seen_session` is the one we
        held when the error came back; if another caller already replaced it, there is nothing
        left to do."""
        async with self._lock:
            if self._init_done and self.session_id != seen_session:
                return
            self.session_id = None
            self._init_done = False
            await self._handshake()

    async def _rpc(self, method, params=None, notify=False, allow_reopen=True):
        self._seq += 1
        message = _build_message(method, params, None if notify else self._seq)
        reply = await self._client.post(self.url, headers=self._request_headers(), json=message)
        new_session = reply.headers.get('mcp-session-id')
        if new_session:
            self.session_id = new_session
        if reply.status_code >= 400:
            # No reopening during the handshake: an initialize answered 404 would call itself
            # again, and `_reopen` would wait for the lock `ensure_init` is holding.
            if allow_reopen and self._la_phien_chet(reply):
                await self._reopen(self.session_id)
                return await self._rpc(method, params, notify=notify, allow_reopen=False)
            raise McpHttpError(f'HTTP {reply.status_code}: {self._tom_tat_loi(reply)}')
        return None if notify else _read_http_reply(reply, message.get('id'))

    async def ensure_init(self):
        async with self._lock:
            if not self._init_done:
                await self._handshake()

    async def _request(self, method, params=None):
        await self.ensure_init()
        return await self._rpc(method, params)

    async def list_tools(self):
        return _tools_of(await self._request('tools/list'))

    async def call_tool(self, name, arguments):
        return _format_result(await self._request('tools/call', _call_params(name, arguments)))

    async def close(self):
        with contextlib.suppress(Exception):
            await self._client.aclose()


def npx_node_argv(launcher_path) -> list | None:
    """`npx.cmd` turned into `[node.exe, npx-cli.js]` of the same Node install, so Windows never
    has to start npx through cmd.exe.

    cmd.exe mangles quotes: when the text after /c begins with a quote it removes the first and
    the last one, so `"C:\\Program Files\\nodejs\\npx.cmd" --user-data-dir "C:\\My Naota\\x"`
    died with "'C:\\Program' is not recognized". Node installs into Program Files by default, so
    any argument with a space broke, and cmd also expands `% ^ & |`. zalo_cli.npx_command does
    the same thing. None when the path is not npx.cmd or npm is not where Node puts it; the
    caller then keeps the cmd.exe route.
    """
    launcher = Path(str(launcher_path))
    if launcher.name.lower() not in ('npx.cmd', 'npx.bat'):
        return None

    def node_candidates():
        yield launcher.parent / 'node.exe'
        on_path = shutil.which('node')
        if on_path:
            yield Path(on_path)

    for node in node_candidates():
        npx_cli = node.parent / 'node_modules' / 'npm' / 'bin' / 'npx-cli.js'
        if node.is_file() and npx_cli.is_file():
            return [str(node), str(npx_cli)]
    return None


async def _run_cleanup(fn, *args):
    """Run an orphan cleanup in a thread. A failing cleanup must never block a session."""
    try:
        await asyncio.to_thread(fn, *args)
    except Exception as err:  # noqa: BLE001
        print(f'[mcp orphans] {type(err).__name__}: {err}', file=sys.stderr)


def _parse_frame(raw):
    """One stdout line as a JSON-RPC message, or `_NOISE` for blank lines and non-JSON output."""
    text = raw.decode('utf-8', 'replace').strip()
    return _json_or(text, _NOISE) if text else _NOISE


class McpStdioSession:
    def __init__(self, command, args=None, env=None, label='', key=''):
        self.command = command
        self.args = [*(args or [])]
        self.env = {name: str(value) for name, value in (env or {}).items() if value is not None}
        self.label = label if label else command
        # The pool key (connection id). The process is recorded under it (mcp_orphans) so a later
        # server lifetime can kill it if this one dies without closing it.
        self.key = str(key or '')
        self.proc = None
        self._closed = False
        self._seq = 0
        # Requests and answers share one pipe, one at a time.
        self._lock = asyncio.Lock()
        # Set when the server sends notifications/tools/list_changed after our last tools/list.
        self.tools_changed = False
        self._stderr = deque(maxlen=_STDERR_KEPT)
        self._stderr_task = None
        self._init_done = False
        self._init_task = None
        self._cold_start = False
        # What npx_cache.prepare found before the last spawn. It picks the handshake budget and
        # which npx folder this session claims while it starts.
        self.npx_check = {}
        # Why the last handshake failed ('' when none did). A later attempt still starting is
        # then not a first download, and the health check reports this instead.
        self.last_init_error = ''

    def is_starting(self):
        """The process runs but has not answered `initialize` yet."""
        job = self._init_task
        return job is not None and not job.done()

    def _argv(self):
        # Search the venv's own bin folder as well: uv/uvx installed from requirements live there
        # and are usually missing from the system PATH, and PyPI connectors (uvx ...) need them.
        search_path = os.pathsep.join(
            (str(Path(sys.executable).parent), os.environ.get('PATH', ''))
        )
        program = shutil.which(self.command, path=search_path) or self.command
        import npx_cache

        extra = self.args
        if npx_cache.online_pending(self._npx_memory_key()):
            # The previous start tripped over npm's stale cached package list: ask the registry.
            extra = npx_cache.online_args(extra)
        if not str(program).lower().endswith(('.cmd', '.bat')):
            return [program, *extra]
        # CreateProcess cannot run a .cmd or .bat file itself (npx is npx.cmd on Windows).
        direct = npx_node_argv(program)
        return [*(direct or ['cmd.exe', '/c', program]), *extra]

    def _npx_memory_key(self) -> str:
        """Under which name `npx_cache.want_online` remembers this server: the connection id, or
        the command line when there is none. It lives in that module rather than on this object
        because the pool replaces a session whose handshake failed."""
        own = getattr(self, 'key', '')
        return own or f'{self.command} ' + ' '.join(str(part) for part in self.args)

    async def _copy_stderr_lines(self):
        while self.proc and self.proc.stderr:
            chunk = await self.proc.stderr.readline()
            if not chunk:
                return
            self._stderr.append(chunk.decode('utf-8', 'replace').rstrip())

    def _tell_exit_listeners(self):
        for listener in list(STDIO_EXIT_LISTENERS):
            try:
                listener(self.key)
            except Exception as err:  # noqa: BLE001 - a listener must never break the session
                print(f'[mcp stdio exit] listener: {type(err).__name__}: {err}', file=sys.stderr)

    async def _pump_stderr(self):
        try:
            with contextlib.suppress(Exception):
                await self._copy_stderr_lines()
        finally:
            # The pipe closed, so the process is gone (or we closed it). Whoever keeps state per
            # process hears it now rather than at its next call; the Zalo read loop restarts
            # naota-zalo right away.
            self._tell_exit_listeners()

    def alive(self):
        process = self.proc
        return process is not None and process.returncode is None

    def single_socket_home(self) -> str:
        """The private HOME of a Zalo `mcp start` session, '' for any other server. A Zalo
        account keeps one live socket per HOME."""
        home = str(self.env.get('HOME') or '')
        tokens = [str(part) for part in self.args]
        if not home or 'zalo' not in ' '.join(tokens).lower():
            return ''
        starts_mcp = any(pair == ('mcp', 'start') for pair in zip(tokens, tokens[1:]))
        return home if starts_mcp else ''

    def stderr_lines(self) -> list:
        return [*self._stderr]

    # asyncio caps a StreamReader line at 64 KB by default, and the tools/list answer of
    # workspace-mcp is a single NDJSON line of several hundred KB: readline() failed with
    # LimitOverrun (a ValueError in disguise). 16 MB leaves plenty of room.
    _STREAM_LIMIT = 16 * 1024 * 1024

    async def _reap_leftovers(self):
        # The first stdio start of this server lifetime kills whatever an earlier lifetime left
        # behind (crash, kill -9, updater). Two live `mcp start` for one Zalo account means Zalo
        # feeds only one of them, and the bot reads the other one and goes quiet.
        await _run_cleanup(mcp_orphans.reap_all)
        # A Zalo account allows one live socket, so any other `mcp start` on this connection's
        # HOME, from any lifetime, would push out the one about to start.
        home = self.single_socket_home()
        if home:
            await _run_cleanup(mcp_orphans.reap_same_home, home)

    def _child_environment(self):
        # Third-party servers get none of the server's own credentials (child_env, after
        # Harness2#37); a key this connection needs sits in its own env and goes back in here.
        env = {**child_env.for_mcp(), **_owner_tz_env(self.env), **self.env}
        held_back = child_env.withheld_from_mcp(given=self.env)
        if held_back:
            print(
                f'[mcp] {self.label}: not passing {", ".join(held_back[:8])} from the server\'s '
                "environment; set it in this connection's env if the server needs it",
                file=sys.stderr,
            )
        return env

    def _refuse_if_closed(self, kill_first=False):
        if not self._closed:
            return
        if kill_first:
            self._kill_tree()
        raise ConnectionError('phiên đã đóng')

    async def start(self):
        self._refuse_if_closed()
        await self._reap_leftovers()
        env = self._child_environment()
        pipe = asyncio.subprocess.PIPE
        argv = self._argv()
        kwargs = {}
        if os.name == 'nt':
            kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        else:
            # A process group of its own for the whole child tree, so `_kill_tree` can reach the
            # grandchildren too: killing only uvx once left the real server orphaned, and 96 of them ate
            # a VPS's memory.
            kwargs['start_new_session'] = True
        self.proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=pipe,
            stdout=pipe,
            stderr=pipe,
            env=env,
            limit=self._STREAM_LIMIT,
            **kwargs,
        )
        self._stderr_task = asyncio.ensure_future(self._pump_stderr())
        # close() may have run while the process was being created: it found nothing to kill,
        # and the pool has already let go of this object, so nobody else would ever close it.
        self._refuse_if_closed(kill_first=True)
        mcp_orphans.record(self.key, self.proc.pid, self.args)

    def _err_tail(self, lines=8, limit=900):
        useful = [line for line in self._stderr if line.strip()]
        if not useful:
            return ''
        joined = ' | '.join(useful[-lines:])
        # A Python traceback names the cause on its LAST line ("ModuleNotFoundError: ..."), so
        # the end is what must survive the cut; the start is mostly long uv cache paths.
        return joined if len(joined) <= limit else '...' + joined[-limit:]

    async def _await_stderr_drain(self):
        # The process just died, but `_pump_stderr` runs on its own and may not have read the
        # whole traceback yet. Give it until EOF (which comes at once for a dead process) before
        # building the error, or the message quotes half a log.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.proc.wait(), timeout=1.0)
        reader = self._stderr_task
        if reader:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(reader), timeout=0.5)

    async def _rpc(self, method, params=None, notify=False, timeout=120):
        if not self.alive():
            # A ConnectionError says nothing was sent yet, so the pool may retry even a tool
            # that writes.
            reason = self._err_tail() or 'không rõ lý do'
            raise ConnectionError(f'process chết ({reason})')
        self._seq += 1
        message = _build_message(method, params, None if notify else self._seq)
        writer = self.proc.stdin
        writer.write((json.dumps(message, ensure_ascii=False) + '\n').encode('utf-8'))
        await writer.drain()
        if notify:
            return None
        return await self._await_reply(message['id'], timeout)

    async def _await_reply(self, wanted, timeout):
        give_up_at = time.time() + timeout
        while True:
            left = give_up_at - time.time()
            if left <= 0:
                raise TimeoutError(f'tool không phản hồi sau {timeout}s')
            raw = await asyncio.wait_for(self.proc.stdout.readline(), timeout=left)
            if not raw:
                await self._await_stderr_drain()
                reason = self._err_tail() or 'exit?'
                raise RuntimeError(f'process đóng stdout ({reason})')
            frame = _parse_frame(raw)
            if frame is _NOISE:
                continue
            if frame.get('id') == wanted:
                return frame
            if frame.get('method') == 'notifications/tools/list_changed':
                # The pool's copy of the tool list is out of date (SessionPool.cached_tools).
                self.tools_changed = True
            # Other notifications and server requests are ignored: Naota does no sampling.

    async def ensure_init(self):
        """Do the MCP handshake once per process, in a task of its own.

        The first start of an `npx -y` / `uvx` server includes downloading the package, which can
        outlast the 20 seconds a chat turn gives one source (`tran_dial`). When the handshake ran
        in the caller's coroutine, a caller that gave up cancelled it, and discovery then closed
        the session: a SIGKILL on the whole process tree in the middle of `npm install`. The
        half-unpacked npx folder left behind looked installed to npx afterwards
        (mcp-server-gsc failed with MODULE_NOT_FOUND on every start).
        As a separate task the handshake outlives a caller that stops waiting, the next caller
        waits on the same task, and the session's own budget still stops a server that never
        answers.
        """
        if not self._init_done:
            job = self._init_task
            if job is None or job.done():
                job = self._init_task = asyncio.ensure_future(self._handshake_once())
                job.add_done_callback(_mark_exception_seen)
            await asyncio.shield(job)

    def _handshake_budget(self):
        if self._cold_start:
            return _env_seconds('NAOTA_MCP_INSTALL_TIMEOUT', _INSTALL_TIMEOUT)
        return _env_seconds('NAOTA_MCP_INIT_TIMEOUT', _HANDSHAKE_TIMEOUT)

    async def _handshake_once(self):
        async with self._lock:
            if not self._init_done:
                await self._spawn_and_greet()

    async def _spawn_and_greet(self):
        if not self.alive():
            await self._repair_npx_folder()
            await self.start()
        import npx_cache

        claimed = self.npx_check.get('dir') if self._cold_start else None
        npx_cache.claim(claimed)
        try:
            await self._rpc('initialize', _initialize_params(), timeout=self._handshake_budget())
            await self._rpc('notifications/initialized', notify=True)
            self._init_done = True
            self.last_init_error = ''
            npx_cache.online_done(self._npx_memory_key())
        except Exception as err:
            # A process whose handshake failed is never reused: a second initialize sent to the
            # same pid kept a server that hangs at start-up alive forever, showing as "starting"
            # in every discovery round. It is killed now, and the next ensure_init spawns a fresh
            # one through start(), checking the npx folder again.
            self.last_init_error = f'{type(err).__name__}: {err}'[:300]
            await self._discard_process()
            if npx_cache.stale_metadata(' '.join(self._stderr) + ' ' + str(err)):
                npx_cache.want_online(self._npx_memory_key())
            raise
        finally:
            npx_cache.release(claimed)

    async def _repair_npx_folder(self):
        """Before a (re)start: an `npx -y` package whose first install was interrupted leaves a
        folder npx keeps reusing (MODULE_NOT_FOUND on every start), so it is moved aside and npx
        installs again. Also forgets the stderr of an earlier failed run."""
        import npx_cache

        self._stderr.clear()
        env = {**child_env.for_mcp(), **self.env}
        try:
            self.npx_check = await asyncio.to_thread(
                npx_cache.prepare, self.command, self.args, env
            )
        except Exception as err:  # noqa: BLE001 - the check must never block a session
            self.npx_check = {'state': 'error', 'error': f'{type(err).__name__}: {err}'}
        self._cold_start = self.npx_check.get('state') in ('absent', 'repaired')

    async def _end_process(self, wait_limit=None):
        """Kill the process tree, wait for it (best effort) and strike it from mcp_orphans."""
        process = self.proc
        if process is None:
            return
        with contextlib.suppress(Exception):
            self._kill_tree()
            finished = process.wait()
            await (
                finished if wait_limit is None else asyncio.wait_for(finished, timeout=wait_limit)
            )
        mcp_orphans.forget(self.key, process.pid)

    async def _discard_process(self):
        """Kill the process tree but keep the session usable for a fresh start. Best effort,
        close() tries again."""
        await self._end_process(wait_limit=5)

    async def _exchange(self, method, params, timeout, listing=False):
        """One request after the handshake, holding the pipe until its answer is read."""
        await self.ensure_init()
        async with self._lock:
            if listing:
                # A list_changed notice read during this very request sets the flag again.
                self.tools_changed = False
            return await self._rpc(method, params, timeout=timeout)

    async def list_tools(self):
        return _tools_of(await self._exchange('tools/list', None, 60, listing=True))

    async def call_tool(self, name, arguments):
        return _format_result(
            await self._exchange('tools/call', _call_params(name, arguments), 120)
        )

    def _kill_tree(self):
        """Kill the whole process tree, not just the launcher.

        start() gives the child its own session, so on POSIX the group id equals the child's pid
        and killing that group also reaches grandchildren, even after the launcher itself died
        (a group lives as long as any member does). winproc.kill_tree never touches the server's
        own group, and when the child is not a group leader (a process from before sessions were
        separated) it reports failure and only the launcher is killed, as before.
        """
        if not winproc.kill_tree(self.proc.pid):
            with contextlib.suppress(Exception):
                self.proc.kill()

    async def close(self):
        # Deliberately no alive() check: when the launcher died first (a crash at import), its
        # children can still be running as orphans, and the group must be swept anyway.
        self._closed = True
        await self._end_process()


class McpInternalSession:
    """A connector implemented by a module of this repo (botcake_mcp and friends)."""

    def __init__(self, connection_name, spec):
        self.module = importlib.import_module(_INTERNAL[connection_name])
        self.spec = spec

    async def list_tools(self):
        lister = self.module.list_tools
        return await lister(self.spec)

    async def call_tool(self, name, arguments):
        invoke = self.module.call
        return await invoke(name, arguments or {}, self.spec)

    async def close(self):
        pass


def _sorted_items(mapping):
    return tuple(sorted((mapping or {}).items()))


def _spec_hash(spec):
    """Fingerprint of what a session is built from; a change means a new session."""
    transport = spec.get('transport') or 'http'
    if transport == 'stdio':
        identity = (
            spec.get('command'),
            tuple(spec.get('args') or []),
            _sorted_items(spec.get('env')),
        )
    elif transport == 'internal':
        identity = (spec.get('internal'), _sorted_items(spec.get('secrets')))
    else:
        headers = dict(spec.get('headers') or {})
        if spec.get('oauth_conn_id'):
            # An OAuth bearer changes at every refresh. Counting it closed the live session each
            # time, together with any tool call running on it (a Canva design half generated).
            # `_get` hands the new token to the open session instead.
            headers.pop('Authorization', None)
        identity = (spec.get('url'), _sorted_items(headers))
    return hash(identity)


def _pool_key(spec):
    return spec.get('key') or _spec_hash(spec)


def _loop_accepts_work(loop):
    return loop is not None and not loop.is_closed() and loop.is_running()


class SessionPool:
    """Keeps MCP sessions open between messages, one per connection key.

    Each entry is a dict: `obj` the session, `hash` its spec fingerprint, `last` its last use,
    `epoch` its number, `ban` how many tool calls are running on it, `stale` when it waits to be
    replaced, and `tools` / `tools_at` its last tool list.
    """

    def __init__(self):
        self._sessions = {}
        # key -> (when, spec fingerprint, error) for a source whose START just failed; see call_tool.
        self._failed_starts = {}
        # key -> why the last handshake failed. Kept here and not only on the session, because
        # `_retry` replaces a session whose handshake failed while others wait on it, and the new
        # one must not look like a first start. A successful tools/list clears it.
        self._handshake_errors = {}
        # The event loop the sessions run on, noted at each `_get`. A session dropped from a
        # worker thread is closed on it (see `_close_later`).
        self._home_loop = None
        # Close tasks in flight; the loop itself only holds weak references to tasks.
        self._pending_closes = set()

    def _close_later(self, obj):
        """Close a session the pool just let go of, without waiting for it.

        Reported in the field: two Zalo accounts in two brains, and signing in the second one cut
        the first off for good. The QR sign-in saves its connection from a worker thread
        (`zalo_login._reader`), and `mcp_hub.invalidate_cache` dropped every session from there.
        With no running loop in that thread this did nothing, so the first account's
        `naota-zalo mcp start` kept running outside the pool while the read loop started a second
        one on the same HOME, and the two kept pushing each other out. Windows and macOS never
        reaped the leftover (`mcp_orphans.reap_same_home` relies on /proc). Now the close is sent
        to the sessions' own loop, and with no loop known the process tree is killed right here.
        """
        current = _running_loop_or_none()
        home = self._home_loop
        if current is not None and (home is None or home is current or home.is_closed()):
            closing = current.create_task(obj.close())
            self._pending_closes.add(closing)
            closing.add_done_callback(self._pending_closes.discard)
            return
        if _loop_accepts_work(home):
            try:
                asyncio.run_coroutine_threadsafe(obj.close(), home)
                return
            except RuntimeError:
                pass  # that loop shut down in between: kill below
        self._kill_now(obj)

    @staticmethod
    def _kill_now(obj):
        killer = getattr(obj, '_kill_tree', None)
        if not callable(killer) or getattr(obj, 'proc', None) is None:
            return
        try:
            killer()
        except Exception as err:  # noqa: BLE001 - closing must never raise into the caller
            print(f'[mcp_client] close from a thread: {type(err).__name__}: {err}', file=sys.stderr)

    def _should_reap(self, key, entry, checked_at):
        # Never while a tool call runs on it: closing a stdio session SIGKILLs its whole process
        # tree (`McpStdioSession.close`), and the order or message being sent with it. A call
        # longer than _IDLE_TTL is rare but real.
        if entry.get('ban'):
            return False
        if checked_at - entry['last'] > _IDLE_TTL:
            return True
        # Marked stale while it was still starting (see `invalidate`): closed as soon as the
        # handshake is over, used or not, since a disabled connection is never used again.
        return bool(entry.get('stale')) and not self.is_starting_key(key)

    def _sweep(self):
        checked_at = time.time()
        expired = [
            key
            for key, entry in self._sessions.items()
            if self._should_reap(key, entry, checked_at)
        ]
        for key in expired:
            dropped = self._sessions.pop(key, None)
            if dropped:
                self._close_later(dropped['obj'])

    def _make(self, spec):
        transport = spec.get('transport') or 'http'
        if transport == 'internal':
            return McpInternalSession(spec.get('internal', ''), spec)
        if transport != 'stdio':
            return McpHttpSession(spec.get('url', ''), spec.get('headers'))
        return McpStdioSession(
            spec.get('command', ''),
            spec.get('args'),
            spec.get('env'),
            label=spec.get('label', ''),
            key=spec.get('key') or '',
        )

    def _outdated(self, key, entry, fingerprint):
        """The entry must be replaced: its spec changed (key, URL, env), or it was marked stale
        while starting and now that its handshake is over no tool call runs on it (closing it
        then would kill that call). Changing env or token during a first install still closes the
        starting process; the npx repair (`npx_cache`) cleans the half-installed folder later."""
        if entry['hash'] != fingerprint:
            return True
        return bool(entry.get('stale')) and not entry.get('ban') and not self.is_starting_key(key)

    def _get(self, spec):
        current = _running_loop_or_none()
        if current is not None:
            self._home_loop = current
        self._sweep()
        key, fingerprint = _pool_key(spec), _spec_hash(spec)
        entry = self._sessions.get(key)
        if entry and self._outdated(key, entry, fingerprint):
            self._close_later(entry['obj'])
            self._sessions.pop(key, None)
            entry = None
        if not entry:
            entry = {
                'obj': self._make(spec),
                'hash': fingerprint,
                'last': time.time(),
                'epoch': next(_SESSION_NUMBERS),
            }
            self._sessions[key] = entry
        elif isinstance(entry['obj'], McpHttpSession):
            # Carry the current OAuth bearer over to the open session.
            entry['obj'].base_headers = dict(spec.get('headers') or {})
        entry['last'] = time.time()
        return key, entry['obj']

    def _entry(self, spec):
        return self._sessions.get(_pool_key(spec))

    def _session_obj(self, key):
        return (self._sessions.get(key) or {}).get('obj')

    def stderr_lines(self, key) -> list:
        """Last stderr lines of the live stdio session under `key` ([] when there is none)."""
        reader = getattr(self._session_obj(key), 'stderr_lines', None)
        return list(reader()) if callable(reader) else []

    def session_pid(self, key) -> int:
        """Pid (the process group too, on POSIX) of the live stdio session under `key`, else 0."""
        process = getattr(self._session_obj(key), 'proc', None)
        if process is None or process.returncode is not None:
            return 0
        return int(getattr(process, 'pid', 0) or 0)

    def epoch(self, spec) -> int:
        """Number of the live session for this spec, 0 when there is none.

        It changes whenever the session is rebuilt (process died, config changed, idle close).
        Servers that keep state inside their process need it: naota-zalo numbers its message
        buffer from 1 after every start, so a read cursor carried across a rebuild would skip
        new messages.
        """
        entry = self._entry(spec)
        return int(entry.get('epoch') or 0) if entry else 0

    def _adjust_busy(self, key, step):
        entry = self._sessions.get(key)
        if entry is not None:
            entry['ban'] = max(0, int(entry.get('ban', 0)) + step)
            entry['last'] = time.time()

    def dang_goi_tool(self, spec) -> bool:
        """A tool call is running on this spec's session.

        Discovery needs this: a tools/list that times out on a busy session was only queued
        behind the lock and never sent a byte, which is a different thing from a server that hung
        in the middle of a request."""
        return self.dang_ban_theo_key(_pool_key(spec))

    @staticmethod
    def _answer_still_good(entry, spec):
        if not entry or entry.get('stale') or entry['hash'] != _spec_hash(spec):
            return False
        if not entry.get('tools') or time.time() - entry.get('tools_at', 0) > _TOOLS_TTL:
            return False
        session = entry['obj']
        if getattr(session, 'tools_changed', False):
            return False
        alive = getattr(session, 'alive', None)
        return not (callable(alive) and not alive())

    def cached_tools(self, spec):
        """The live session's last tools/list answer while it is recent, else None.

        None when there is no session, when it was replaced or marked stale, when its config
        changed, its process died or it announced new tools, or when the answer is older than
        _TOOLS_TTL. A hit counts as use of the session, as the real request would have, so the
        idle sweep still sees discovery as activity."""
        entry = self._entry(spec)
        if not self._answer_still_good(entry, spec):
            return None
        entry['last'] = time.time()
        return entry['tools']

    def tool_da_biet(self, spec):
        """Tool list from the last successful discovery on this session (None if there was none)."""
        return (self._entry(spec) or {}).get('tools')

    def is_starting(self, spec) -> bool:
        """The session for this spec is still in its handshake, often a first package download.

        Discovery or a health check that stops waiting must leave it alone: closing it kills
        `npx` / `uvx` halfway through an install. See McpStdioSession.ensure_init."""
        return self.is_starting_key(_pool_key(spec))

    def holds_spec(self, spec) -> bool:
        """A session is open under this spec's key, built from this very spec, and not stale."""
        entry = self._entry(spec)
        return bool(entry and not entry.get('stale') and entry['hash'] == _spec_hash(spec))

    def is_starting_key(self, key) -> bool:
        """`is_starting` by pool key (the connection id), for callers without a spec."""
        probe = getattr(self._session_obj(key), 'is_starting', None)
        return callable(probe) and bool(probe())

    def init_error(self, spec) -> str:
        """Why the last handshake for this spec failed; '' if none failed since the last success."""
        key = _pool_key(spec)
        own = getattr(self._session_obj(key), 'last_init_error', '') or ''
        return str(own) or str(self._handshake_errors.get(key) or '')

    def invalidate(self, key, defer_if_starting=False, defer_if_busy=False):
        """Close the session under `key`.

        `defer_if_starting`: a session still in its handshake (often a first package download)
        is only marked stale, because killing it leaves a half-installed npx folder and a second
        one started now would race it in that folder. `defer_if_busy`: the same for a session in
        the middle of a tool call, since closing kills the process tree and a message half sent.
        `_get` and `_sweep` close a stale session once that is over."""
        postpone = (defer_if_starting and self.is_starting_key(key)) or (
            defer_if_busy and self.dang_ban_theo_key(key)
        )
        if postpone:
            self._sessions[key]['stale'] = True
            return
        dropped = self._sessions.pop(key, None)
        if dropped:
            self._close_later(dropped['obj'])

    def dang_ban_theo_key(self, key) -> bool:
        """`dang_goi_tool` by key instead of spec.

        Deleting a connection only knows its id and cannot rebuild the spec (that needs decrypted
        secrets of a connection about to disappear). The pool key is that id, so look it up
        directly."""
        entry = self._sessions.get(key)
        return bool(entry and entry.get('ban'))

    async def close_now(self, key) -> bool:
        """Close the session and WAIT until its process is gone (unlike `invalidate`).

        Removing a connection's home folder needs this: a live stdio process holds files open in
        it, so deleting fails on Windows and, worse, half succeeds on POSIX. True if there was a
        session to close."""
        entry = self._sessions.pop(key, None)
        if not entry:
            return False
        try:
            await entry['obj'].close()
        except Exception as err:
            print(f'[mcp_client] close_now {key}: {type(err).__name__}: {err}', file=sys.stderr)
        return True

    async def close_all(self):
        for key in [*self._sessions]:
            entry = self._sessions.pop(key, None)
            if entry:
                with contextlib.suppress(Exception):
                    await entry['obj'].close()

    def _drop_failed(self, key, session):
        # Drop the session that failed, not whatever sits under the key by now: several callers
        # share one handshake task and fail together, and the first one's retry may already have
        # put a fresh session (often mid-install) there.
        if self._session_obj(key) is not session:
            return
        failure = getattr(session, 'last_init_error', '')
        if failure:
            self._handshake_errors[key] = session.last_init_error
        self.invalidate(key)

    async def _retry(self, spec, action, idempotent=True, busy=False):
        """Run action(session); on failure rebuild the session and run it once more.

        A call that is not idempotent (tools/call may send a message or create an order) is only
        tried again when the failure happened before the request was sent; a timeout halfway
        through is not repeated, so nobody receives a message twice and no order is duplicated.
        `busy=True` marks the session as running a tool while the action runs, so discovery and
        the idle sweep leave it alone."""
        key, session = self._get(spec)
        try:
            return await self._chay(key, session, action, busy)
        except Exception as err:
            self._drop_failed(key, session)
            if not (idempotent or isinstance(err, _UNSENT_ERRORS)):
                raise
        key, session = self._get(spec)
        # A second failure goes to the caller.
        return await self._chay(key, session, action, busy)

    async def _chay(self, key, session, action, busy):
        if busy:
            self._adjust_busy(key, 1)
            try:
                return await action(session)
            finally:
                self._adjust_busy(key, -1)
        return await action(session)

    @staticmethod
    async def _with_current_bearer(spec, force=False, rejected=''):
        """The spec carrying its OAuth connection's CURRENT bearer, or the spec unchanged.

        The hub keeps a route's spec for up to 15 minutes (mcp_hub `_CACHE_STALE_MAX`) with the
        header it had at discovery, so a call made after that token expired was sent with it and
        got 401. Asking oauth_mcp right before the request costs nothing while the token is valid
        and refreshes it when it is not."""
        conn_id = spec.get('oauth_conn_id')
        fresh_headers = None
        if conn_id:
            try:
                import oauth_mcp

                fresh_headers = await oauth_mcp.auth_headers(
                    conn_id, force=force, rejected=rejected
                )
            except Exception as err:
                label = spec.get('label') or conn_id
                print(f'[mcp oauth] {label}: {type(err).__name__}: {err}', file=sys.stderr)
        if not fresh_headers:
            return spec
        return {**spec, 'headers': {**(spec.get('headers') or {}), **fresh_headers}}

    @staticmethod
    def _bearer_of(spec):
        return (spec.get('headers') or {}).get('Authorization', '')

    async def _run_authorized(self, spec, attempt):
        """`attempt(spec)` with a fresh bearer; after a 401, refresh once more and try again. A
        401 means the server refused before doing anything, so repeating even a tool call cannot
        do it twice."""
        authorized = await self._with_current_bearer(spec)
        try:
            return await attempt(authorized)
        except McpHttpError as err:
            if not (authorized.get('oauth_conn_id') and str(err).startswith('HTTP 401')):
                raise
            used = self._bearer_of(authorized)
            renewed = await self._with_current_bearer(authorized, force=True, rejected=used)
            if self._bearer_of(renewed) == used:
                # No new token (the refresh token was revoked): the owner has to sign in again.
                raise
            return await attempt(renewed)

    async def list_tools(self, spec, fresh=False):
        """The tools of the server behind `spec`. Uses the live session's recent answer
        (`cached_tools`) unless `fresh`: a health check or the Test button must reach the server
        itself."""
        recent = None if fresh else self.cached_tools(spec)
        if recent is not None:
            return recent
        found = await self._run_authorized(
            spec, lambda current: self._retry(current, _ask_tools, idempotent=True)
        )
        key = _pool_key(spec)
        # Listing worked, so the source is back (Test button, health round): forget its failures.
        self._failed_starts.pop(key, None)
        self._handshake_errors.pop(key, None)
        # Remembered so a later discovery still has a list while the session is busy
        # (see `tool_da_biet`).
        entry = self._sessions.get(key)
        if entry is not None and found:
            entry.update(tools=found, tools_at=time.time())
        return found

    @staticmethod
    def _prepare_args(spec, tool, arguments):
        args = arguments or {}
        # The connector's required technical parameters (catalog `inject_args`) go in here,
        # because every path to a tool passes through this method: the hub `_guard`, the Test
        # button in `validate_connection`, the lazy layer's `run` meta-tool and the legacy route.
        # Adding them in `_guard` alone made the Test button go around them and show red on a
        # healthy connection. Whatever the model passed wins.
        extra = spec.get('inject_args') or {}
        if extra:
            try:
                import mcp_catalog

                args = mcp_catalog.merge_inject_args(args, extra)
            except Exception as err:
                label = spec.get('label')
                print(f'[mcp] inject_args {label}: {type(err).__name__}: {err}', file=sys.stderr)
        # Zalo tag markup must never be sent as text. A model may call a Zalo send tool directly
        # (owner chat, reminders, loops), outside the bot's own send path that already cleans it.
        if str(tool or '').startswith('zalo_send'):
            try:
                import zalo_markup

                args = zalo_markup.clean_send_args(tool, args)
            except Exception as err:
                print(f'[mcp] zalo markup: {type(err).__name__}: {err}', file=sys.stderr)
        return args

    def _recent_start_failure(self, spec, key, fingerprint):
        """The error to answer at once when this source failed to START moments ago, else ''.

        Every call into a dead source used to spawn it again: a stdio server can hang up to 90
        seconds in initialize, the model retried two or three times, and a loop round stalled for
        minutes burning tokens. Only start failures are remembered (nothing was sent); a failure
        halfway through may just be a slow server. The mark is tied to the spec fingerprint, so a
        new token or config is tried right away, and a successful tools/list clears it."""
        failure = self._failed_starts.get(key)
        if not failure:
            return ''
        when, failed_fingerprint, reason = failure
        if failed_fingerprint != fingerprint or time.time() - when >= _DOWN_TTL:
            return ''
        return (
            f"ERROR: nguồn {spec.get('label') or key} vừa không khởi động được "
            f'({reason}). Naota tạm ngừng gọi nguồn này {_DOWN_TTL} giây, đừng gọi lại '
            'liên tục: báo người dùng bấm Kiểm tra ở trang Kết nối.'
        )

    async def call_tool(self, spec, tool, arguments):
        args = self._prepare_args(spec, tool, arguments)
        key, fingerprint = _pool_key(spec), _spec_hash(spec)
        refusal = self._recent_start_failure(spec, key, fingerprint)
        if refusal:
            return refusal
        progress = {'started': False}

        async def run_call(session):
            progress['started'] = False
            handshake = getattr(session, 'ensure_init', None)
            if handshake:
                await handshake()  # a no-op once the session is up
            progress['started'] = True
            return await session.call_tool(tool, args)

        try:
            answer = await self._run_authorized(
                spec, lambda current: self._retry(current, run_call, idempotent=False, busy=True)
            )
        except Exception as err:
            if not progress['started']:
                detail = f'{type(err).__name__}: {str(err)[-300:]}'
                self._failed_starts[key] = (time.time(), fingerprint, detail)
            return f'ERROR: gọi tool lỗi: {type(err).__name__}: {err}'
        self._failed_starts.pop(key, None)
        return answer


pool = SessionPool()


def _legacy_server_spec(server):
    return {
        'key': f"legacy:{server.get('name')}:{server.get('url')}",
        'transport': server.get('transport') or 'http',
        'url': server.get('url'),
        'headers': server.get('headers') or {},
        'label': server.get('name', ''),
    }


def _conn_spec(conn):
    conn_id = conn['id']
    return {
        'key': conn_id,
        'transport': conn.get('transport') or 'http',
        'url': conn.get('url'),
        'headers': dict(conn.get('headers') or {}),
        'command': conn.get('command'),
        'args': conn.get('args') or [],
        'env': conn.get('env') or {},
        'internal': conn.get('internal') or '',
        'secrets': conn.get('secrets') or {},
        'config': conn.get('config') or {},
        'inject_args': conn.get('inject_args') or {},
        'oauth_conn_id': conn_id if conn.get('auth') == 'oauth' else '',
        'label': conn.get('label', ''),
    }


def co_server_de_dial(conn) -> bool:
    """Whether this connection has a server to open a session with. Accepts both a `resolved()`
    connection and a `_conn_spec()`.

    Yes for http (`url`), stdio (`command`) and **internal** (a Python module of this repo, see
    `_INTERNAL`). No for a connection that only holds an OAuth token for a plugin (Meta Ads Graph
    API, for one): the Connections page lists it, but there is no MCP server behind it.

    One shared function because three places ask the question: discovery in
    `discover_resolved`, the Test button in `mcp_hub.validate_connection` and the health round
    in `connect_health`. Each used to test url-or-command by hand, and an internal connection has
    neither, so **Substack and Botcake were treated as having no server**: discovery dropped
    them and no brain could call their tools, while the other two places reported "fine" without
    trying anything. Green on the Connections page, an empty tool box, and not one error line.
    """
    if any((conn.get(field) or '').strip() for field in ('url', 'command')):
        return True
    if (conn.get('transport') or '') != 'internal':
        return False
    # Only a known module name counts. An internal record with an empty name is broken, and
    # letting it through only swaps a silent failure for a KeyError every round.
    return (conn.get('internal') or '').strip() in _INTERNAL


async def _oauth_headers(conn):
    """Headers carrying the token oauth_mcp holds for an auth=oauth connection (imported late to
    avoid an import cycle)."""
    if conn.get('auth') == 'oauth':
        try:
            import oauth_mcp

            return await oauth_mcp.auth_headers(conn['id'])
        except ImportError:
            pass
        except Exception as err:
            print(f'[mcp oauth] {err}', file=sys.stderr)
    return {}


def _usable_tools(tools, blocked):
    for tool in tools:
        name = tool.get('name')
        if name and name not in blocked:
            yield name, tool


class _ToolCatalog:
    """The (tools_spec, route) pair handed to the engines, filled one tool at a time."""

    def __init__(self):
        self.listing = []
        self.routes = {}

    def add(self, server, name, tool, route_entry, extra=None):
        fn = _mk_fn(server, name, self.routes)
        self.routes[fn] = route_entry
        self.listing.append(
            {
                'fn': fn,
                'server': server,
                'name': name,
                'description': tool.get('description') or name,
                'schema': tool.get('inputSchema') or {'type': 'object', 'properties': {}},
                **(extra or {}),
            }
        )

    def result(self):
        return self.listing, self.routes


async def discover(servers):
    """Older entry point: servers [{name, url, headers, transport, deny_tools}] ->
    (tools_spec, route), in the same shape as before, now served by the pool."""
    catalog = _ToolCatalog()
    for server in servers:
        blocked = set(server.get('deny_tools') or [])
        legacy = _legacy_server_spec(server)
        try:
            offered = await pool.list_tools(legacy)
        except Exception:
            continue
        for name, tool in _usable_tools(offered, blocked):
            catalog.add(server['name'], name, tool, {'server': server, 'tool': name})
    return catalog.result()


def tran_dial():
    """Cap in seconds for discovering ONE connection during a chat turn; None means no cap.

    The hub's tool list sits on the critical path of every Claude Code turn: `claude` connects
    its MCP servers before it takes the task, and the SDK waits only 60 seconds for
    `initialize`. One dead connection left to run its transport's own timeout (60 s for http,
    90 s for a stdio handshake) used up the whole turn; users saw a long wait ending in "Control
    request timeout: initialize".
    Skipping a slow source for one round loses nothing lasting: the hub cache expires after a
    minute and asks again, and healthy sources still bring all their tools in this round.
    """
    return _optional_cap('NAOTA_MCP_DISCOVER_TIMEOUT', _DISCOVER_CAP_DEFAULT)


def tran_warm():
    """Cap in seconds for ONE connection in the start-up warm pass; None means no cap.

    Much wider than `tran_dial()` on purpose. A chat turn has someone waiting, so 20 seconds is
    right there: better one source short than a hung turn. Nobody waits for the warm pass, which
    runs a few seconds after the server comes up only to have sessions ready. Cutting it at 20
    seconds would cut exactly the work it exists for: `npx -y` / `uvx` downloading a package for
    the first time (the Docker image loses its npm and uv caches on every new image) and HTTP
    services building a session from scratch.
    """
    return _optional_cap('NAOTA_MCP_WARM_TIMEOUT', _WARM_CAP_DEFAULT)


def warm_parallel() -> int:
    """How many connections the start-up warm pass opens at the same time (see `_WARM_DEFAULT`)."""
    wanted = _env_number('NAOTA_MCP_WARM_PARALLEL', _WARM_DEFAULT, int)
    if wanted is None:
        wanted = int(_WARM_DEFAULT)
    return min(max(wanted, 1), _DIAL_SONG_SONG)


async def _fetch_tools(conn, conn_spec, cap):
    """Tool list of one connection with its OAuth header filled in, within `cap` seconds
    (None = no limit)."""

    async def ask():
        conn_spec['headers'].update(await _oauth_headers(conn))
        return await pool.list_tools(conn_spec)

    if cap is None:
        return await ask()
    return await asyncio.wait_for(ask(), timeout=cap)


def _after_timeout(conn_spec):
    """Decide what a timed-out listing means and act on it: 'busy', 'starting' or 'stuck'.

    The same timeout means very different things:
    - 'busy': a real tool call (a POS order, a message) holds the session's lock, so tools/list
      was only queued and sent nothing; the pipe is in step. Killing the session would SIGKILL
      the process tree and the order half placed with it, which is how "the second order drops
      the connection" happened. The session is kept.
    - 'starting': still in its handshake, usually `npx -y` / `uvx` downloading the package on a
      first start, which often takes longer than the cap. The handshake runs in a task of its own
      (McpStdioSession.ensure_init), so nothing is half read, and killing it here is what left
      half-installed npx folders behind. The process is kept installing.
    - 'stuck': the server hung inside a request. Cancelling from outside leaves half an answer in
      the pipe and every later read would be out of step, so the session is thrown away.
    """
    if pool.dang_goi_tool(conn_spec):
        return 'busy'
    if pool.is_starting(conn_spec):
        return 'starting'
    pool.invalidate(_pool_key(conn_spec))
    return 'stuck'


_WARM_TIMEOUT_NOTES = {
    'busy': '[mcp warm] {label}: đang chạy tool - để nguyên phiên',
    'starting': '[mcp warm] {label}: still starting - keep the process',
    'stuck': '[mcp warm] {label}: quá hạn làm nóng',
}

_DISCOVER_TIMEOUT_NOTES = {
    'starting': '[mcp discover] {label}: still starting - keep the process, skip this round',
    'stuck': '[mcp discover] {label}: quá hạn dò tool - bỏ qua vòng này',
}


async def _warm_one(conn, conn_spec, cap) -> bool:
    label = conn.get('label')
    try:
        await _fetch_tools(conn, conn_spec, cap)
        return True
    except _TIMEOUT_ERRORS:
        print(_WARM_TIMEOUT_NOTES[_after_timeout(conn_spec)].format(label=label), file=sys.stderr)
    except Exception as err:
        print(f'[mcp warm] {label}: {type(err).__name__}: {err}', file=sys.stderr)
    return False


async def warm_pool(conns):
    """Open a session for each connection ahead of time. Returns (warm ids, still cold ids) and
    never raises.

    This runs in the background at start-up, off the critical path of any chat turn, so it
    differs from `discover_resolved` in two ways: it waits up to `tran_warm()` (many times
    longer), and it does not care which tools come back, only that a session sits in the pool so
    the next discovery answers at once.
    Why it exists: after every update the pool is empty and the Docker image has lost its npm
    and uv caches. A source that needed more than 20 seconds fell out of the first discovery, and
    CLI engines read that cached tool list once when their session opens, so the source was
    missing from the tool box for the whole chat even though the connection was fine.
    """
    cap = tran_warm()
    gate = asyncio.Semaphore(warm_parallel())
    warmed, cold = [], []

    async def open_one(conn):
        target = _conn_spec(conn)
        if not co_server_de_dial(target):
            return  # nothing to open for a token-only connector
        async with gate:
            ready = await _warm_one(conn, target, cap)
        (warmed if ready else cold).append(conn['id'])

    if conns:
        await asyncio.gather(*(open_one(conn) for conn in conns))
    return warmed, cold


async def _discover_one(conn, conn_spec, cap):
    """Tools of one connection for this round, or `_MISSED`. Never raises."""
    label = conn.get('label')
    try:
        return await _fetch_tools(conn, conn_spec, cap)
    except _TIMEOUT_ERRORS:
        state = _after_timeout(conn_spec)
        if state != 'busy':
            print(_DISCOVER_TIMEOUT_NOTES[state].format(label=label), file=sys.stderr)
            return _MISSED
        # Hand back the previous list so a busy source does not vanish from the tool box (Naota
        # would then say "no POS connected", which is just as wrong).
        known = pool.tool_da_biet(conn_spec)
        print(
            f'[mcp discover] {label}: đang chạy tool - giữ phiên, '
            f'dùng lại danh sách tool lần trước ({len(known or [])} tool)',
            file=sys.stderr,
        )
        if known:
            return known
    except Exception as err:
        print(f'[mcp discover] {label}: {type(err).__name__}: {err}', file=sys.stderr)
    return _MISSED


def _route_conn(conn, namespace):
    return {
        'id': conn['id'],
        'namespace': namespace,
        'perm': conn.get('perm') or 'full',
        'deny_tools': conn.get('deny_tools') or [],
        'label': conn.get('label', ''),
        'connector_id': conn.get('connector_id', 'custom'),
    }


def _add_connection_tools(catalog, conn, conn_spec, tools):
    blocked = set(conn.get('deny_tools') or [])
    namespace = conn.get('namespace') or conn.get('slug') or conn['id']
    for name, tool in _usable_tools(tools, blocked):
        catalog.add(
            namespace,
            name,
            tool,
            {'spec': conn_spec, 'tool': name, 'conn': _route_conn(conn, namespace)},
            {
                'conn_id': conn['id'],
                'connector_id': conn.get('connector_id', 'custom'),
                'namespace': namespace,
                'label': conn.get('label', ''),
            },
        )


async def discover_resolved(conns, bo_qua=None):
    """conns = mcp_store.resolved() -> (tools_spec, route), names spaced by connection. A
    connection that cannot be reached is skipped, never raised, so the others still work.

    `bo_qua`: pass a set to get back the ids skipped in this round. The caller needs it to know
    the list it just built is incomplete; `mcp_hub` then caches it briefly instead of freezing a
    list with sources missing for a full minute.

    Connections are listed in parallel, so a round takes about as long as its SLOWEST source
    rather than the sum of all of them: seconds instead of minutes on a machine with a dozen
    connectors. Results keep the order of `conns`, so the names `_mk_fn` hands out (with
    suffixes on clashes) stay the same from one round to the next.
    """
    cap = tran_dial()
    gate = asyncio.Semaphore(_DIAL_SONG_SONG)
    skipped = bo_qua if bo_qua is not None else set()

    async def dial(conn):
        spec = _conn_spec(conn)
        # A token-only connection (tools come from a plugin, Meta Ads Graph API for one) has no
        # server to list: skip it quietly instead of logging an error every round. Internal
        # transport is NOT one of these even without url or command; see `co_server_de_dial`.
        if not co_server_de_dial(spec):
            return spec, None
        async with gate:
            found = await _discover_one(conn, spec, cap)
        if found is _MISSED:
            skipped.add(conn['id'])
            found = None
        return spec, found

    answers = await asyncio.gather(*(dial(conn) for conn in conns)) if conns else []

    catalog = _ToolCatalog()
    for conn, (conn_spec, tools) in zip(conns, answers):
        if tools:
            _add_connection_tools(catalog, conn, conn_spec, tools)
        elif co_server_de_dial(conn_spec):
            # A real server that answers with no tools is broken too: a source with a server must
            # have tools or it is useless. Reporting it as skipped makes the hub treat the round as
            # incomplete (cached 10 seconds, not frozen for 60) and lets `naota_connections` tell
            # the model the truth. A token-only connector does not count; it never has tools.
            skipped.add(conn['id'])
    return catalog.result()


async def call_route(route, fn, arguments):
    """Call one tool by its function name. Entry kinds: {"call"} (wrapped by the hub),
    {"spec", "tool"} (pool) or {"server", "tool"} (legacy)."""
    payload = arguments or {}
    entry = route.get(fn)
    if not entry:
        lazy = route.get('naota_run_tool')
        if lazy and lazy.get('call') and fn not in ('naota_run_tool', 'naota_search_tools'):
            # With the hub's lazy tier on, most tools (naota_team, naota_task...) hide behind
            # naota_search_tools, yet the prompt names them, so models call them directly and got
            # "tool không tồn tại" for a tool that exists. naota_run_tool dispatches through the
            # fully guarded route (same permission, audit and owner-only filter), and a name that
            # really is missing still gets its hint to search first.
            return await lazy['call']({'name': fn, 'args': payload})
        return f"ERROR: tool '{fn}' không tồn tại"
    try:
        if entry.get('call'):
            return await entry['call'](payload)
        if entry.get('spec') is not None:
            return await pool.call_tool(entry['spec'], entry['tool'], payload)
        if entry.get('server') is not None:
            legacy = _legacy_server_spec(entry['server'])
            return await pool.call_tool(legacy, entry['tool'], payload)
    except Exception as err:
        return f'ERROR: gọi tool lỗi: {type(err).__name__}: {err}'
    return f"ERROR: route entry hỏng cho '{fn}'"
