"""Codex chat turns that accept the owner's new messages while they run.

`codex exec` reads one prompt from stdin and runs to the end, so up to 0.212 a message typed
during a Codex turn waited for the next turn (steer_inbox "after"). Codex's own app (Enter while
it works) uses `turn/steer` of `codex app-server` instead: the message joins the running turn at
the next model request, and one that arrives while the final answer is being written makes Codex
do another round in the same turn. Checked on the pinned 0.153.4 against a fake Responses endpoint
(tests/python/test_codex_steer_0213.py): steering while a command runs, steering during the final
answer, resuming a thread `codex exec` created, the profile's MCP entry passed as `-c`.

Only the main chat engine of a web or chat-channel turn comes here (`CodexCLI.steer`, set by
main.py), and only while that turn's steer inbox is open. Background work, workflows and loops
stay on `codex exec`. Whatever fails before the turn starts (an unreadable profile, a silent
app-server, a thread that will not open) falls back to `codex exec`, the old behaviour exactly.
NAOTA_CODEX_STEER=0 switches this path off.

How app-server differs from exec, each found by trying:
- it ignores the root flags `-m`, `--sandbox`, `--ask-for-approval` and
  `--dangerously-bypass-approvals-and-sandbox`, so model, sandbox and approval go in
  `thread/start`;
- it refuses `-p <profile>`, so the profile file is flattened into `-c key=value` overrides;
- its items are camelCase (`commandExecution`, `aggregatedOutput`); `exec_item` turns them into
  the exec shape the rest of Naota reads (tool labels, file paths, `aggregated_output`).

For chat speed (toc-do-luot-chat-spec):
- the answer streams as Codex writes it (`item/agentMessage/delta`), not one block per message;
- the system prompt is sent once, as `developerInstructions` of `thread/start`, not in front of
  every message (Codex 0.160: a new process resuming the thread without them still follows them);
- a conversation with `cli.warm_key` keeps its app-server and thread for the next turn
  (warm_pool.py), which then only needs `turn/start`. On POSIX a turn that ran a shell command
  hands its process back the old way (stdin closed, process group recorded) so tien_trinh_nen
  can still adopt whatever it left running.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import AsyncIterator, Dict, List, Optional

import steer_inbox
import turn_plan
import turn_lane
import warm_pool

ENV_SWITCH = 'NAOTA_CODEX_STEER'
_INBOX_POLL_S = 0.25  # how often a running turn checks the inbox for messages to pass on
# initialize + thread/start; a required MCP server may use up its startup_timeout_sec here.
START_TIMEOUT_S = 120.0
# After turn/completed, how long to wait for answers to steer requests still on their way.
_STEER_GRACE_S = 2.0
_WARM_START_TIMEOUT_S = 30.0
_POOL_KIND = 'codex'
_REFUSAL = 'Naota does not grant requests from a chat turn'
_CLIENT_INFO = {'clientInfo': {'name': 'naota', 'version': '1'}}

TOOL_TYPES = ('commandExecution', 'mcpToolCall', 'webSearch', 'dynamicToolCall')
# Item types that need no event of their own when they complete.
_SILENT_ITEMS = (
    'userMessage',
    'agentMessage',
    'reasoning',
    'plan',
    'hookPrompt',
    'contextCompaction',
)


class Fallback(Exception):
    """The turn could not start on app-server; run it with `codex exec` instead."""


def enabled() -> bool:
    switch = str(os.getenv(ENV_SWITCH, '1')).strip().lower()
    return switch not in ('0', 'false', 'no', 'off')


def wanted(cli) -> bool:
    """True when this query is the main engine of a chat turn whose steer inbox is open."""
    if not (enabled() and getattr(cli, 'steer', False)):
        return False
    inbox_id = steer_inbox.current_sid()
    return bool(inbox_id) and steer_inbox.INBOX.running(inbox_id)


# ---- profile as `-c` overrides ----
def _toml_value(value) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        # JSON string escapes are also valid escapes in a TOML basic string.
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return '[' + ', '.join(map(_toml_value, value)) + ']'
    if isinstance(value, dict):
        pairs = (f'{json.dumps(str(key))} = {_toml_value(item)}' for key, item in value.items())
        return '{' + ', '.join(pairs) + '}'
    raise ValueError(f'unsupported TOML value {type(value).__name__}')


def _flatten(prefix: str, d: dict, out: List[str]) -> None:
    for raw_key, value in d.items():
        key = str(raw_key)
        if not key or '.' in key:
            # Codex splits a `-c` key at every dot and keeps quotes as written (see mcp_hub,
            # CODEX_VAULT_KEY), so such a key has no override form.
            raise ValueError(f'key {key!r} cannot be passed with -c')
        path = f'{prefix}.{key}' if prefix else key
        if isinstance(value, dict) and value:
            _flatten(path, value, out)
        else:
            out.append(f'{path}={_toml_value(value)}')


def profile_overrides(profile: Optional[str], codex_home: Path) -> List[str]:
    """The `-c` overrides that equal `codex -p <profile>` (app-server refuses -p). Raises Fallback
    when the profile cannot be found or read."""
    if not profile:
        return []
    try:
        import tomllib
    except Exception as exc:  # Python 3.10
        raise Fallback(f'tomllib missing: {exc}')
    for folder in (codex_home, Path.home() / '.codex'):
        candidate = folder / f'{profile}.config.toml'
        if not candidate.is_file():
            continue
        try:
            with open(candidate, 'rb') as handle:
                settings = tomllib.load(handle) or {}
            flat: List[str] = []
            _flatten('', settings, flat)
        except Exception as exc:
            raise Fallback(f'profile {candidate.name}: {type(exc).__name__}: {exc}')
        return flat
    raise Fallback(f'profile {profile!r} not found')


# ---- app-server items in the `codex exec --json` shape ----
_EXEC_STATUS = {
    'inProgress': 'in_progress',
    'completed': 'completed',
    'failed': 'failed',
    'declined': 'declined',
}


def _change_kind(change: dict):
    kind = change.get('kind')
    return (kind or {}).get('type') if isinstance(kind, dict) else kind


def _snake_case(name: str) -> str:
    return ''.join('_' + ch.lower() if ch.isupper() else ch for ch in name)


def exec_item(it: dict) -> dict:
    """An app-server ThreadItem as `codex exec --json` prints it, the shape the rest of Naota reads."""
    kind = str(it.get('type') or '')
    item_id = str(it.get('id') or '')
    status = _EXEC_STATUS.get(str(it.get('status') or ''), it.get('status'))
    if kind == 'commandExecution':
        return {
            'id': item_id,
            'type': 'command_execution',
            'command': it.get('command') or '',
            'aggregated_output': it.get('aggregatedOutput') or '',
            'exit_code': it.get('exitCode'),
            'status': status,
        }
    if kind == 'mcpToolCall':
        return {
            'id': item_id,
            'type': 'mcp_tool_call',
            'server': it.get('server') or '',
            'tool': it.get('tool') or '',
            'arguments': it.get('arguments'),
            'result': it.get('result'),
            'error': it.get('error'),
            'status': status,
        }
    if kind == 'webSearch':
        return {
            'id': item_id,
            'type': 'web_search_call',
            'query': it.get('query') or '',
            'action': it.get('action'),
        }
    if kind == 'dynamicToolCall':
        return {
            'id': item_id,
            'type': 'tool_call',
            'name': it.get('tool') or '',
            'arguments': it.get('arguments'),
            'status': status,
        }
    if kind == 'fileChange':
        changes = [
            {'path': change.get('path'), 'kind': _change_kind(change)}
            for change in it.get('changes') or []
            if isinstance(change, dict)
        ]
        return {'id': item_id, 'type': 'file_change', 'status': status, 'changes': changes}
    converted = {key: value for key, value in it.items() if key not in ('type', 'id')}
    converted['id'] = item_id
    converted['type'] = _snake_case(kind)
    return converted


# ---- talking to app-server ----
class _PipeClient:
    """JSON-RPC over app-server's stdin and stdout. Two reader threads feed one asyncio queue (the
    same pattern as codex_realtime)."""

    _PARK_LIMIT = 500

    def __init__(self, proc, loop: asyncio.AbstractEventLoop):
        self.child = proc
        self.listener = loop
        self.lines: asyncio.Queue = asyncio.Queue()
        self.err_tail: List[str] = []
        self._last_id = 0
        self._guard = threading.Lock()
        # Lines that arrived while no turn was listening (a warm process between turns).
        self._parked: list = []
        # True for a warm process: it outlives the event loop of the turn that opened it.
        self.outlives_turn = False
        for reader in (self._pump_stdout, self._pump_stderr):
            threading.Thread(target=reader, daemon=True).start()

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        """Let a new turn listen on a warm process. Lines that came between turns belonged to the
        previous one and are dropped, except end of file (the process died meanwhile)."""
        with self._guard:
            ended = None in self._parked
            self._parked = []
            self.listener = loop
            self.lines = asyncio.Queue()
        if ended:
            self.lines.put_nowait(None)

    def detach(self) -> None:
        with self._guard:
            self.listener = None

    def _park(self, item) -> None:
        if item is None or len(self._parked) < self._PARK_LIMIT:
            self._parked.append(item)

    def _push(self, item) -> bool:
        with self._guard:
            target_loop, target_queue = self.listener, self.lines
            if target_loop is None:
                self._park(item)
                return True
        try:
            target_loop.call_soon_threadsafe(target_queue.put_nowait, item)
        except RuntimeError:  # that turn is over and its loop is closed
            if not self.outlives_turn:
                return False  # nobody will listen again
            with self._guard:
                if self.listener is target_loop:
                    self.listener = None
                self._parked.append(item)
        return True

    def _pump_stdout(self):
        try:
            for raw in self.child.stdout:
                text = raw.strip()
                if text and not self._push(text):
                    return
        except Exception:
            pass
        self._push(None)  # end of file

    def _pump_stderr(self):
        try:
            for raw in self.child.stderr:
                text = raw.rstrip()
                if not text:
                    continue
                self.err_tail.append(text)
                del self.err_tail[:-200]
        except Exception:
            pass

    def _send_line(self, payload: str) -> None:
        self.child.stdin.write(payload + '\n')
        self.child.stdin.flush()

    def send(self, method: str, params: dict, notify: bool = False) -> int:
        message = {'method': method, 'params': params}
        request_id = 0
        with self._guard:
            if not notify:
                self._last_id += 1
                request_id = self._last_id
                message['id'] = request_id
            self._send_line(json.dumps(message, ensure_ascii=False))
        return request_id

    def reply(self, mid, error: str) -> None:
        with self._guard:
            self._send_line(json.dumps({'id': mid, 'error': {'code': -32601, 'message': error}}))


async def _call(rpc: _PipeClient, method: str, params: dict, deadline: float, seen: list) -> dict:
    """Send a request and wait for its answer; notifications arriving meanwhile go into `seen`."""
    request_id = rpc.send(method, params)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Fallback(f'{method}: no answer')
        line = await asyncio.wait_for(rpc.lines.get(), timeout=remaining)
        if line is None:
            last_words = ' | '.join(rpc.err_tail[-3:])[:300]
            raise Fallback(f'{method}: app-server exited ({last_words})')
        try:
            message = json.loads(line)
        except Exception:
            continue
        is_request = 'method' in message
        if message.get('id') == request_id and not is_request:
            if 'error' in message:
                raise Fallback(f'{method}: {(message.get("error") or {}).get("message")}')
            return message.get('result') or {}
        if is_request and 'id' in message:
            rpc.reply(message['id'], _REFUSAL)
            continue
        seen.append(line)


async def _handshake(rpc: _PipeClient, deadline: float, seen: list) -> None:
    await _call(rpc, 'initialize', _CLIENT_INFO, deadline, seen)
    rpc.send('initialized', {}, notify=True)


def _thread_params(cli, start: bool = False) -> dict:
    params = {
        'cwd': cli.cwd,
        'approvalPolicy': 'never',
        'sandbox': cli.sandbox or 'danger-full-access',
    }
    if cli.model:
        params['model'] = cli.model
    instructions = (cli.instructions or '').strip()
    if start and instructions:
        # Sent once per thread. A resumed thread has them already: from its own thread/start, or,
        # for a thread an older Naota or `codex exec` opened, in front of its first message.
        params['developerInstructions'] = cli.instructions.strip()
    return params


def _resume_params(cli, thread_id: str) -> dict:
    return {**_thread_params(cli), 'threadId': thread_id, 'excludeTurns': True}


def _text_input(text: str) -> list:
    return [{'type': 'text', 'text': text}]


def _id_of(result: dict, key: str) -> str:
    return str((result.get(key) or {}).get('id') or '')


class CodexHandle(warm_pool.Handle):
    """A `codex app-server` whose thread is open, kept between the turns of one conversation."""

    kind = _POOL_KIND

    def __init__(self, proc, rpc: '_PipeClient', thread_id: str, lane=None):
        self.proc = proc
        self.rpc = rpc
        self.thread_id = thread_id
        self.lane = lane

    def alive(self) -> bool:
        return self.proc.poll() is None

    async def close(self) -> None:
        _close_proc(self.proc)
        if self.lane is not None:
            self.lane.close()


def _close_proc(proc) -> None:
    """End the process the way `codex exec` ends: close stdin, so background commands keep their
    process group, then reap it on a side thread."""
    try:
        proc.stdin.close()
    except Exception:
        pass

    def reap(target=proc):
        try:
            target.wait(timeout=10)
        except Exception:
            try:
                target.terminate()
            except Exception:
                pass

    threading.Thread(target=reap, daemon=True).start()


# Threads that received the system prompt as developerInstructions, newest last.
_INSTR_FILE = 'codex_instr_threads.json'
_INSTR_MAX = 2000
_instr_lock = threading.Lock()


def _instr_path() -> Path:
    from config import STATE_DIR

    return Path(STATE_DIR) / _INSTR_FILE


def _instr_threads() -> List[str]:
    try:
        stored = json.loads(_instr_path().read_text(encoding='utf-8'))
    except Exception:
        return []
    return [str(entry) for entry in stored] if isinstance(stored, list) else []


def mark_instructions(thread_id: str) -> None:
    """Record that this thread got the system prompt as developerInstructions at thread/start."""
    if not thread_id:
        return
    with _instr_lock:
        remembered = [known for known in _instr_threads() if known != thread_id]
        remembered.append(thread_id)
        try:
            target = _instr_path()
            target.parent.mkdir(parents=True, exist_ok=True)
            staging = target.with_suffix('.tmp')
            staging.write_text(json.dumps(remembered[-_INSTR_MAX:]), encoding='utf-8')
            os.replace(staging, target)
        except Exception as exc:  # noqa: BLE001 - at worst the next turn sends the prompt again
            print(
                f'[codex steer] cannot record instructions of {thread_id}: {exc}', file=sys.stderr
            )


def carries_instructions(thread_id: str) -> bool:
    """False for a thread an older Naota or `codex exec` opened: its rules sit only in its first
    message, which Codex's compaction may summarise away, so it keeps getting them in front of every
    message."""
    return bool(thread_id) and thread_id in _instr_threads()


def _stat(p) -> str:
    try:
        info = os.stat(p)
    except OSError:
        return '-'
    return f'{info.st_size}:{info.st_mtime_ns}'


def _codex_account(home: str) -> str:
    """Who Codex is signed in as. Not the file's stat: Naota rewrites auth.json every turn when it
    holds the ChatGPT tokens (openai_oauth.write_codex_auth stamps last_refresh), and a refreshed
    token is still the same account."""
    try:
        with open(os.path.join(home, 'auth.json'), encoding='utf-8') as handle:
            auth = json.load(handle) or {}
        account = (auth.get('tokens') or {}).get('account_id')
        return str(account or ('api-key' if auth.get('OPENAI_API_KEY') else ''))
    except Exception:
        return '-'


def _fingerprint(cli, args: List[str]) -> str:
    """What the warm process was opened with. The thread id is part of it, so a rotated or reset
    thread runs cold."""
    import hashlib

    import claude_cli as cc

    try:
        info = os.stat(cli.cli_path)
        binary = f'{cli.cli_path}:{info.st_size}:{info.st_mtime_ns}'
    except OSError:
        binary = str(cli.cli_path)
    # The hub turn key changes with every lane, so it stays out: a pooled slot keeps its own lane.
    stable_args = [
        arg for arg in args if not arg.startswith('mcp_servers.naota.http_headers.X-Naota-Turn')
    ]
    home = str(getattr(cli, 'codex_home', None) or cc._codex_home())
    described = [
        binary,
        stable_args,
        home,
        cli.cwd,
        cli.sandbox or '',
        cli.model or '',
        str(cli.session_id or ''),
        # Codex reads the account and config.toml at start-up, so a change of either needs a
        # new process.
        _codex_account(home),
        _stat(os.path.join(home, 'config.toml')),
    ]
    raw = json.dumps(described, ensure_ascii=False)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _args(cli, turn_key: Optional[str]) -> List[str]:
    """argv for app-server. `turn_key` is the `-c` value with the hub turn key (a lane's fixed key
    on a warm process)."""
    import claude_cli as cc

    account_home = getattr(cli, 'codex_home', None)  # an extra ChatGPT account (plan_accounts)
    home = Path(account_home) if account_home else cc._codex_home()
    settings = [
        *profile_overrides(cli.profile, home),
        *(cli.extra_config or []),
        *cc.codex_windows_sandbox_config(cli.sandbox, account_home),
    ]
    if turn_key:
        settings.append(turn_key)
    if (cli.transport or cc.codex_transport()) == 'http':
        settings.extend(cc.codex_http_config())
    argv = [cli.cli_path]
    for setting in settings:
        argv.extend(('-c', setting))
    argv.append('app-server')
    return argv


def _turn_key(cli, lane) -> Optional[str]:
    if not cli.hub_turn:
        return None
    try:
        import turn_context

        if lane is None:
            return turn_context.codex_override()
        return f'{turn_context.CODEX_HEADER_KEY}="{lane.key}"'
    except Exception:
        return None


def _spawn(args: List[str], cwd: str, acct_home, tag: str = ''):
    import claude_cli as cc

    env = cc.codex_env(acct_home)
    if tag:
        # Whatever its commands leave running can then be adopted (tien_trinh_nen.ENV_MARK).
        env = cc._mark_env(env, tag)
    on_windows = os.name == 'nt'
    return subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        text=True,
        encoding='utf-8',
        errors='replace',
        bufsize=1,
        creationflags=subprocess.CREATE_NO_WINDOW if on_windows else 0,
        start_new_session=not on_windows,
        env=env,
    )


def _note_turn_mark(tag) -> None:
    # A warm app-server carries its conversation's mark from when it started; this turn still has
    # to be found by it.
    try:
        import tien_trinh_nen

        tien_trinh_nen.note_mark(tag, tien_trinh_nen.mark_for(tag))
    except Exception:  # noqa: BLE001
        pass


def _record_group(tag, pid) -> None:
    try:
        import tien_trinh_nen

        tien_trinh_nen.ghi_nhom(tag, pid)
    except Exception:
        pass


async def _start_on_warm(pooled, prompt: str, loop) -> tuple:
    """Start the turn on a pooled process: (turn id, notifications seen). The id is '' when the
    process would not take the turn; the caller then opens a new one."""
    warm = pooled.handle
    warm.rpc.attach(loop)
    if warm.lane is not None:
        warm.lane.attach()
    early_lines: list = []
    request = {'threadId': warm.thread_id, 'input': _text_input(prompt)}
    try:
        reply = await _call(
            warm.rpc, 'turn/start', request, time.monotonic() + _WARM_START_TIMEOUT_S, early_lines
        )
    except (Fallback, asyncio.TimeoutError, OSError, ValueError) as exc:
        print(
            f'[codex warm] turn/start on the warm process failed ({exc}), opening a new one',
            file=sys.stderr,
        )
        return '', early_lines
    except BaseException:
        # Stopped, or the socket dropped right here: the process may have taken the turn with
        # nobody listening, so it cannot go back to the pool.
        warm_pool.POOL.release(pooled, keep=False)
        raise
    return _id_of(reply, 'turn'), early_lines


async def _start_cold(cli, pipe: _PipeClient, prompt: str, early_lines: list) -> tuple:
    """Initialise a fresh app-server, open or resume the thread and start the turn:
    (thread id, turn id). Raises Fallback for anything that goes wrong."""
    give_up_at = time.monotonic() + START_TIMEOUT_S
    try:
        await _handshake(pipe, give_up_at, early_lines)
        if cli.session_id:
            thread_reply = await _call(
                pipe, 'thread/resume', _resume_params(cli, cli.session_id), give_up_at, early_lines
            )
            instructed = False
        else:
            params = _thread_params(cli, start=True)
            thread_reply = await _call(pipe, 'thread/start', params, give_up_at, early_lines)
            instructed = 'developerInstructions' in params
        thread_id = _id_of(thread_reply, 'thread')
        if not thread_id:
            raise Fallback('no thread id')
        if instructed:
            await asyncio.to_thread(mark_instructions, thread_id)
        request = {'threadId': thread_id, 'input': _text_input(prompt)}
        turn_reply = await _call(pipe, 'turn/start', request, give_up_at, early_lines)
        turn_id = _id_of(turn_reply, 'turn')
        if not turn_id:
            raise Fallback('no turn id')
    except asyncio.TimeoutError:
        raise Fallback('start timed out')
    except (OSError, ValueError) as exc:
        raise Fallback(f'{type(exc).__name__}: {exc}')
    return thread_id, turn_id


class _TurnStream:
    """Turns app-server notifications of one turn into CodexCLI's events, keeping the tallies."""

    def __init__(self, cli, thread_id: str, turn_id: str, usage, resumed: bool, started_at: float):
        self.cli = cli
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.usage = usage
        self.resumed = resumed
        self.started_at = started_at
        # This turn's agent messages; `final` leaves the lead-ins out (cc.codex_answer_text).
        self.messages: list = []
        self.streamed: set = set()  # agentMessage ids already shown delta by delta
        self.shown_any = False  # some answer text has gone out this turn
        self.tools_running = 0
        self.ran_command = False
        self.sandbox_broken = False
        self.error_text = ''
        self.tokens = (0, 0, 0)  # input, cache read, output
        self.done = False
        self.status = ''
        self.grace_until = 0.0

    def _resume_failed(self, text: str) -> bool:
        import claude_cli as cc

        return self.resumed and cc._looks_like_codex_resume_error(text)

    def _separator(self) -> list:
        return [{'type': 'text', 'content': '\n'}] if self.shown_any else []

    def handle(self, method, params: dict) -> list:
        if method == 'item/agentMessage/delta':
            return self._delta(params)
        if method == 'item/started':
            return self._item_started(params.get('item') or {})
        if method == 'item/completed':
            return self._item_completed(params.get('item') or {})
        if method == 'turn/plan/updated':
            # The plan Codex keeps for this turn (its update_plan tool), drawn as a checklist.
            plan = turn_plan.from_codex_notification(params)
            return [plan] if plan else []
        if method == 'account/rateLimits/updated':
            try:  # the plan's 5-hour and weekly meters, for the composer ring
                import plan_limits

                plan_limits.ghi_codex(params)
            except Exception:  # noqa: BLE001
                pass
            return []
        if method == 'thread/tokenUsage/updated':
            if params.get('turnId') == self.turn_id:
                self.usage.observe(params.get('tokenUsage') or {})
                self.cli._usage_total = self.usage.previous
                self.tokens = (self.usage.input, self.usage.cache, self.usage.output)
            return []
        if method == 'error':
            return self._error(params)
        if method == 'turn/completed':
            turn = params.get('turn') or {}
            if turn.get('id') == self.turn_id:
                return self._completed(turn)
        return []

    def _delta(self, params: dict) -> list:
        import engine

        piece = engine.strip_provider_markers(str(params.get('delta') or ''))
        if not piece:
            return []
        message_id = str(params.get('itemId') or '')
        events = self._separator() if message_id not in self.streamed else []
        self.streamed.add(message_id)
        self.shown_any = True
        events.append({'type': 'text', 'content': piece})
        return events

    def _item_started(self, item: dict) -> list:
        import claude_cli as cc

        kind = item.get('type')
        if kind in TOOL_TYPES or kind == 'fileChange':
            cc.codex_mark_step(self.messages)
        if kind not in TOOL_TYPES:
            return []
        self.tools_running += 1
        self.ran_command = self.ran_command or kind == 'commandExecution'
        shaped = exec_item(item)
        return [
            {
                'type': 'progress',
                'name': cc._codex_tool_name(shaped),
                'item': shaped,
                'id': shaped['id'],
            }
        ]

    def _item_completed(self, item: dict) -> list:
        import claude_cli as cc
        import engine

        kind = item.get('type')
        if kind == 'contextCompaction':
            # Codex summarised the thread, so earlier tool results may be gone (tool_result_reuse).
            import tool_result_reuse

            tool_result_reuse.forget_current_turn()
        if kind == 'agentMessage':
            text = engine.strip_provider_markers(item.get('text') or '')
            if not text.strip():
                return []
            self.messages.append({'text': text, 'phase': item.get('phase')})
            if str(item.get('id') or '') in self.streamed:
                return []
            events = self._separator()
            self.shown_any = True
            events.append({'type': 'text', 'content': text})
            return events
        if kind in TOOL_TYPES:
            cc.codex_mark_step(self.messages)
            self.tools_running = max(0, self.tools_running - 1)
            self.ran_command = self.ran_command or kind == 'commandExecution'
            shaped = exec_item(item)
            return [
                {
                    'type': 'tool_call',
                    'name': cc._codex_tool_name(shaped),
                    'item': shaped,
                    'id': shaped['id'],
                }
            ]
        if kind and kind not in _SILENT_ITEMS:
            return [{'type': 'item', 'item': exec_item(item)}]
        return []

    def _error(self, params: dict) -> list:
        import claude_cli as cc

        text = str((params.get('error') or {}).get('message') or '')
        if params.get('willRetry') or cc.la_thong_bao_ket_noi_lai(text):
            if 'websocket' in text.lower():
                cc.ghi_codex_ws_hong(text)
            return [{'type': 'retry', 'content': text}]
        self.error_text = text or self.error_text
        return []

    def _completed(self, turn: dict) -> list:
        import claude_cli as cc
        import localefmt

        self.status = str(turn.get('status') or '')
        self.done = True
        self.grace_until = time.monotonic() + _STEER_GRACE_S
        if self.status == 'completed' and not self.messages and self.error_text:
            # A 'completed' turn with no answer after Codex reported an error (a model the plan
            # does not include, a refused request): the error is the outcome, not an empty answer.
            return [
                {
                    'type': 'error',
                    'content': 'Codex: ' + self.error_text,
                    'resume_failed': self._resume_failed(self.error_text),
                }
            ]
        if self.status == 'completed':
            answer = cc.codex_answer_text(self.messages)
            if self.sandbox_broken:
                note = localefmt.chu(cc._NOTE_SANDBOX_HONG, cc._NOTE_SANDBOX_HONG_EN)
                answer = (answer + '\n\n' if answer else '') + note
            try:
                import anh_codex

                answer, _ = anh_codex.dua_anh_ve_brain(
                    answer, self.thread_id, self.started_at, self.cli.vault_root or self.cli.cwd
                )
            except Exception as exc:
                print(f'[anh codex] {type(exc).__name__}: {exc}', file=sys.stderr)
            tokens_in, tokens_cache, tokens_out = self.tokens
            return [
                {
                    'type': 'final',
                    'content': answer,
                    'session_id': self.thread_id,
                    'tokens_in': tokens_in,
                    'tokens_cache_read': tokens_cache,
                    'tokens_out': tokens_out,
                    'usage_telemetry': self.usage.summary(),
                    'request_usage': self.usage.requests,
                }
            ]
        if self.status == 'failed':
            reason = str(
                (turn.get('error') or {}).get('message') or self.error_text or 'turn failed'
            )
            return [
                {
                    'type': 'error',
                    'content': 'Codex: ' + reason,
                    'resume_failed': self._resume_failed(reason),
                }
            ]
        # 'interrupted': the owner pressed Stop, nothing to add.
        return []


