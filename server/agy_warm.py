"""Antigravity chat turns served by one long-lived agy process per conversation.

Timings the owner took on agy 1.5.15 with Naota's real 58 KB context (gemini-4-hydrogen-high):

    fresh process each turn, full prompt each time ....... first word 11.6 s, turn 14.7 s, cache 0%
    fresh process with --conversation, message only ...... first word 3.7 s, turn 4.4 s, cache 85%
    warm process on --input-format stream-json, turns 2-4  first word 1.6-2.7 s, turn 2.2-2.9 s, cache 92%

What agy does in this mode (checked again on 1.5.15, Windows):

- Started with `--input-format stream-json --output-format stream-json` it prints an `init` line with
  its conversation_id roughly 2.5 s in, before receiving anything. Every stdin line of the form
  {"event":"user","message":{"role":"user","content":...}} is one turn, closed by a `result` line,
  after which the process waits for the next line. Closing stdin makes it exit (about 2.7 s later,
  code 0). A 208 KB line with all non-ASCII characters escaped is read in one piece.
- `--conversation <id>` continues that thread, memory included. An unknown id is not an error: agy
  warns on stderr and starts a NEW conversation under another id. That is why the id in `init` is
  checked against the requested one before sending, and a thread that was not found gets the full
  context again.
- There is no system-prompt flag, so the instructions ride in the first message of a thread. A
  continued thread already has them, and later turns send only the per-turn facts plus the new
  message (`cli.resume_prompt`). Resending the 58 KB on every continued turn was slower than not
  continuing at all, and it grew the thread from 27k to 47.5k tokens.
- `result.usage` is a running total for the whole process; the numbers of one turn are added up from
  its `agent_response` steps (antigravity_cli._doi_su_kien).

Only the owner's dashboard chat uses this path (main sets `cli.stream_turns`, plus `cli.warm_key` for
warm_pool). Any failure before the message is written (no init, a rejected flag, an early exit)
raises Fallback, and the turn runs one-shot exactly as it always did. NAOTA_AGY_RESUME=0 disables the
whole path.

When a turn may have left a command running, its process is ended the one-shot way (stdin closed,
process group recorded) so tien_trinh_nen can still adopt the leftovers, the same rule codex_steer
applies to Codex."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress

import warm_pool

ENV_SWITCH = 'NAOTA_AGY_RESUME'
KIND = 'agy'
# `init` usually arrives 2-3 s after launch, later on a slow sign-in check or a cold disk. Beyond this
# the turn goes one-shot.
START_TIMEOUT_S = 45.0
# agy takes 2-3 s to quit after stdin closes. Beyond this agy alone is stopped, never its group.
EXIT_GRACE_S = 20.0

_OFF_VALUES = ('0', 'false', 'no', 'off')
# A run_command whose output never reports an exit code, or a command line that launches something
# in the background, may still have work going: such a turn hands its process back (see above).
_FINISHED = re.compile(r'exited with code', re.I)
_LAUNCHERS = (
    'nohup',
    'setsid',
    'disown',
    'start-process',
    'start-job',
    r'start\s+/b',
    r'screen\s+-dm',
    r'tmux\s+new',
)
_LEAVES_RUNNING = re.compile(
    r'(?:^|[\s;&|(])(?:' + '|'.join(_LAUNCHERS) + r')\b' + r'|(?<!&)&\s*(?:$|;|\n|\))', re.I
)
_SHELL_TOOLS = ('run_command',)
_COMMAND_KEYS = ('commandline', 'command', 'cmd')
# What _decode returns for a line that is not JSON.
_NOT_JSON = object()
# What Lines.next_line returns when the wait ran out.
_TIMED_OUT = object()


class Fallback(Exception):
    """This turn cannot start on the stream path and should run one-shot instead."""


def enabled() -> bool:
    switch = str(os.getenv(ENV_SWITCH, '1')).strip().lower()
    return switch not in _OFF_VALUES


def _decode(raw: str):
    with suppress(ValueError):
        return json.loads(raw)
    return _NOT_JSON


def _event_kind(event) -> str:
    return str(event.get('event') or event.get('type') or '').lower()


def _engine():
    """antigravity_cli, imported late: it imports this module."""
    import antigravity_cli

    return antigravity_cli


def _adopter():
    """tien_trinh_nen, which adopts what a finished engine left running."""
    import tien_trinh_nen

    return tien_trinh_nen


class Lines:
    """Stdout of one agy process, read by a background thread and passed to the event loop of
    whichever turn is currently running.

    While no turn listens, lines pile up in a backlog. A warm turn throws away what the previous
    turn left behind (that answer ended with its `result`) but keeps the end-of-stream marker, so a
    process that died in between is still noticed."""

    def __init__(self, process):
        self._process = process
        self._mutex = threading.Lock()
        self._backlog: deque = deque()
        self._listener: tuple | None = None
        self._err_lines: deque = deque(maxlen=40)
        readers = ((self._pump_stdout, 'out'), (self._pump_stderr, 'err'))
        for target, label in readers:
            threading.Thread(target=target, daemon=True, name='naota-agy-warm-' + label).start()

    def _pump_stdout(self) -> None:
        # A pipe that breaks ends the stream just like EOF.
        with suppress(Exception):
            for raw in iter(self._process.stdout.readline, ''):
                cleaned = raw.strip()
                if cleaned:
                    self._offer(cleaned)
        # None marks the end of the stream.
        self._offer(None)

    def _pump_stderr(self) -> None:
        with suppress(Exception):
            for raw in iter(self._process.stderr.readline, ''):
                if raw.strip():
                    self._err_lines.append(raw.rstrip())

    def _deliver(self, item) -> bool:
        """Hand an item to the listening loop. False when nobody can take it right now."""
        if self._listener is None:
            return False
        target_loop, target_queue = self._listener
        if target_loop is None or target_queue is None or target_loop.is_closed():
            return False
        with suppress(RuntimeError):
            target_loop.call_soon_threadsafe(target_queue.put_nowait, item)
            return True
        return False

    def _offer(self, item) -> None:
        with self._mutex:
            if not self._deliver(item):
                self._backlog.append(item)

    def attach(self, loop: asyncio.AbstractEventLoop, drop_stale: bool = False) -> None:
        with self._mutex:
            fresh = asyncio.Queue()
            self._listener = (loop, fresh)
            pending, self._backlog = self._backlog, deque()
            for item in pending:
                if item is None or not drop_stale:
                    fresh.put_nowait(item)

    def detach(self) -> None:
        with self._mutex:
            self._listener = None

    async def get(self, timeout: float | None):
        if self._listener is None:
            raise RuntimeError('not attached')
        waiting = self._listener[1].get()
        if timeout is not None:
            waiting = asyncio.wait_for(waiting, timeout)
        return await waiting

    async def next_line(self, timeout: float | None):
        """Like get(), but a wait that runs out returns _TIMED_OUT instead of raising."""
        with suppress(asyncio.TimeoutError):
            return await self.get(timeout)
        return _TIMED_OUT

    def stderr_tail(self, count: int = 6) -> str:
        recent = list(self._err_lines)[-count:]
        return '\n'.join(recent).strip()


class AgyHandle(warm_pool.Handle):
    """A live agy with its conversation open, parked between the turns of one chat."""

    kind = KIND

    def __init__(self, process, reader: Lines, thread_id: str):
        self.process = process
        self.reader = reader
        self.thread_id = thread_id

    def alive(self) -> bool:
        return self.process.poll() is None

    async def close(self) -> None:
        hand_back(self.process)


def hand_back(process) -> threading.Event:
    """End agy the way a one-shot run ends: close stdin and let it exit by itself (its children keep
    their process group for tien_trinh_nen). Only agy itself is stopped if it is still alive after
    EXIT_GRACE_S. The returned event is set once agy is gone."""
    exited = threading.Event()
    with suppress(Exception):
        process.stdin.close()

    def wait_for_exit():
        try:
            process.wait(timeout=EXIT_GRACE_S)
        except Exception:  # noqa: BLE001 - still alive (or unwaitable): stop agy alone
            _engine().end_engine_only({'proc': process})
        exited.set()

    threading.Thread(target=wait_for_exit, daemon=True, name='naota-agy-warm-reap').start()
    return exited


def _file_stamp(config_file) -> str:
    digest = '-'
    with suppress(OSError):
        digest = hashlib.sha256(config_file.read_bytes()).hexdigest()
    return f'{config_file}:{digest}'


def _mcp_digest(cli) -> str:
    """Digest of the files agy reads its MCP servers from (shared HOME files plus the brain's own).
    agy reads them only at launch, so a process started before the hub entry changed (another
    mode, another brain, a new hub token) must not be reused."""
    config_files = []
    with suppress(Exception):
        config_files = _engine().duong_mcp(getattr(cli, 'cwd', None))
    return '|'.join(_file_stamp(config_file) for config_file in config_files)


def fingerprint(cli, argv: list, thread: str) -> str:
    """Everything a warm process was started with. The conversation is included, so a rotated or
    reset thread never reuses a process."""
    opened_with = [
        _engine()._chu_ky_cli(cli.cli_path or ''),
        list(argv),
        str(cli.cwd or ''),
        str(getattr(cli, 'agy_home', None) or ''),
        _mcp_digest(cli),
        str(thread or ''),
    ]
    encoded = json.dumps(opened_with, ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def message_line(content: str) -> str:
    """The stdin line for one turn. All non-ASCII characters are escaped, so only ASCII crosses the
    pipe and a read can never split a multi-byte character (the garbled "gm", "hn" seen in
    Vietnamese text before)."""
    payload = {'event': 'user', 'message': {'role': 'user', 'content': content}}
    return json.dumps(payload, ensure_ascii=True) + '\n'


def _write(process, payload: str) -> None:
    pipe = process.stdin
    pipe.write(payload)
    pipe.flush()


def _spawn(command: list, folder: str, environ):
    import claude_cli

    pipe = subprocess.PIPE
    return subprocess.Popen(
        command,
        stdin=pipe,
        stdout=pipe,
        stderr=pipe,
        cwd=folder,
        text=True,
        encoding='utf-8',
        errors='replace',
        bufsize=1,
        creationflags=claude_cli._no_window(),
        start_new_session=os.name != 'nt',
        env=environ,
    )


async def _await_init(reader: Lines, budget: float) -> str:
    """Read lines until agy's `init` and return its conversation id. Raises Fallback."""
    give_up_at = time.monotonic() + budget
    while (remaining := give_up_at - time.monotonic()) > 0:
        received = await reader.next_line(remaining)
        if received is _TIMED_OUT:
            break
        if received is None:
            raise Fallback(f'exited at start ({reader.stderr_tail(2)[:200]})')
        event = _decode(received)
        if event is not _NOT_JSON and _event_kind(event) == 'init':
            return str(event.get('conversation_id') or '').strip()
    raise Fallback('no init')


async def open_process(command: list, folder: str, environ, timeout: float = START_TIMEOUT_S):
    """Launch agy and wait for `init`. Returns (proc, lines, conversation_id); raises Fallback."""
    try:
        process = await asyncio.to_thread(_spawn, command, folder, environ)
    except Exception as error:  # noqa: BLE001
        raise Fallback(f'spawn: {type(error).__name__}: {error}')
    reader = Lines(process)
    reader.attach(asyncio.get_running_loop())
    started = False
    try:
        conversation = await _await_init(reader, timeout)
        started = True
    finally:
        if not started:
            # No init, or the wait was cancelled: nothing may keep running.
            reader.detach()
            _stop(process)
    return process, reader, conversation


def _stop(process) -> None:
    """Kill a process that must not go on (no init, the turn was stopped): the whole tree, like
    the one-shot path."""
    if process.poll() is None:
        import claude_cli

        killer = threading.Thread(
            target=claude_cli._kill_tree, args=(process,), daemon=True, name='naota-agy-warm-stop'
        )
        killer.start()


def _recipe(cli, command: list, environ, thread: str):
    """A way to relaunch this conversation's process before its next turn (warm_pool.prewarm)."""
    folder = cli.cwd

    async def reopen() -> AgyHandle:
        process, reader, reopened = await open_process(command, folder, environ)
        reader.detach()
        if reopened == thread:
            return AgyHandle(process, reader, reopened)
        hand_back(process)
        raise RuntimeError('the conversation did not come back')

    return reopen


def left_running(tool: str, arguments: dict, printed: str) -> bool:
    """Whether a shell step may have left something running once the turn is over."""
    if tool not in _SHELL_TOOLS:
        return False
    command = next(
        (
            value
            for key, value in (arguments or {}).items()
            if str(key).lower() in _COMMAND_KEYS and isinstance(value, str)
        ),
        '',
    )
    if _FINISHED.search(printed or ''):
        return _LEAVES_RUNNING.search(command) is not None
    return True


def _opening_text(cli, prompt: str, continuing: bool) -> str:
    """What to send: the short resume prompt on a continued thread, else the full context with the
    instructions in front."""
    if not continuing:
        return _engine().first_message(cli.instructions, prompt)
    if cli.resume_prompt is None:
        return prompt
    return cli.resume_prompt


class _Turn:
    """Everything one turn holds on to, from the process it talks to until it is settled."""

    def __init__(self, cli, prompt: str):
        self.cli = cli
        self.prompt = prompt
        self.warm_key = str(getattr(cli, 'warm_key', '') or '')
        self.wanted = str(cli.session_id or '').strip()
        self.base = cli.stream_args('')
        self.environ = cli.engine_env()
        self.why: dict = {}
        self.slot = None
        self.process = None
        self.reader: Lines | None = None
        self.thread = ''
        self.finished = self.keep = self.succeeded = self.timed_out = False

    def claim_slot(self) -> None:
        if self.warm_key and self.wanted:
            wanted_print = fingerprint(self.cli, self.base, self.wanted)
            self.slot = warm_pool.POOL.take(self.warm_key, KIND, wanted_print, self.why)
        if self.slot is None and not self.why.get('cold'):
            self.why['cold'] = 'no_key' if self.wanted else 'new_thread'

    async def _take_process(self) -> bool:
        """Point this turn at a process. True when the thread really continues."""
        if self.slot is not None:
            parked = self.slot.handle
            self.process, self.reader, self.thread = parked.process, parked.reader, parked.thread_id
            self.reader.attach(asyncio.get_running_loop(), drop_stale=True)
            return bool(self.wanted)
        command = self.cli.stream_args(self.wanted)
        # open_process raises Fallback when agy cannot start.
        self.process, self.reader, self.thread = await open_process(
            command, self.cli.cwd, self.environ
        )
        if self.wanted and self.thread != self.wanted:
            self.why['cold'] = 'thread_lost'
            print(
                f'[antigravity warm] conversation {self.wanted[:8]} did not come back'
                f' (agy opened {self.thread[:8]}), sending the whole context',
                file=sys.stderr,
            )
            return False
        return bool(self.wanted)

    async def send_first(self) -> None:
        """Write this turn's message, reopening the process once if the parked one had died."""
        for _round in range(2):
            continuing = await self._take_process()
            wire = message_line(_opening_text(self.cli, self.prompt, continuing))
            try:
                await asyncio.to_thread(_write, self.process, wire)
                return
            except (OSError, ValueError) as error:
                self.reader.detach()
                if self.slot is None:
                    _stop(self.process)
                    raise Fallback(f'stdin: {type(error).__name__}: {error}')
                # The parked process died between turns: open a fresh one on the same thread.
                warm_pool.POOL.release(self.slot, keep=False)
                self.slot = None
                self.why['cold'] = 'process_died'
        raise Fallback('stdin closed twice')

    def register(self) -> None:
        import claude_cli

        tag = self.cli.tag
        with claude_cli._PROC_LOCK:
            claude_cli._ACTIVE_PROCS[self.process] = tag
        # A warm agy carries its conversation's mark from launch; this turn must still look for it.
        with suppress(Exception):
            adopter = _adopter()
            adopter.note_mark(tag, adopter.mark_for(tag))

    def _reopen_recipe(self):
        return _recipe(self.cli, self.cli.stream_args(self.thread), self.environ, self.thread)

    def close(self) -> None:
        import claude_cli

        with claude_cli._PROC_LOCK:
            claude_cli._ACTIVE_PROCS.pop(self.process, None)
        self.reader.detach()
        self.cli.session_id = self.thread or None
        # Only a thread that answered is worth resuming; one that just failed is reopened fresh.
        self.cli.resumable = bool(self.thread) and self.finished and self.succeeded
        if self.finished and not self.timed_out:
            settle = self._park if self.keep else self._let_go
            settle()
            return
        # Stopped, out of time, or the chat left mid-turn: the process goes, as on the one-shot path.
        _stop(self.process)
        if self.slot is not None:
            warm_pool.POOL.release(self.slot, keep=False)

    def _park(self) -> None:
        current = fingerprint(self.cli, self.base, self.thread)
        if self.slot is not None:
            warm_pool.POOL.release(self.slot, fingerprint=current)
            return
        handle = AgyHandle(self.process, self.reader, self.thread)
        admitted = warm_pool.POOL.admit(
            self.warm_key, KIND, current, handle, recipe=self._reopen_recipe()
        )
        if admitted is not None:
            warm_pool.POOL.release(admitted)
            return
        _hand_back_after_turn(self.cli, self.process)

    def _let_go(self) -> None:
        if self.slot is not None:
            # Out of the pool; the process is closed just below.
            warm_pool.POOL.detach(self.slot)
        if self.warm_key and self.succeeded and self.thread:
            # The thread is healthy and only this process had to go, so the owner's next message
            # can still have one opened ahead of it (warm_pool.prewarm).
            current = fingerprint(self.cli, self.base, self.thread)
            warm_pool.POOL.remember(self.warm_key, KIND, current, self._reopen_recipe())
        _hand_back_after_turn(self.cli, self.process)


class _ToolWatch:
    """Remembers the tool calls of a turn so their results can tell whether work was left running."""

    def __init__(self):
        self.calls = {}
        self.used = False
        self.maybe_running = False

    def called(self, event: dict) -> None:
        self.used = True
        call_id = str(event.get('id') or '')
        self.calls[call_id] = (str(event.get('name') or ''), event.get('input') or {})

    def returned(self, event: dict) -> None:
        call_id = str(event.get('id') or '')
        tool, arguments = self.calls.get(call_id, ('', {}))
        if left_running(tool, arguments, str(event.get('content') or '')):
            self.maybe_running = True


def _exit_reason(reader: Lines) -> str:
    """Why agy ended without a `result` line, from what it wrote on stderr."""
    import localefmt

    said = reader.stderr_tail()
    if _engine()._la_loi_chua_dang_nhap(said):
        return localefmt.chu(
            'Antigravity CLI chưa đăng nhập. Gõ `agy` một lần trên máy chạy Naota.',
            'Antigravity CLI is not signed in. Type `agy` once on the machine running Naota.',
        )
    if said:
        return said[:1500]
    return localefmt.chu('Antigravity CLI dừng giữa lượt.', 'Antigravity CLI stopped mid-turn.')


async def _turn_events(turn: _Turn, deadline: float | None):
    """The turn's stdout events until the stream ends or the deadline passes (which marks the turn
    timed out). Lines that are not JSON and agy's `init` are skipped."""
    reader = turn.reader

    def time_left():
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    while (received := await reader.next_line(time_left())) is not None:
        if received is _TIMED_OUT:
            turn.timed_out = True
            return
        event = _decode(received)
        if event is not _NOT_JSON and _event_kind(event) != 'init':
            yield event


async def run(cli, prompt: str) -> AsyncIterator[dict]:
    """One chat turn on a stream-json agy. Yields AntigravityCLI's events, preceded by a `session`
    event.

    `prompt` holds the full context for a NEW thread (the instructions are put in front of it); on
    a thread that really continues, `cli.resume_prompt` is sent instead. Raises Fallback before
    yielding anything when the turn cannot start here. When the turn fails before any text or tool
    for a reason a retry may cure, it sets `cli.retry_one_shot` and yields nothing more, so the
    caller reruns it one-shot with its own retries."""
    import antigravity_cli
    import localefmt
    import text_breaks

    turn = _Turn(cli, prompt)
    turn.claim_slot()
    await turn.send_first()
    turn.register()

    was_warm = turn.slot is not None
    reader = turn.reader
    try:
        opening = {'type': 'session', 'session_id': turn.thread, 'warm': was_warm}
        if not was_warm:
            opening['cold'] = turn.why.get('cold') or 'new_thread'
        yield opening
        budget = cli.turn_cap()
        deadline = time.monotonic() + budget if budget > 0 else None
        chunks: list = []
        # stream_turn: usage is the sum of this turn's steps (antigravity_cli._doi_su_kien).
        channel: dict = {'stream_turn': True}
        problems: list = []
        tools = _ToolWatch()
        break_pending = False
        outcome = ''
        async with aclosing(_turn_events(turn, deadline)) as events:
            async for event in events:
                kind = _event_kind(event)
                seen = len(chunks)
                for emitted in cli._doi_su_kien(event, chunks, channel):
                    emitted_type = emitted.get('type')
                    if emitted_type == 'error':
                        problems.append(str(emitted.get('content') or ''))
                        continue
                    if emitted_type == 'tool_call':
                        tools.called(emitted)
                        break_pending = True
                    elif emitted_type == 'tool_result':
                        tools.returned(emitted)
                    yield emitted
                if break_pending and len(chunks) > seen:
                    text_breaks.break_after_tool(chunks, seen)
                    break_pending = False
                for chunk in chunks[seen:]:
                    if chunk:
                        yield {'type': 'delta', 'content': chunk}
                if kind == 'result':
                    success = antigravity_cli.is_success_result(event)
                    outcome = 'success' if success else 'error'
                    break
        joined = ''.join(chunks).strip()
        answer = antigravity_cli._chot_van(joined, channel.get('toan_van', ''))
        turn.succeeded = outcome == 'success'
        if turn.timed_out:
            problems.append(antigravity_cli._cau_bao_het_gio('print timeout', budget))
        elif not outcome:
            # agy quit with no result line: report what it said, if anything.
            problems.append(_exit_reason(reader))
        nothing_done = not (turn.succeeded or answer or tools.used or turn.timed_out)
        if nothing_done and any(antigravity_cli._la_loi_tam_thoi(p) for p in problems):
            # Nothing happened yet and the provider may just be busy: the one-shot path retries
            # after a pause.
            cli.retry_one_shot = True
            turn.finished = True
            return
        for problem in problems:
            yield {'type': 'error', 'content': problem}
        if answer:
            yield {'type': 'final', 'content': answer}
        elif turn.succeeded:
            empty = localefmt.chu(
                'Antigravity CLI chạy xong nhưng không trả về nội dung nào.',
                'Antigravity CLI finished but returned nothing.',
            )
            yield {'type': 'error', 'content': empty}
        turn.keep = (
            bool(turn.warm_key)
            and turn.succeeded
            and not tools.maybe_running
            and turn.process.poll() is None
        )
        turn.finished = True
    finally:
        turn.close()


def _hand_back_after_turn(cli, process) -> None:
    """End the turn's process the one-shot way, and let tien_trinh_nen adopt what it left behind
    once agy itself is gone."""
    exited = hand_back(process)
    with suppress(Exception):
        adopter = _adopter()
        adopter.ghi_nhom(cli.tag, process.pid)
        adopter.note_engine_exiting(cli.tag, exited)
