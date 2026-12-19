"""Antigravity chat turns through `agy acp` (the Agent Client Protocol), with the process kept warm.

Why this path exists next to the stream-json one (agy_warm.py): measured on agy 1.5.15 (Windows,
gemini-3.8-flash-high), stream-json prints nothing while the model thinks. Its output has no
thinking field, and the `showThinking` setting only affects the terminal UI, so a 250-word answer
showed an empty chat for 12 to 18 seconds and then appeared within 3.5 seconds, as if Antigravity
waited for the whole answer. Over ACP agy streams as it goes:

    agent_thought_chunk            a summary of the thinking, first after about 5 s, then every ~3 s
    agent_message_chunk            the answer, token by token
    tool_call / tool_call_update   every tool step with its arguments and its output

A session is also ready sooner: 1.2 to 1.7 s, against 2.2 to 2.5 s for stream-json's `init`.

What agy 1.5.15 speaks (JSON-RPC 2.0, one JSON object per line on stdin and stdout):
- initialize {protocolVersion: 1} answers with agentCapabilities (sessionCapabilities.resume, load).
- session/new {cwd, mcpServers} answers {sessionId, models, configOptions}. agy reads the HOME
  mcp_config files by itself but NOT the workspace one (<cwd>/.agents/mcp_config.json) that
  stream-json reads (a probe server named only in that file was called by stream-json and never
  seen over ACP). So the workspace entries are passed in `mcpServers`, together with the hub entry
  Naota wrote for THIS turn (cli.hub_entry): the HOME file is shared by every brain, and two brains
  starting together could read each other's X-Naota-Vault. http and stdio entries both work, and a
  passed "naota" wins over one in HOME. An MCP tool then runs as `mcp_<server>_<tool>` (instead of
  stream-json's `call_mcp_tool`) and its step carries no output. The hub entry also carries the
  process's lane key as `X-Naota-Turn` (turn_lane.py), pointed at the running turn, so hub tools
  know who is speaking (without it every owner turn looked anonymous and naota_improve refused to
  save).
- session/resume {sessionId, cwd, mcpServers: []} answers {} and continues a stored conversation
  without replaying it. The store is shared with stream-json in both directions, so the ids in
  sessions.AGY_THREAD_COLUMN stay valid and the stream fallback can resume a thread opened here. An
  unknown id is an ERROR (-32603 "Failed to read session"), unlike `--conversation`, which quietly
  starts a new one.
- session/set_model {sessionId, modelId} answers {}; an unknown id is -32602. There is no --model or
  --effort flag: session/set_config_option {configId: "thought_level"} sets the effort of a model
  whose name does not already carry one.
- session/prompt {sessionId, prompt: [{type: "text", text}]} produces session/update notifications,
  then the reply {stopReason, usage: {inputTokens, outputTokens, cachedReadTokens, thoughtTokens,
  totalTokens}} for THIS turn (inputTokens excludes the cached part). The usage_update
  notification's `used` is the size of the whole thread.
- `--dangerously-skip-permissions` approves every tool. Without it (`--sandbox`, for suggest) agy
  1.5.15 still wrote a file without asking; a session/request_permission that does arrive is
  answered here: allowed on full and auto, rejected otherwise.
- Closing stdin ends the process.

`run` keeps agy_warm.run's contract, so main.py cannot tell which path served the turn, and adds
one event, `thinking`. The owner's dashboard chat uses it (main sets `cli.stream_turns`), and every
customer bot turn (`cli.bot_turn`) uses this path only. A bot turn keeps the bot's own access on the
same model and is never moved elsewhere:
- its MCP servers are the bot's hub entry under "naota" (the bot's brain and level, X-Naota-Bot), or
  an empty server when it has no tools (mcp_null_server.py), plus that empty server under the name
  of every server in the HOME config, which agy would otherwise load with the owner's hub and the
  owner's own servers (bot_servers);
- every permission request is rejected unless it is a call to that "naota" (BOT_POLICY), and the
  process runs with `--sandbox`, never `--dangerously-skip-permissions`, in an empty folder;
- agy 1.5.15 runs some tools without asking, so the first step that is not a "naota" call ends the
  turn (the tripwire): the turn is cancelled, the process stopped, its text dropped, and
  `cli.bot_tripped` names the step;
- no warm process, no resumed thread, and no stream-json or one-shot fallback, since those would
  load HOME's servers as they are.
Anything that fails before the message is sent raises agy_warm.Fallback, and
AntigravityCLI.query tries the stream-json path, then one-shot (a bot turn reports the error).
NAOTA_AGY_ACP=0 turns this path off for the owner's chat only.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import AsyncIterator, Optional

import agy_warm
import turn_lane
import warm_pool
from agy_warm import Fallback

_SWITCH_VAR = 'NAOTA_AGY_ACP'
# Both transports share one pool kind: a sign-in change drops either one (main's drop_kind), and a
# slot left by the other transport is closed through its fingerprint ("config_changed").
KIND = agy_warm.KIND
# The line `agy --help` prints for the command ("acp  Start the Agent Client Protocol (ACP) ...").
HELP_MARK = 'Agent Client Protocol'
PROTOCOL_VERSION = 1
_SETUP_TIMEOUT_S = agy_warm.START_TIMEOUT_S
_EFFORT_CONFIG_ID = 'thought_level'
# Stop reasons that still mean an answer (max_tokens keeps what was written). 'refusal' and
# 'cancelled' are errors.
_ANSWERED = ('end_turn', 'max_tokens', 'max_turn_requests')
_TOOL_OUTPUT_LIMIT = 2000
_THOUGHT_LIMIT = 4000
_ERROR_TEXT_LIMIT = 1500
# Customer bot turns (see the module docstring).
BOT_POLICY = 'bot'
HUB_NAME = 'naota'
NULL_SERVER = Path(__file__).resolve().with_name('mcp_null_server.py')

_TOOL_UPDATES = ('tool_call', 'tool_call_update')
_LOG = '[antigravity acp]'


def enabled() -> bool:
    switch = str(os.getenv(_SWITCH_VAR, '1')).strip().lower()
    return switch not in ('0', 'false', 'no', 'off')


def available() -> bool:
    """Whether this agy offers `acp` (1.5.x does; older builds only speak stream-json)."""
    import antigravity_cli

    return antigravity_cli.co_co(HELP_MARK)


class AcpError(Exception):
    """agy answered one of our requests with a JSON-RPC error."""

    def __init__(self, code, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AcpHandle(warm_pool.Handle):
    """A running `agy acp` whose session is open, kept between the turns of one chat."""

    kind = KIND

    def __init__(
        self, proc, lines, session_id: str, last_id: int, lane: Optional[turn_lane.Lane] = None
    ):
        self.proc = proc
        self.lines = lines
        self.session_id = session_id
        # Request ids must be unique for the whole connection, so the counter travels with it.
        self._last_id = last_id
        # This process's X-Naota-Turn key (with_turn_key), fixed when the session opened; None
        # when the session has no hub entry.
        self.lane = lane

    def new_id(self) -> int:
        self._last_id += 1
        return self._last_id

    def alive(self) -> bool:
        return self.proc.poll() is None

    async def close(self) -> None:
        if self.lane is not None:
            self.lane.close()
        agy_warm.hand_back(self.proc)


def _encode(message: dict) -> str:
    """One protocol line. ASCII only, as on the stream path, so a read can never split a character."""
    return json.dumps(message, ensure_ascii=True) + '\n'


def request_line(rid: int, method: str, params: dict) -> str:
    return _encode({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _matching_server(name: str, servers) -> tuple:
    """(server, its lowercased `mcp_<server>_` prefix) for the first of `servers` whose prefix
    starts `name` with a tool name after it; (None, '') when none does."""
    lowered = name.lower()
    for server in servers:
        prefix = f'mcp_{server}_'.lower()
        if len(name) > len(prefix) and lowered.startswith(prefix):
            return server, prefix
    return None, ''


def hub_call(name: str, args, servers=()) -> bool:
    """Whether a tool step calls the "naota" MCP server and nothing else: `mcp_naota_<tool>`, or
    `call_mcp_tool` with ServerName "naota". `servers` (longest first, as server_names returns them)
    decides a name that another server's prefix also fits, such as a HOME server "naota_x".
    Native tools and everything else are not hub calls."""
    import antigravity_cli

    lowered = str(name or '').strip().lower()
    if not lowered:
        return False
    if lowered == antigravity_cli._MCP_CALL.lower():
        fields = (
            {str(key).lower(): value for key, value in args.items()}
            if isinstance(args, dict)
            else {}
        )
        return str(fields.get('servername') or '').strip().lower() == HUB_NAME
    known = {str(server) for server in servers or () if server} | {HUB_NAME}
    server, _prefix = _matching_server(lowered, sorted(known, key=len, reverse=True))
    return server is not None and server.lower() == HUB_NAME


def _is_tool_step(update) -> bool:
    return isinstance(update, dict) and str(update.get('sessionUpdate') or '') in _TOOL_UPDATES


def _step_arguments(update: dict):
    raw = update.get('rawInput')
    return raw if isinstance(raw, dict) else update.get('args')


def step_name(update) -> tuple:
    """(toolCallId, the step's own name, its arguments) of a tool_call or tool_call_update, read
    the way `translate` reads them before unwrapping; ('', '', {}) for any other update."""
    if not _is_tool_step(update):
        return '', '', {}
    step_id = str(update.get('toolCallId') or '')
    label = str(update.get('name') or update.get('title') or '')
    return step_id, label, _as_dict(_step_arguments(update))


def native_step(update, st: dict) -> str:
    """Bot turns: the name of a tool step that is NOT a "naota" call, '' otherwise. A step already
    seen is not checked twice; a "naota" step is noted in st['hub_ids'] so its permission request
    can be allowed."""
    if not _is_tool_step(update):
        return ''
    step_id, label, args = step_name(update)
    if step_id and (step_id in st['tools'] or step_id in st['hub_ids']):
        return ''
    if not hub_call(label, args, st.get('servers') or ()):
        return label or 'tool'
    if step_id:
        st['hub_ids'].add(step_id)
    return ''


def _first_option(options: list, kinds: tuple):
    for kind in kinds:
        for option in options:
            if option.get('kind') == kind and option.get('optionId'):
                return option.get('optionId')
    return None


def answer_request(msg: dict, mode: Optional[str], hub_ids=(), servers=()) -> str:
    """Our reply to a request agy sends us. A permission request is allowed on full and auto and
    rejected on anything else; under BOT_POLICY only a "naota" call (`hub_call`, or a step that
    `native_step` let through, listed in `hub_ids`) is allowed. Every other method gets "method not
    found", so agy never waits for us."""
    if msg.get('method') != 'session/request_permission':
        failure = {'code': -32601, 'message': 'Method not found'}
        return _encode({'jsonrpc': '2.0', 'id': msg.get('id'), 'error': failure})
    params = _as_dict(msg.get('params'))
    options = [option for option in params.get('options') or [] if isinstance(option, dict)]
    if str(mode or '') == BOT_POLICY:
        call = _as_dict(params.get('toolCall'))
        step_id, label, args = step_name({**call, 'sessionUpdate': 'tool_call'})
        allowed = bool(step_id and step_id in (hub_ids or ())) or hub_call(label, args, servers)
    else:
        allowed = str(mode or '').strip().lower() in ('full', 'auto')
    wanted = ('allow_once', 'allow_always') if allowed else ('reject_once', 'reject_always')
    chosen = _first_option(options, wanted)
    if chosen:
        outcome = {'outcome': 'selected', 'optionId': chosen}
    else:
        outcome = {'outcome': 'cancelled'}
    return _encode({'jsonrpc': '2.0', 'id': msg.get('id'), 'result': {'outcome': outcome}})


def effort_for(model, effort, config=None) -> str:
    """The thought_level to request, '' for none. As with the CLI flags, a model whose name already
    carries its effort (gemini-3.8-flash-high) gets none, and a value the session does not offer is
    not sent."""
    import antigravity_cli

    level = str(effort or '').strip().lower()
    if not level or antigravity_cli.model_khoa_effort(model):
        return ''
    setting = next(
        (
            option
            for option in config or []
            if isinstance(option, dict) and option.get('id') == _EFFORT_CONFIG_ID
        ),
        None,
    )
    if setting is None:
        return level
    offered = {
        str(choice.get('value'))
        for choice in setting.get('options') or []
        if isinstance(choice, dict)
    }
    return level if level in offered else ''


def _name_value_list(mapping) -> list:
    if not isinstance(mapping, dict):
        return []
    return [{'name': str(key), 'value': str(value)} for key, value in mapping.items()]


def acp_server(name: str, entry) -> Optional[dict]:
    """One mcp_config entry in agy's schema (serverUrl/url plus headers, or command, args and env)
    as an ACP McpServer. None for a disabled or unusable entry."""
    if not isinstance(entry, dict) or entry.get('disabled') is True:
        return None
    url = entry.get('serverUrl') or entry.get('url') or entry.get('httpUrl')
    if isinstance(url, str) and url.strip():
        headers = _name_value_list(entry.get('headers'))
        return {'type': 'http', 'name': name, 'url': url.strip(), 'headers': headers}
    command = entry.get('command')
    if not (isinstance(command, str) and command.strip()):
        return None
    raw_args = entry.get('args')
    arguments = [str(arg) for arg in raw_args] if isinstance(raw_args, list) else []
    env = _name_value_list(entry.get('env'))
    return {'name': name, 'command': command.strip(), 'args': arguments, 'env': env}


def null_server(name: str) -> dict:
    """A tool-less MCP server named `name` (mcp_null_server.py)."""
    return {
        'name': str(name),
        'command': sys.executable,
        'args': ['-I', str(NULL_SERVER)],
        'env': [],
    }


def home_config_paths(cli=None) -> list:
    """Every HOME mcp_config agy may load by itself: two files under each HOME it may run with (an
    extra account's first, then the machine's), whatever NAOTA_AGY_MCP_HOME says (that switch only
    stops Naota writing them), plus the file NAOTA_AGY_MCP_CONFIG names."""
    import antigravity_cli

    homes = []
    if cli is not None and getattr(cli, 'agy_home', None):
        homes.append(Path(cli.agy_home))
    homes.append(antigravity_cli._home_dir())
    candidates = [
        home / '.gemini' / folder / 'mcp_config.json'
        for home in homes
        for folder in ('config', 'antigravity-cli')
    ]
    named = (os.environ.get('NAOTA_AGY_MCP_CONFIG') or '').strip()
    if named:
        candidates.append(Path(named).expanduser())
    return list(dict.fromkeys(candidates))


def home_server_names(cli=None) -> list:
    """Names of the MCP servers listed in agy's HOME config files (home_config_paths)."""
    names: list = []
    for path in home_config_paths(cli):
        try:
            document = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        except Exception as exc:  # noqa: BLE001 - an unreadable file names nothing; the tripwire still holds
            print(f'{_LOG} {path}: {type(exc).__name__}: {exc}', file=sys.stderr)
            continue
        listed = (document or {}).get('mcpServers') if isinstance(document, dict) else None
        if not isinstance(listed, dict):
            continue
        for server in listed:
            if str(server) and str(server) not in names:
                names.append(str(server))
    return names


def _hub_server(cli) -> Optional[dict]:
    entry = getattr(cli, 'hub_entry', None)
    return acp_server(HUB_NAME, entry) if isinstance(entry, dict) else None


def bot_servers(cli) -> list:
    """MCP servers of a customer bot turn: an empty server for every HOME name, then "naota" as the
    bot's own hub entry, or an empty one when the bot has no tools. The workspace config is never
    used."""
    by_name = {server: null_server(server) for server in home_server_names(cli)}
    by_name[HUB_NAME] = _hub_server(cli) or null_server(HUB_NAME)
    return list(by_name.values())


def mcp_servers(cli) -> list:
    """MCP servers handed to the session (see the module docstring): the workspace mcp_config
    entries of the turn's folder, then this turn's hub entry, which replaces a workspace "naota".
    Bot turns get bot_servers."""
    if getattr(cli, 'bot_turn', False):
        return bot_servers(cli)
    by_name: dict = {}
    try:
        workspace_file = Path(str(cli.cwd)).expanduser() / '.agents' / 'mcp_config.json'
        document = (
            json.loads(workspace_file.read_text(encoding='utf-8'))
            if workspace_file.exists()
            else {}
        )
        for server, entry in ((document or {}).get('mcpServers') or {}).items():
            converted = acp_server(str(server), entry)
            if converted:
                by_name[str(server)] = converted
    except Exception as exc:  # noqa: BLE001 - stream-json would skip a broken file too
        print(f'{_LOG} workspace mcp_config: {type(exc).__name__}: {exc}', file=sys.stderr)
    hub = _hub_server(cli)
    if hub:
        by_name[HUB_NAME] = hub
    return list(by_name.values())


def with_turn_key(servers: list, key: str) -> list:
    """`servers` with `key` as the X-Naota-Turn header of the http hub entry ("naota"), the way the
    Claude and Codex engines send it. agy receives MCP servers once per session, so the key is a
    lane key (turn_lane.Lane): fixed for the process, pointed at each turn while it runs and at
    nobody in between. The fingerprint is computed on `servers` without it."""
    import turn_context

    header = turn_context.HEADER
    keyed = []
    for server in servers:
        if (
            isinstance(server, dict)
            and server.get('name') == HUB_NAME
            and server.get('type') == 'http'
        ):
            others = [
                item
                for item in server.get('headers') or []
                if not (isinstance(item, dict) and item.get('name') == header)
            ]
            server = {**server, 'headers': [*others, {'name': header, 'value': key}]}
        keyed.append(server)
    return keyed


def server_names(cli, servers: list) -> list:
    """Every server name a tool name may start with: the ones passed plus the HOME config's own,
    longest first. A bot turn's `hub_call` uses it too, so a HOME server "naota_x" is never taken
    for the hub."""
    names = {
        str(server.get('name'))
        for server in servers
        if isinstance(server, dict) and server.get('name')
    }
    names.update(home_server_names(cli))
    return sorted(names, key=len, reverse=True)


def unwrap_mcp_name(name: str, args: dict, servers: list) -> tuple:
    """`mcp_naota_naota_run_tool` {name: "naota_connections", args: {...}} becomes
    ("naota_connections", {...}): the tool really called, as antigravity_cli.unwrap_mcp_call does
    for stream-json's call_mcp_tool. A name that starts with no known server is returned as is."""
    import antigravity_cli

    server, prefix = _matching_server(name, servers)
    if server is None:
        return name, args
    tool = name[len(prefix) :]
    wrapped = {
        'ServerName': server,
        'ToolName': tool,
        'Arguments': {key: value for key, value in args.items() if key != 'toolSummary'},
    }
    if isinstance(args.get('toolSummary'), str):
        wrapped['toolSummary'] = args['toolSummary']
    return antigravity_cli.unwrap_mcp_call('call_mcp_tool', wrapped)


def fingerprint(cli, argv: list, session_id: str, servers: Optional[list] = None) -> str:
    """What a warm process was opened with: argv, the model, effort and MCP servers set on its
    session, and the transport, so a stream-json slot of the same chat never passes for this one."""
    effort = effort_for(cli.model, getattr(cli, 'effort', None))
    chosen = servers if servers is not None else mcp_servers(cli)
    spec = [
        *argv,
        'transport=acp',
        f'model={cli.model or ""}',
        f'effort={effort}',
        'mcp=' + json.dumps(chosen, sort_keys=True),
    ]
    return agy_warm.fingerprint(cli, spec, session_id)


async def _send(process, line: str) -> None:
    try:
        await asyncio.to_thread(agy_warm._write, process, line)
    except (OSError, ValueError) as exc:
        raise Fallback(f'stdin: {type(exc).__name__}: {exc}')


async def _send_quietly(process, line: str) -> None:
    try:
        await asyncio.to_thread(agy_warm._write, process, line)
    except (OSError, ValueError):
        pass


def _decode(line):
    """A protocol line as a dict, or None for anything that is not a JSON object."""
    try:
        message = json.loads(line)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def _error_body(msg: dict) -> dict:
    body = msg.get('error')
    return body if isinstance(body, dict) else {'message': str(body)}


async def _call(
    process, reader, request_id: int, method: str, params: dict, mode, timeout: float
) -> dict:
    """Send one request while no turn is running and wait for its answer. Notifications are
    skipped and agy's own requests answered on the way. Returns the result; raises AcpError for a
    JSON-RPC error and Fallback when agy stays silent or exits."""
    await _send(process, request_line(request_id, method, params))
    give_up_at = time.monotonic() + timeout
    while True:
        remaining = give_up_at - time.monotonic()
        if remaining <= 0:
            raise Fallback(f'{method}: no answer')
        try:
            line = await reader.get(remaining)
        except asyncio.TimeoutError:
            raise Fallback(f'{method}: no answer')
        if line is None:
            raise Fallback(f'{method}: agy exited ({reader.stderr_tail(2)[:200]})')
        message = _decode(line)
        if message is None:
            continue
        if message.get('method'):
            if 'id' in message:
                await _send(process, answer_request(message, mode))
            continue
        if message.get('id') != request_id:
            continue
        if 'error' in message:
            body = _error_body(message)
            raise AcpError(body.get('code'), str(body.get('message') or body))
        result = message.get('result')
        return result if isinstance(result, dict) else {}


async def open_session(
    argv: list,
    env,
    cwd: str,
    want: str,
    model,
    effort,
    mode,
    servers: Optional[list] = None,
    timeout: float = _SETUP_TIMEOUT_S,
    lane: Optional[turn_lane.Lane] = None,
):
    """Start `agy acp` and get a session ready: resume `want` (or open a new session when it cannot
    be resumed) with `servers` as its MCP servers, then set the model and the effort. Returns
    (proc, lines, session_id, lost, last_id). With `lane`, its key rides on the hub entry as
    X-Naota-Turn (with_turn_key). Raises Fallback."""
    servers = list(servers or [])
    if lane is not None:
        servers = with_turn_key(servers, lane.key)
    try:
        process = await asyncio.to_thread(agy_warm._spawn, argv, cwd, env)
    except Exception as exc:  # noqa: BLE001
        raise Fallback(f'spawn: {type(exc).__name__}: {exc}')
    reader = agy_warm.Lines(process)
    reader.attach(asyncio.get_running_loop())
    sent = 0

    async def ask(method: str, params: dict) -> dict:
        nonlocal sent
        sent += 1
        return await _call(process, reader, sent, method, params, mode, timeout)

    try:
        # agy keeps its own file and terminal tools; the client offers none.
        no_client_tools = {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False}
        await ask(
            'initialize',
            {'protocolVersion': PROTOCOL_VERSION, 'clientCapabilities': no_client_tools},
        )
        session_id, lost, options = '', False, None
        if want:
            resume = {'sessionId': want, 'cwd': str(cwd), 'mcpServers': servers}
            try:
                reply = await ask('session/resume', resume)
            except AcpError as exc:
                lost = True
                print(
                    f'{_LOG} conversation {want[:8]} did not come back ({exc.message[:120]}),'
                    f' opening a new one',
                    file=sys.stderr,
                )
            else:
                session_id, options = want, reply.get('configOptions')
        if not session_id:
            reply = await ask('session/new', {'cwd': str(cwd), 'mcpServers': servers})
            session_id = str(reply.get('sessionId') or '').strip()
            if not session_id:
                raise Fallback('session/new: no session id')
            options = reply.get('configOptions')
        if model:
            # An unknown model id raises AcpError; the stream path would pass it as --model.
            await ask('session/set_model', {'sessionId': session_id, 'modelId': str(model)})
        level = effort_for(model, effort, options)
        if level:
            change = {'sessionId': session_id, 'configId': _EFFORT_CONFIG_ID, 'value': level}
            try:
                await ask('session/set_config_option', change)
            except AcpError as exc:  # the turn still runs, at the model's default level
                print(f'{_LOG} effort {level} not taken ({exc.message[:120]})', file=sys.stderr)
        return process, reader, session_id, lost, sent
    except AcpError as exc:
        reader.detach()
        agy_warm._stop(process)
        raise Fallback(f'acp: {exc.message[:200]}')
    except BaseException:
        reader.detach()
        agy_warm._stop(process)
        raise


def _reopener(
    argv: list,
    env,
    cwd: str,
    session_id: str,
    model,
    effort,
    mode,
    servers: list,
    keyed: bool = False,
):
    """A coroutine factory that reopens this conversation's process before its next turn
    (warm_pool.prewarm). `keyed`: the hub entry carries a lane key (with_turn_key), a fresh one for
    the new process."""

    async def reopen() -> AcpHandle:
        lane = turn_lane.Lane() if keyed else None
        process, reader, resumed, lost, last_id = await open_session(
            argv, env, cwd, session_id, model, effort, mode, servers, lane=lane
        )
        reader.detach()
        if lost or resumed != session_id:
            agy_warm.hand_back(process)
            raise RuntimeError('the conversation did not come back')
        return AcpHandle(process, reader, resumed, last_id, lane)

    return reopen


def _text_part(content) -> str:
    if not isinstance(content, dict) or str(content.get('type') or 'text') != 'text':
        return ''
    text = content.get('text')
    return text if isinstance(text, str) else ''


def tool_output(update: dict) -> str:
    """What a finished tool step printed: rawOutput's output for a command, otherwise the text items
    of `content`."""
    raw = update.get('rawOutput')
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for field in ('output', 'content', 'result', 'text'):
            value = raw.get(field)
            if isinstance(value, str) and value:
                return value
    texts = [
        _text_part(item.get('content'))
        for item in update.get('content') or []
        if isinstance(item, dict) and item.get('type') == 'content'
    ]
    return '\n'.join(text for text in texts if text)


def new_state(servers: Optional[list] = None) -> dict:
    """Per-turn state for `translate`. `servers`: MCP server names, longest first (server_names).
    `hub_ids`: a bot turn's "naota" steps (native_step)."""
    return {
        'tools': {},
        'done': set(),
        'context': 0,
        'servers': list(servers or []),
        'hub_ids': set(),
    }


def _tool_events(update: dict, st: dict) -> list:
    import antigravity_cli

    step_id = str(update.get('toolCallId') or '')
    events = []
    if step_id not in st['tools']:
        label = str(update.get('name') or update.get('title') or '')
        # call_mcp_tool or mcp_<server>_<tool>: report the tool really called, with the model's
        # toolSummary.
        label, params = antigravity_cli.unwrap_mcp_call(label, _as_dict(_step_arguments(update)))
        label, params = unwrap_mcp_name(label, params, st.get('servers') or [])
        st['tools'][step_id] = (label, params)
        events.append({'type': 'tool_call', 'name': label, 'id': step_id, 'input': params})
    status = str(update.get('status') or '').lower()
    if status in ('completed', 'failed') and step_id not in st['done']:
        st['done'].add(step_id)
        events.append(
            {
                'type': 'tool_result',
                'id': step_id,
                'status': 'error' if status == 'failed' else '',
                'content': tool_output(update)[:_TOOL_OUTPUT_LIMIT],
            }
        )
    return events


def translate(update: dict, st: dict) -> list:
    """One session/update as Naota events. Answer text comes out as {'type': '_text'} pieces for the
    caller to assemble."""
    if not isinstance(update, dict):
        return []
    kind = str(update.get('sessionUpdate') or '')
    if kind == 'agent_message_chunk':
        piece = _text_part(update.get('content'))
        return [{'type': '_text', 'content': piece}] if piece else []
    if kind == 'agent_thought_chunk':
        thought = _text_part(update.get('content')).strip()
        return [{'type': 'thinking', 'content': thought[:_THOUGHT_LIMIT]}] if thought else []
    if kind in _TOOL_UPDATES:
        return _tool_events(update, st)
    if kind == 'usage_update':
        try:
            st['context'] = int(update.get('used') or 0) or st['context']
        except (TypeError, ValueError):
            pass
    return []


def usage_event(usage, context: int) -> Optional[dict]:
    """This turn's own token counts from the reply, in the shape the other engines report."""
    if not isinstance(usage, dict) or not usage:
        return None
    fresh = int(usage.get('inputTokens') or 0)
    cached = int(usage.get('cachedReadTokens') or 0)
    written = int(usage.get('outputTokens') or 0)
    return {
        'type': 'usage',
        'context_tokens': int(context or 0) or fresh + cached,
        'input_tokens': fresh,
        'output_tokens': written,
        'total_tokens': int(usage.get('totalTokens') or 0) or fresh + cached + written,
        'cached': cached,
    }


def _prompt_outcome(msg: dict, context: int):
    """agy's reply to session/prompt as (status, error texts, usage event or None)."""
    import localefmt

    if 'error' in msg:
        detail = str(_error_body(msg).get('message') or '')[:_ERROR_TEXT_LIMIT]
        return (
            'error',
            [detail or localefmt.chu('Antigravity CLI lỗi.', 'Antigravity CLI error.')],
            None,
        )
    result = _as_dict(msg.get('result'))
    stop = str(result.get('stopReason') or '')
    status = 'success' if stop in _ANSWERED else 'error'
    problems = []
    if stop == 'refusal':
        problems.append(
            localefmt.chu('Model từ chối trả lời câu này.', 'The model declined to answer this.')
        )
    elif status == 'error':
        problems.append(
            localefmt.chu(
                f'Antigravity CLI dừng lượt ({stop or "không rõ lý do"}).',
                f'Antigravity CLI stopped the turn ({stop or "no reason given"}).',
            )
        )
    return status, problems, usage_event(result.get('usage'), context)


class _Turn:
    """What one `run` call needs to settle its process once the turn is over."""

    def __init__(
        self,
        cli,
        is_bot: bool,
        command_line,
        child_env,
        workdir,
        session_servers,
        lane_keyed: bool,
        pool_key: str,
    ):
        self.cli = cli
        self.is_bot = is_bot
        self.command_line = command_line
        self.child_env = child_env
        self.workdir = workdir
        self.session_servers = session_servers
        self.lane_keyed = lane_keyed
        self.pool_key = pool_key
        self.pooled = None
        self.handle: Optional[AcpHandle] = None
        self.process = None
        self.reader = None
        self.session_id = ''
        self.finished = False
        self.ok = False
        self.keep = False
        self.timed_out = False

    def _recipe(self, effort):
        cli = self.cli
        return _reopener(
            self.command_line,
            self.child_env,
            self.workdir,
            self.session_id,
            cli.model,
            effort,
            cli.mode,
            self.session_servers,
            self.lane_keyed,
        )

    def settle(self) -> None:
        import claude_cli as cc

        cli, process, pooled, session_id = self.cli, self.process, self.pooled, self.session_id
        pool = warm_pool.POOL
        with cc._PROC_LOCK:
            cc._ACTIVE_PROCS.pop(process, None)
        self.reader.detach()
        if self.handle is not None and self.handle.lane is not None:
            self.handle.lane.detach()  # between turns the key points at nobody
        cli.session_id = session_id or None
        # Only a thread that answered is worth resuming; a failed one starts afresh next time,
        # and a bot never resumes.
        cli.resumable = bool(session_id) and self.finished and self.ok and not self.is_bot
        effort = getattr(cli, 'effort', None)
        if self.timed_out or not self.finished:
            # Stopped, out of time, or the chat left mid-turn: the process goes, as on the
            # one-shot path.
            agy_warm._stop(process)
            if pooled is not None:
                pool.release(pooled, keep=False)
            return
        if self.keep:
            current = fingerprint(cli, self.command_line, session_id, self.session_servers)
            if pooled is not None:
                pool.release(pooled, fingerprint=current)
                return
            admitted = pool.admit(
                self.pool_key, KIND, current, self.handle, recipe=self._recipe(effort)
            )
            if admitted is None:
                agy_warm._hand_back_after_turn(cli, process)
            else:
                pool.release(admitted)
            return
        if pooled is not None:
            pool.detach(pooled)  # taken out of the pool; this turn closes the process below
        if self.pool_key and self.ok and session_id:
            # The thread is fine and only this process had to go: the owner's next message still
            # gets a process opened ahead of it (warm_pool.prewarm).
            pool.remember(
                self.pool_key,
                KIND,
                fingerprint(cli, self.command_line, session_id, self.session_servers),
                self._recipe(effort),
            )
        agy_warm._hand_back_after_turn(cli, process)


async def _deliver_prompt(
    turn: _Turn, prompt: str, resume_id: str, permission_mode, pool_note: dict
) -> int:
    """Put the prompt on a warm process or a freshly opened one; returns the prompt's request id.

    A warm process that died between turns is replaced once by a new one on the same thread.
    Raises Fallback when the prompt cannot be sent.
    """
    import antigravity_cli as agy

    cli = turn.cli
    loop = asyncio.get_running_loop()
    was_lost = False
    for _attempt in (1, 2):
        if turn.pooled is not None:
            turn.handle = turn.pooled.handle
            turn.process, turn.reader = turn.handle.proc, turn.handle.lines
            turn.session_id = turn.handle.session_id
            turn.reader.attach(loop, drop_stale=True)
        else:
            lane = turn_lane.Lane() if turn.lane_keyed else None
            opened = await open_session(
                turn.command_line,
                turn.child_env,
                turn.workdir,
                resume_id,
                cli.model,
                getattr(cli, 'effort', None),
                permission_mode,
                turn.session_servers,
                lane=lane,
            )  # raises Fallback
            turn.process, turn.reader, turn.session_id, was_lost, last_id = opened
            turn.handle = AcpHandle(turn.process, turn.reader, turn.session_id, last_id, lane)
            if was_lost:
                pool_note['cold'] = 'thread_lost'
        if not resume_id or was_lost:
            text = agy.first_message(cli.instructions, prompt)
        elif cli.resume_prompt is not None:
            text = cli.resume_prompt
        else:
            text = prompt
        request_id = turn.handle.new_id()
        if turn.handle.lane is not None:
            turn.handle.lane.attach()  # hub calls are read as this turn until it ends
        message = {'sessionId': turn.session_id, 'prompt': [{'type': 'text', 'text': text}]}
        try:
            await asyncio.to_thread(
                agy_warm._write, turn.process, request_line(request_id, 'session/prompt', message)
            )
        except (OSError, ValueError) as exc:
            turn.reader.detach()
            if turn.handle.lane is not None:
                turn.handle.lane.detach()
            if turn.pooled is None:
                agy_warm._stop(turn.process)
                raise Fallback(f'stdin: {type(exc).__name__}: {exc}')
            # The warm process died between turns: open a new one on the same thread.
            warm_pool.POOL.release(turn.pooled, keep=False)
            turn.pooled = None
            pool_note['cold'] = 'process_died'
            continue
        return request_id
    raise Fallback('stdin closed twice')


def _final_errors(collected: list, status: str, timed_out: bool, reader, cap) -> list:
    """The turn's error texts once the stream has ended, sign-in failures reworded."""
    import antigravity_cli as agy
    import localefmt

    found = list(collected)
    if not status and not timed_out:
        # agy ended without answering the prompt: pass on what it said, if anything.
        tail = reader.stderr_tail()
        if agy._la_loi_chua_dang_nhap(tail):
            found.append(tail)
        else:
            found.append(
                tail[:_ERROR_TEXT_LIMIT]
                or localefmt.chu(
                    'Antigravity CLI dừng giữa lượt.', 'Antigravity CLI stopped mid-turn.'
                )
            )
    if timed_out:
        found.append(agy._cau_bao_het_gio('print timeout', cap))
    signed_out = localefmt.chu(
        'Antigravity CLI chưa đăng nhập. Gõ `agy` một lần trên máy chạy Naota.',
        'Antigravity CLI is not signed in. Type `agy` once on the machine running Naota.',
    )
    return [signed_out if agy._la_loi_chua_dang_nhap(text) else text for text in found]


async def run(cli, prompt: str) -> AsyncIterator[dict]:
    """One chat turn on a warm `agy acp`. Yields AntigravityCLI's events (plus `thinking`), starting
    with a `session` event.

    For a NEW thread `prompt` carries the whole context (the instructions are put in front of it);
    when the thread really continues, `cli.resume_prompt` is sent instead. Raises Fallback before
    yielding anything when the turn cannot start here. Sets `cli.retry_one_shot` (and yields nothing
    more) when the turn failed before any text or tool for a reason a retry may cure, so the caller
    reruns it the one-shot way with its own retries.
    """
    import antigravity_cli as agy
    import claude_cli as cc
    import localefmt
    import text_breaks

    is_bot = bool(getattr(cli, 'bot_turn', False))
    # A bot turn always gets a new process and thread, with permissions by BOT_POLICY.
    pool_key = '' if is_bot else str(getattr(cli, 'warm_key', '') or '')
    resume_id = '' if is_bot else str(cli.session_id or '').strip()
    permission_mode = BOT_POLICY if is_bot else cli.mode
    if is_bot:
        cli.bot_tripped = ''
    command_line = cli.acp_args()
    child_env = cli.engine_env()
    workdir = str(cli.cwd)
    session_servers = mcp_servers(cli)
    # Only the hub entry Naota wrote for this turn carries the turn key; a workspace "naota" may
    # point anywhere.
    lane_keyed = isinstance(getattr(cli, 'hub_entry', None), dict)
    turn = _Turn(
        cli, is_bot, command_line, child_env, workdir, session_servers, lane_keyed, pool_key
    )
    pool_note: dict = {}
    if pool_key and resume_id:
        turn.pooled = warm_pool.POOL.take(
            pool_key, KIND, fingerprint(cli, command_line, resume_id, session_servers), pool_note
        )
    if turn.pooled is None and not pool_note.get('cold'):
        pool_note['cold'] = 'no_key' if resume_id else 'new_thread'
    prompt_id = await _deliver_prompt(turn, prompt, resume_id, permission_mode, pool_note)
    process, reader, session_id = turn.process, turn.reader, turn.session_id

    with cc._PROC_LOCK:
        cc._ACTIVE_PROCS[process] = cli.tag
    try:
        # A warm agy carries its conversation's mark from when it started; this turn still has to
        # be found by it.
        import tien_trinh_nen

        tien_trinh_nen.note_mark(cli.tag, tien_trinh_nen.mark_for(cli.tag))
    except Exception:  # noqa: BLE001
        pass

    warm = turn.pooled is not None
    try:
        opening = {'type': 'session', 'session_id': session_id, 'warm': warm}
        if not warm:
            opening['cold'] = pool_note.get('cold') or 'new_thread'
        yield opening
        cap = cli.turn_cap()
        deadline = time.monotonic() + cap if cap > 0 else None
        chunks: list = []
        state = new_state(server_names(cli, session_servers))
        error_texts: list = []
        touched_tools = tool_just_ran = may_still_run = False
        outcome = ''
        while True:
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                line = await reader.get(wait)
            except asyncio.TimeoutError:
                turn.timed_out = True
                break
            if line is None:
                break
            message = _decode(line)
            if message is None:
                continue
            method = message.get('method')
            if not method:
                if message.get('id') != prompt_id:
                    continue
                outcome, problems, usage = _prompt_outcome(message, state['context'])
                error_texts.extend(problems)
                if usage:
                    yield usage
                break
            if 'id' in message:
                reply = answer_request(message, permission_mode, state['hub_ids'], state['servers'])
                await _send_quietly(process, reply)
                continue
            params = _as_dict(message.get('params'))
            if (
                method != 'session/update'
                or str(params.get('sessionId') or session_id) != session_id
            ):
                continue
            update = params.get('update')
            if is_bot:
                native = native_step(update, state)
                if native:
                    # The tripwire: the bot turn reached for agy's own tools. Stop before anything
                    # it read can reach the answer; settle() stops the process.
                    cli.bot_tripped = native
                    print(
                        f'{_LOG} bot turn {cli.tag}: native step {native[:80]!r}, turn stopped',
                        file=sys.stderr,
                    )
                    cancel = {
                        'jsonrpc': '2.0',
                        'method': 'session/cancel',
                        'params': {'sessionId': session_id},
                    }
                    await _send_quietly(process, _encode(cancel))
                    return
            first_new = len(chunks)
            for event in translate(update, state):
                kind = event['type']
                if kind == '_text':
                    chunks.append(event['content'])
                    continue
                if kind == 'tool_call':
                    touched_tools = tool_just_ran = True
                elif kind == 'tool_result':
                    label, args = state['tools'].get(event['id'], ('', {}))
                    if agy_warm.left_running(label, args, str(event.get('content') or '')):
                        may_still_run = True
                yield event
            if tool_just_ran and len(chunks) > first_new:
                text_breaks.break_after_tool(chunks, first_new)
                tool_just_ran = False
            for piece in chunks[first_new:]:
                if piece:
                    yield {'type': 'delta', 'content': piece}
        answer = ''.join(chunks).strip()
        turn.ok = outcome == 'success'
        error_texts = _final_errors(error_texts, outcome, turn.timed_out, reader, cap)
        nothing_done = not (turn.ok or answer or touched_tools or turn.timed_out)
        if not is_bot and nothing_done and any(agy._la_loi_tam_thoi(text) for text in error_texts):
            # Nothing happened yet and the provider may only be busy: the one-shot path retries
            # after a pause.
            cli.retry_one_shot = True
            turn.finished = True
            return
        for text in error_texts:
            yield {'type': 'error', 'content': text}
        if answer:
            yield {'type': 'final', 'content': answer}
        elif turn.ok:
            empty = localefmt.chu(
                'Antigravity CLI chạy xong nhưng không trả về nội dung nào.',
                'Antigravity CLI finished but returned nothing.',
            )
            yield {'type': 'error', 'content': empty}
        turn.keep = bool(pool_key) and turn.ok and not may_still_run and process.poll() is None
        turn.finished = True
    finally:
        turn.settle()