def _silence_message(limit: float, cause: str) -> str:
    import localefmt

    waiting_vi = 'đang chờ công cụ' if cause == 'tool' else 'giữa câu trả lời'
    waiting_en = 'waiting on a tool' if cause == 'tool' else 'mid-answer'
    return localefmt.chu(
        f'Codex im {int(limit)}s ({waiting_vi}) - đã dừng để tránh treo server.',
        f'Codex was silent for {int(limit)}s ({waiting_en}) - stopped to avoid hanging the server.',
    )


async def run(cli, prompt: str) -> AsyncIterator[dict]:
    """One chat turn on `codex app-server`, yielding CodexCLI's event dicts. Raises Fallback before
    yielding anything when the turn cannot start there."""
    import claude_cli as cc
    import localefmt
    from claude_sdk_engine import tran_watchdog

    inbox_id = steer_inbox.current_sid()
    account_home = getattr(cli, 'codex_home', None)
    pool_key = str(getattr(cli, 'warm_key', '') or '')
    _note_turn_mark(cli.tag)
    if cli.session_id and cli.instructions and not carries_instructions(cli.session_id):
        # A thread from before the warm path keeps its rules in front of every message.
        prompt = cli.instructions.strip() + '\n\n' + prompt
    hub_lane = turn_lane.Lane() if pool_key else None
    try:
        argv = _args(cli, _turn_key(cli, hub_lane))  # an unreadable profile raises Fallback here
    except BaseException:
        if hub_lane is not None:
            hub_lane.close()
        raise
    opened_with = _fingerprint(cli, argv) if pool_key else ''
    resume_requested = bool(cli.session_id)
    started_at = time.time()
    loop = asyncio.get_running_loop()
    pool_note: dict = {}
    pooled = None
    if pool_key and cli.session_id:
        pooled = warm_pool.POOL.take(pool_key, _POOL_KIND, opened_with, pool_note)
    if pooled is None and not pool_note.get('cold'):
        # No thread to resume, or a conversation that keeps no process.
        pool_note['cold'] = 'new_thread' if pool_key else 'no_key'
    child = pipe = None
    early_lines: list = []
    thread_id = turn_id = ''
    if pooled is not None:
        # Warm: process and thread are open already, so the lane made above is not needed.
        if hub_lane is not None:
            hub_lane.close()
        warm = pooled.handle
        child, pipe, hub_lane, thread_id = warm.proc, warm.rpc, warm.lane, warm.thread_id
        turn_id, early_lines = await _start_on_warm(pooled, prompt, loop)
        if not turn_id:
            warm_pool.POOL.release(pooled, keep=False)
            pooled = None
            child = pipe = None
            early_lines = []
            hub_lane = turn_lane.Lane()
            try:
                argv = _args(cli, _turn_key(cli, hub_lane))
            except BaseException:
                hub_lane.close()
                raise
    if child is None:
        if hub_lane is not None:
            hub_lane.attach()
        try:
            child = _spawn(argv, cli.cwd, account_home, cli.tag)
        except Exception as exc:
            if hub_lane is not None:
                hub_lane.close()
            raise Fallback(f'spawn: {type(exc).__name__}: {exc}')
        pipe = _PipeClient(child, loop)
        pipe.outlives_turn = bool(pool_key)
        if not pool_key:
            # One process per turn, as before, so its group is recorded now. A turn that may keep
            # its process records the group only when handing it back (end of this function);
            # otherwise the warm process itself would look like work left running.
            _record_group(cli.tag, child.pid)
    with cc._PROC_LOCK:
        cc._ACTIVE_PROCS[child] = cli.tag
    turn_open = False
    keep = False
    stream = None
    try:
        if not turn_id:
            thread_id, turn_id = await _start_cold(cli, pipe, prompt, early_lines)
        turn_open = True
        cli.session_id = thread_id
        opening = {'type': 'session', 'session_id': thread_id, 'warm': pooled is not None}
        if pooled is None:
            opening['cold'] = pool_note.get('cold')
        yield opening

        idle_cap = tran_watchdog('NAOTA_CLAUDE_IDLE_TIMEOUT', '0')
        tool_cap = tran_watchdog('NAOTA_CLAUDE_TOOL_TIMEOUT', '0')
        from subscription_usage import CodexUsage

        if pooled:
            baseline = getattr(pooled.handle, 'usage_total', None)
        else:
            baseline = getattr(cli, '_usage_total', None)
        if not resume_requested:
            baseline = {'input': 0, 'cache': 0, 'output': 0}
        stream = _TurnStream(
            cli, thread_id, turn_id, CodexUsage(baseline), resume_requested, started_at
        )
        last_heard = time.monotonic()
        # steer request id -> the inbox items it carried, put back if Codex refuses them
        steering: Dict[int, list] = {}
        backlog = list(early_lines)

        while True:
            if inbox_id and not stream.done:
                queued = steer_inbox.INBOX.take(inbox_id)
                if queued:
                    note = steer_inbox.note_for([entry['text'] for entry in queued])
                    request = {
                        'threadId': thread_id,
                        'expectedTurnId': turn_id,
                        'input': _text_input(note),
                    }
                    try:
                        steering[pipe.send('turn/steer', request)] = queued
                    except Exception:
                        steer_inbox.INBOX.requeue(inbox_id, queued)
            if stream.done and (not steering or time.monotonic() > stream.grace_until):
                break
            if backlog:
                line = backlog.pop(0)
            else:
                try:
                    line = await asyncio.wait_for(pipe.lines.get(), timeout=_INBOX_POLL_S)
                except asyncio.TimeoutError:
                    limit, cause = (tool_cap, 'tool') if stream.tools_running else (idle_cap, 'im')
                    if limit and time.monotonic() - last_heard > limit and not stream.done:
                        cc._kill_tree(child)
                        yield {'type': 'error', 'content': _silence_message(limit, cause)}
                        return
                    continue
            if line is None:  # app-server is gone
                if not stream.done:
                    code = child.poll()
                    if code is not None and code > 0:
                        yield {
                            'type': 'error',
                            'content': cc.codex_error_text(code, pipe.err_tail[-20:]),
                        }
                    else:
                        # Gone before the turn ended, with exit 0 or no code: never an empty bubble.
                        reason = stream.error_text or localefmt.chu(
                            'dừng giữa chừng, chưa trả lời và không báo lỗi',
                            'stopped before answering and reported no error',
                        )
                        yield {'type': 'error', 'content': 'Codex: ' + reason}
                break
            last_heard = time.monotonic()
            if not stream.sandbox_broken and cc._SANDBOX_HONG.search(line):
                stream.sandbox_broken = True
            try:
                message = json.loads(line)
            except Exception:
                continue
            method = message.get('method')
            if not method and 'id' in message:  # an answer to one of our requests
                carried = steering.pop(message['id'], None)
                if carried is not None and 'error' in message:
                    # The turn ended first: these messages run as the next turn.
                    steer_inbox.INBOX.requeue(inbox_id, carried)
                continue
            if method and 'id' in message:
                pipe.reply(message['id'], _REFUSAL)
                continue
            params = message.get('params') or {}
            if params.get('threadId') not in (None, thread_id):
                continue  # a sub-agent's own thread
            if params.get('turnId') not in (None, turn_id):
                continue  # late news of an earlier turn on a warm process
            for event in stream.handle(method, params):
                yield event
        # Keep the process only after a clean, finished turn that ran no shell command. A command
        # may have left something running: on POSIX only the old hand-back lets tien_trinh_nen
        # adopt it, and on Windows a later Stop (taskkill /T on the warm process) would kill it.
        keep = (
            bool(pool_key)
            and stream.done
            and stream.status == 'completed'
            and not steering
            and child.poll() is None
            and not stream.ran_command
        )
    finally:
        if not turn_open:
            print(
                f'[codex steer] fallback to exec ({" | ".join(pipe.err_tail[-2:])[:200]})',
                file=sys.stderr,
            )
        with cc._PROC_LOCK:
            cc._ACTIVE_PROCS.pop(child, None)
        if hub_lane is not None:
            hub_lane.detach()
        handed_off = False
        if keep:
            pipe.detach()
            current = _fingerprint(cli, argv)  # the session id is this thread now
            if pooled is not None:
                pooled.handle.usage_total = stream.usage.previous
                warm_pool.POOL.release(pooled, fingerprint=current)
                handed_off = True
            else:
                admitted = warm_pool.POOL.admit(
                    pool_key,
                    _POOL_KIND,
                    current,
                    CodexHandle(child, pipe, thread_id, hub_lane),
                    recipe=_recipe(cli, argv, account_home, thread_id),
                )
                if admitted is not None:
                    admitted.handle.usage_total = stream.usage.previous
                    warm_pool.POOL.release(admitted)
                    handed_off = True
        elif pooled is not None:
            # A warm turn that ended badly: hand the process back the old way so a command it left
            # behind is adopted.
            warm_pool.POOL.forget(pool_key)
            pooled = None
        if not handed_off:
            if pool_key:
                _record_group(cli.tag, child.pid)
            _close_proc(child)
            if hub_lane is not None:
                hub_lane.close()


def _recipe(cli, base_argv: List[str], acct_home, thread_id: str):
    """How to reopen this process ahead of the next turn: same argv, same thread, resumed. The
    instructions live on the thread."""
    import turn_context

    workdir = cli.cwd
    resume_request = _resume_params(cli, thread_id)
    tag = str(getattr(cli, 'tag', '') or '')
    header_key = turn_context.CODEX_HEADER_KEY
    # Match the turn header ONLY. The flattened hub profile also puts `...http_headers.Authorization=`
    # (and `X-Naota-Mode`, `X-Naota-Vault`) in args ahead of the turn key; matching the bare
    # `http_headers.` prefix once replaced the hub Bearer with the lane key, so every prewarmed
    # process got 401 from /hub/mcp and ran without Naota's tools.
    lane_arg = next((arg for arg in base_argv if arg.startswith(header_key + '=')), None)

    async def reopen() -> CodexHandle:
        hub_lane = turn_lane.Lane() if lane_arg else None
        launch_argv = list(base_argv)
        if hub_lane is not None:
            launch_argv = [
                f'{header_key}="{hub_lane.key}"' if arg == lane_arg else arg for arg in launch_argv
            ]
        child = _spawn(launch_argv, workdir, acct_home, tag)
        pipe = _PipeClient(child, asyncio.get_running_loop())
        pipe.outlives_turn = True
        try:
            deadline = time.monotonic() + START_TIMEOUT_S
            await _handshake(pipe, deadline, [])
            await _call(pipe, 'thread/resume', resume_request, deadline, [])
        except BaseException:
            _close_proc(child)
            if hub_lane is not None:
                hub_lane.close()
            raise
        pipe.detach()
        return CodexHandle(child, pipe, thread_id, hub_lane)

    return reopen
