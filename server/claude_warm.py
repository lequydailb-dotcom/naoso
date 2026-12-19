"""Owner chat turns on Claude Code, served by one long-lived `claude` process per conversation.

Background (toc-do-luot-chat-spec): a cold turn through `ClaudeSDK.query` boots the CLI and reconnects every MCP
server before the model sees a single token. NAOTA instead parks the connected client in warm_pool after the turn,
so the next message of the same conversation is simply written to a process that is already up.

Why a separate module: claude_sdk_engine.py is pinned to its qualified bytes (tests/python/test_plan_limits.py hashes
it), so nothing can be added there. The turn loop here follows the engine's own loop and reaches the engine's helpers
as module attributes (`eng.map_message` and friends), which keeps the plan_limits wrapper in the path.

What a reused process changes, and what it does not:
- options, watchdogs and the yielded events are the cold turn's own (built by the engine's `_options`);
- the hub header names the slot's lane (turn_lane.Lane), and the lane follows whichever turn is current;
- connecting happens inside the lane's context, so the SDK tasks born at connect time (hooks, in-process plugin
  tools) run on behalf of the current turn;
- steering and stderr reach the current turn's engine through the handle.
The system prompt is not part of the fingerprint. Claude Code keeps the prompt of a session's first turn when it
resumes that session (measured), so a reused process shows the model exactly what a fresh one would.

`query(cli, prompt, key)` falls back to `cli.query(prompt)` whenever a turn is not eligible.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import sys
import time
from typing import AsyncIterator, Optional

import turn_lane
import warm_pool


def _log(line: str) -> None:
    print(line, file=sys.stderr)


def _end_of_turn_note(message) -> bool:
    """True for a trailing system note that is safe to skip (background task news is not)."""
    is_system = isinstance(message, dict) and message.get('type') == 'system'
    return is_system and not str(message.get('subtype') or '').startswith('task_')


def _reader_open(sdk_query) -> bool:
    reader_task = getattr(sdk_query, '_read_task', None)
    closed = getattr(sdk_query, '_closed', False)
    return not closed and (reader_task is None or not reader_task.done())


def _process_running(client) -> bool:
    """Peek at the SDK's private state. Raises when those fields are missing; the caller deals with it."""
    child = client._transport._process
    return child is not None and child.returncode is None and _reader_open(client._query)


def _queued(inbox, empty_signal):
    """Yield the messages already waiting in the stream, without blocking; stop once it is empty."""
    while True:
        try:
            yield inbox.receive_nowait()
        except empty_signal:
            return


class ClaudeHandle(warm_pool.Handle):
    kind = 'claude'

    def __init__(self, client, lane):
        self.client = client
        self.lane = lane
        self.dead = False
        # The engine whose turn is on this process at the moment (hooks and stderr go there).
        self.cli = None
        # Fingerprint parts as of the last release; a later miss reports which of them moved.
        self.parts = None
        # (parts, recipe) to restart this process on a fresh thread, used by prepare_new_thread.
        self.new_thread = None

    def alive(self) -> bool:
        if self.dead:
            return False
        # An SDK without those private fields leaves only our own flag to go by.
        with contextlib.suppress(Exception):
            return _process_running(self.client)
        return True

    def quiet(self) -> bool:
        """Whether the last turn left the message stream empty.

        There is one stream per client, so anything the CLI emitted after the last result (a background task
        reporting in, a turn it started by itself) would leak into the next turn. Harmless end-of-turn notes are
        consumed; any other leftover means the state is unknown and the process is not reused."""
        try:
            import anyio

            inbox = self.client._query._message_receive
        except Exception:  # noqa: BLE001
            return True
        try:
            return all(map(_end_of_turn_note, _queued(inbox, anyio.WouldBlock)))
        except Exception:  # noqa: BLE001 - a broken stream cannot be reused
            return False

    def attach_turn(self, engine) -> None:
        """Bind the lane and the forwarded hooks to the turn that is starting."""
        self.lane.attach()
        self.cli = engine

    def detach_turn(self) -> None:
        self.lane.detach()
        self.cli = None

    async def close(self) -> None:
        self.dead = True
        with contextlib.suppress(Exception):
            await self.client.disconnect()
        own_lane = self.lane
        if own_lane is not None:
            own_lane.close()

    async def steer_hook(self, input_data, tool_use_id, context):
        current = self.cli
        steer = (
            {} if current is None else await current._steer_hook(input_data, tool_use_id, context)
        )
        return steer

    def on_stderr(self, line):
        forward_to = self.cli
        if forward_to is not None:
            forward_to._on_stderr(line)


def _gated(cli) -> bool:
    return bool(cli.allowed_tools or getattr(cli, 'team_gate', None) or cli.max_wall_s)


# Checked in order; the first one that holds names why the turn stays cold.
_COLD_RULES = (
    ('pool_off', lambda cli: warm_pool.budget_mb() <= 0),
    ('engine_not_sdk', lambda cli: type(cli).__name__ != 'ClaudeSDK'),
    ('trial_profile', lambda cli: getattr(cli, 'trial_profile', None) is not None),
    ('gated_engine', _gated),
    ('not_owner_chat', lambda cli: not str(cli.tag or '').startswith('chat:')),
)


def ineligible_reason(cli) -> str:
    """The reason this engine must take the cold path, or an empty string when it may run warm.

    Eligible means: the owner's dashboard chat on the SDK engine, with no tool allowlist (a background lane has
    one) and no trial profile."""
    for reason, applies in _COLD_RULES:
        if applies(cli):
            return reason
    return ''


def eligible(cli) -> bool:
    return ineligible_reason(cli) == ''


def _file_stamp(path) -> str:
    """'<size>:<mtime_ns>' of a file, or '-' if it cannot be stat'ed."""
    with contextlib.suppress(OSError):
        st = os.stat(path)
        return f'{st.st_size}:{st.st_mtime_ns}'
    return '-'


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _skills_stamp(root: str) -> str:
    """One digest for all SKILL.md files under the mirrored skills folder. An edit changes the file's stamp but
    not the folder's, hence the walk."""
    stamps = [_file_stamp(root)]
    with contextlib.suppress(OSError):
        for child in sorted(os.scandir(root), key=lambda item: item.name):
            if child.is_dir():
                skill_file = os.path.join(child.path, 'SKILL.md')
                stamps.append(child.name + '=' + _file_stamp(skill_file))
    return _sha_text('|'.join(stamps))


def _hash_parts(parts: dict) -> str:
    encoded = json.dumps(parts, default=str, ensure_ascii=False, sort_keys=True)
    return _sha_text(encoded)


def fingerprint(cli, opts) -> str:
    """One digest over everything that decides whether a parked process still suits this turn (the resumed
    session is part of it)."""
    return _hash_parts(fingerprint_parts(cli, opts))


def changed_parts(old: dict, new: dict) -> list:
    """Names of the fingerprint parts that differ, logged once when a parked process is passed over."""
    return sorted(name for name in {*old, *new} if old.get(name) != new.get(name))


def new_thread_parts(parts: dict) -> dict:
    """Parts of the same process started ahead on a fresh thread: nothing is resumed. As with a resumed process
    the prompt text is left out, since a parked process always keeps the prompt it started with."""
    return {**parts, 'resume': '', 'new_thread_prompt': ''}


def fingerprint_parts(cli, opts, own_prompt: bool = False) -> dict:
    """`own_prompt` marks a turn that starts a thread and puts its per-turn context into the SYSTEM prompt
    (block prompts have nowhere else for it, see main._with_turn_context). No process started ahead carried that
    context, so for this one turn the prompt text joins the fingerprint and nothing parked can match."""
    snapshot = _base_parts(cli, opts)
    if own_prompt and not snapshot['resume']:
        turn_prompt = getattr(opts, 'system_prompt', None)
        turn_prompt = turn_prompt if isinstance(turn_prompt, str) else ''
        base_prompt = str(getattr(cli, 'system_prompt', '') or '')
        snapshot['new_thread_prompt'] = _sha_text(base_prompt + '\x00' + turn_prompt)
    return snapshot


def _strip_turn_header(conf: dict, header_name: str) -> dict:
    trimmed = dict(conf)
    sent = trimmed.get('headers')
    if isinstance(sent, dict):
        trimmed['headers'] = {k: v for k, v in sent.items() if k != header_name}
    return trimmed


def _server_shapes(raw):
    """MCP servers reduced to what matters for reuse: in-process ones by type, remote ones without the
    per-turn header."""
    if not isinstance(raw, dict):
        return str(raw)
    import turn_context

    reduced = {}
    for server_name, conf in raw.items():
        if isinstance(conf, dict):
            is_sdk = conf.get('type') == 'sdk'
            reduced[server_name] = (
                'sdk' if is_sdk else _strip_turn_header(conf, turn_context.HEADER)
            )
    return reduced


def _plugin_signature(engine) -> str:
    with contextlib.suppress(Exception):
        import plugins_host

        return repr(plugins_host._signature(engine.naota_vault, scope_vault=False))
    return ''


def _auth_digest(env: dict) -> str:
    auth_vars = [(k, v) for k, v in env.items() if k.startswith(('ANTHROPIC_', 'CLAUDE_'))]
    auth_vars.sort()
    return hashlib.sha256(json.dumps(auth_vars).encode()).hexdigest()


def _prompt_kind(option_prompt) -> str:
    if not isinstance(option_prompt, dict):
        return 'raw' if option_prompt else ''
    return option_prompt.get('type')


def _option_list(opts, name: str) -> list:
    return list(getattr(opts, name, None) or [])


def _startup_files(cwd: str, config_dir: str) -> dict:
    """Stamps of the files Claude Code reads only when it starts: changing one (a new skill, an edited
    CLAUDE.md) needs a new process.

    The credentials file is left out on purpose. Claude Code rewrites it on each run, so its stamp would differ
    every turn and nothing could be reused; NAOTA's sign-in and sign-out routes drop the Claude slots instead
    (warm_pool.drop_kind in main's /claude/login* and /claude/logout)."""

    def under_cwd(*segments):
        return _file_stamp(os.path.join(cwd, *segments))

    return dict(
        claude_md=under_cwd('CLAUDE.md'),
        mcp_json=under_cwd('.mcp.json'),
        skills=_skills_stamp(os.path.join(cwd, '.claude', 'skills')),
        project_settings=[
            under_cwd('.claude', 'settings.json'),
            under_cwd('.claude', 'settings.local.json'),
        ],
        user_settings=_file_stamp(os.path.join(config_dir, 'settings.json')),
    )


def _base_parts(engine, options) -> dict:
    def opt(name, fallback=None):
        return getattr(options, name, fallback)

    env = opt('env') or {}
    cwd = str(opt('cwd', '') or '')
    binary = opt('cli_path') or ''
    config_dir = (
        env.get('CLAUDE_CONFIG_DIR')
        or os.environ.get('CLAUDE_CONFIG_DIR')
        or os.path.expanduser('~/.claude')
    )
    # Start-up flags count too (Claude in Chrome adds `--chrome`), except the prompt file, whose path is new on
    # every turn and is ignored like the prompt text.
    start_flags = {
        k: v for k, v in (opt('extra_args') or {}).items() if k != 'append-system-prompt-file'
    }
    snapshot = {
        'resume': str(opt('resume') or ''),
        'new_thread_prompt': '',  # filled by fingerprint_parts(own_prompt=True)
        'cli': [str(binary), _file_stamp(binary) if binary else ''],
        'cli_flags': start_flags,
        'cwd': cwd,
        'model': opt('model'),
        'effort': opt('effort'),
        'permission_mode': opt('permission_mode'),
        'settings': str(opt('settings')),
        'setting_sources': _option_list(options, 'setting_sources'),
        'disallowed_tools': _option_list(options, 'disallowed_tools'),
        'strict_mcp': bool(opt('strict_mcp_config', False)),
        'stream_flags': [
            bool(opt('include_partial_messages', False)),
            bool(opt('include_hook_events', False)),
        ],
        'hooks': bool(opt('hooks')),
        'system_prompt_type': _prompt_kind(opt('system_prompt')),
        'mcp_servers': _server_shapes(opt('mcp_servers')),
        'plugins': _plugin_signature(engine),
        'auth_env': _auth_digest(env),
        'mode': engine.naota_mode,
        'vault': str(engine.naota_vault or ''),
    }
    snapshot.update(_startup_files(cwd, config_dir))
    return snapshot


def _warm_options(engine, options, handle: ClaudeHandle):
    """Point the engine's own options at the slot: the hub header carries the lane key, hooks and stderr go
    through the handle."""
    import turn_context

    servers = getattr(options, 'mcp_servers', None)
    hub = servers.get('naota') if isinstance(servers, dict) else None
    if isinstance(hub, dict) and isinstance(hub.get('headers'), dict):
        lane_headers = dict(hub['headers'])
        lane_headers[turn_context.HEADER] = handle.lane.key
        options.mcp_servers = {**servers, 'naota': {**hub, 'headers': lane_headers}}
    if getattr(options, 'hooks', None):
        from claude_agent_sdk import HookMatcher

        wanted = ('PostToolUse', 'PostToolUseFailure')
        rerouted = {}
        for hook_event in options.hooks:
            if hook_event in wanted:
                rerouted[hook_event] = [HookMatcher(matcher=None, hooks=[handle.steer_hook])]
        options.hooks = rerouted if rerouted else None
    if getattr(options, 'stderr', None) is not None:
        options.stderr = handle.on_stderr
    return options


async def _open(options, handle: ClaudeHandle):
    from claude_agent_sdk import ClaudeSDKClient

    handle.client = sdk_client = ClaudeSDKClient(options=options)
    # connect() starts the SDK's reader task, and every later hook or in-process tool task inherits the
    # creator's context. Starting it from the lane's context binds them all to the lane. Going through
    # Context.run instead of create_task(context=...) keeps Python 3.10 working.
    lane_ctx = handle.lane.context()
    await lane_ctx.run(asyncio.get_running_loop().create_task, sdk_client.connect())
    return handle


def _with_prompt_file(engine, options, sysprompt_text):
    """Rewrite the turn's prompt file (deleted by now) into a copy of the options. Returns (options, path)."""
    flags = dict(getattr(options, 'extra_args', None) or {})
    if sysprompt_text is None or 'append-system-prompt-file' not in flags:
        return options, None
    written = engine._write_sysprompt_file(sysprompt_text)
    flags['append-system-prompt-file'] = written
    options.extra_args = flags
    return options, written


def _reopener(engine, base_options, sysprompt_text: Optional[str], parts: Optional[dict] = None):
    """Factory for a coroutine that later restarts this very process (prewarm) on the session it ended with.

    The prompt file is recreated for start-up and deleted once the process is up. `parts` travels on the new
    handle so a later miss can name what changed."""
    import copy

    async def reopen() -> ClaudeHandle:
        options, temp_prompt = _with_prompt_file(engine, copy.copy(base_options), sysprompt_text)
        fresh = _blank_handle()
        fresh.engine = engine
        fresh.parts = parts
        options = _warm_options(engine, options, fresh)
        try:
            return await _open(options, fresh)
        except BaseException:
            await fresh.close()
            raise
        finally:
            if temp_prompt:
                with contextlib.suppress(OSError):
                    os.unlink(temp_prompt)
            fresh.engine = None

    return reopen


def _blank_handle() -> ClaudeHandle:
    """A handle with its own lane and no client yet; _open fills the client in."""
    return ClaudeHandle(None, turn_lane.Lane())


class _WarmStartFailed(Exception):
    """Raised when the parked process refused the message before the turn started; the caller retries cold."""


def _install_mark(cli, env_mark) -> None:
    plain_options = getattr(cli, '_naota_bg_base', None) or cli._options

    def options_with_mark():
        built = plain_options()
        with contextlib.suppress(Exception):  # options with no env: nothing to mark
            built.env = {**(getattr(built, 'env', None) or {}), **cli._naota_bg_env}
        return built

    cli._naota_bg_base = plain_options
    cli._naota_bg_env = env_mark
    cli._options = options_with_mark


def mark_background(cli, mark) -> None:
    """Start this engine's `claude` with tien_trinh_nen's environment mark and note the mark for the turn's tag,
    so a command still running when the turn ends (`nohup ffmpeg ... &`, a live background task) is adopted
    and reported back to the chat when it is done.

    `_options` is wrapped, not edited, because claude_sdk_engine.py is pinned. Repeated calls are safe, which
    matters for a Telegram engine that outlives its turns."""
    try:
        import tien_trinh_nen

        env_mark = tien_trinh_nen.env_mark(mark)
        if env_mark:
            tien_trinh_nen.note_mark(getattr(cli, 'tag', ''), mark)
            if getattr(cli, '_naota_bg_env', None) != env_mark:
                _install_mark(cli, env_mark)
    except Exception as exc:  # noqa: BLE001 - the mark is optional and must never fail a turn
        _log(f'[claude warm] background mark: {type(exc).__name__}: {exc}')


# A turn may end with Claude Code background tasks still going (the wait hit its cap, or the follow-up started
# more). Closing the process then would kill the very job the owner is waiting on, so the process leaves the pool
# but stays open until those tasks end (tien_trinh_nen adopts and reports them), and only then closes.
LINGER_MAX_S = 6 * 3600
_lingering_tasks: set = set()


async def _drain_until_done(handle, completion, cap: float) -> None:
    clock = asyncio.get_running_loop()
    give_up_at = clock.time() + cap
    stream = handle.client.receive_messages().__aiter__()
    while completion.tasks:
        budget = give_up_at - clock.time()
        if budget <= 0:
            _log('[claude warm] background tasks still running at the linger cap, closing')
            return
        try:
            incoming = await asyncio.wait_for(stream.__anext__(), timeout=budget)
        except (StopAsyncIteration, asyncio.TimeoutError):
            return
        completion.observe(incoming, 0, clock.time())


def _linger(handle: 'ClaudeHandle', completion, cap: float = LINGER_MAX_S) -> None:
    async def keep_open():
        try:
            await _drain_until_done(handle, completion, cap)
        except Exception as exc:  # noqa: BLE001
            _log(f'[claude warm] linger: {type(exc).__name__}: {exc}')
        finally:
            await handle.close()

    try:
        job = asyncio.get_running_loop().create_task(keep_open())
    except RuntimeError:
        return
    _lingering_tasks.add(job)
    job.add_done_callback(_lingering_tasks.discard)


# A lost thread does not always come back as a ResultMessage. Claude Code 2.1.31x prints "No conversation found
# with session ID" and exits with status 1 at once, so the SDK raises (ProcessError "exit code 1 ... Check stderr
# output for details" on some builds, ResultError on others) before claude_sdk_engine.map_message can look at it,
# and the chat showed that raw error instead of moving to a new thread. Every switch to another Claude account
# triggers it, because the thread is stored in the first account's config folder (seen on 2.1.319). The check is
# done here since claude_sdk_engine.py may not change.
_LOST_THREAD_TEXT = 'no conversation found with session id'


def resume_lost(text: str, stderr_lines=()) -> bool:
    with contextlib.suppress(Exception):
        stderr_text = ' '.join(map(str, stderr_lines or ()))
        return _LOST_THREAD_TEXT in f'{text or ""} {stderr_text}'.lower()
    return False


def resume_lost_event() -> dict:
    """The event map_message produces for a lost thread, so the caller seeds a new thread from saved history."""
    import localefmt

    message = localefmt.chu(
        'Phiên Claude cũ không còn trên máy (mạch hội thoại phía Claude Code đã mất). Naota mở mạch mới và '
        'mồi lại từ lịch sử đã lưu.',
        'The old Claude session is no longer on this machine (Claude Code lost the conversation thread). '
        'Naota opens a new thread and primes it from the saved history.',
    )
    return dict(type='error', resume_failed=True, content=message)


def _is_lost_thread(cli, event: dict) -> bool:
    plain_error = event.get('type') == 'error' and not event.get('resume_failed')
    return plain_error and resume_lost(event.get('content'), getattr(cli, '_stderr_tail', ()))


async def cold_query(cli, prompt) -> AsyncIterator[dict]:
    """Plain `cli.query`, with two corrections: a lost thread reported through an exit code turns into the
    `resume_failed` event, and a full thread is not marked for a rerun once a tool has run
    (claude_thread_full.after_tools)."""
    import claude_thread_full

    had_session = bool(getattr(cli, 'session_id', None))
    any_tool = False
    async for event in cli.query(prompt):
        any_tool = any_tool or event.get('type') == 'tool_call'
        if had_session and _is_lost_thread(cli, event):
            cli.session_id = None
            event = resume_lost_event()
        yield claude_thread_full.after_tools(event, any_tool)


def _cold_reason_for(cli, key: str) -> str:
    if not key:
        return 'no_key'
    why = ineligible_reason(cli)
    if why:
        return why
    return '' if cli.is_available() else 'engine_unavailable'


async def query(cli, prompt, key: str) -> AsyncIterator[dict]:
    """A whole chat turn: on the conversation's parked `claude` if a matching one exists, cold otherwise, and the
    process is parked afterwards if the pool has room. Yields what `ClaudeSDK.query` yields."""
    import tien_trinh_nen

    mark_background(cli, tien_trinh_nen.mark_for(getattr(cli, 'tag', '')) or key)
    cold_because = _cold_reason_for(cli, key)
    if cold_because:
        yield {'type': 'warm', 'warm': False, 'cold': cold_because}
        async for event in cold_query(cli, prompt):
            yield event
        return
    attempt = _query(cli, prompt, key, allow_warm=True)
    try:
        async for event in attempt:
            yield event
    except _WarmStartFailed as exc:
        _log(
            f'[claude warm] the warm process failed before the turn started ({exc}), running it cold'
        )
        async for event in _query(cli, prompt, key, allow_warm=False):
            yield event


def _warm_event(warm: bool, why: dict, opened_ahead: bool = False) -> dict:
    """The status sent once the message has gone out: warm, or cold with its reason. `opened_ahead` marks a new
    thread served by the process that prepare_new_thread started for it."""
    if warm:
        return {'type': 'warm', 'warm': True, **({'opened_ahead': True} if opened_ahead else {})}
    cold = why.get('cold') or 'unknown'
    status = {'type': 'warm', 'warm': False, 'cold': cold}
    changed = why.get('cold_parts')
    if changed and cold in ('config_changed', 'new_thread'):
        status['cold_parts'] = list(changed)[:12]
    return status


def _fresh_thread_plan(engine, options, snapshot: dict, sysprompt_text):
    """(parts, recipe) able to restart this exact setup on a new thread. Starts nothing by itself."""
    import copy

    without_resume = copy.copy(options)
    without_resume.resume = None
    thread_parts = new_thread_parts(snapshot)
    return thread_parts, _reopener(engine, without_resume, sysprompt_text, thread_parts)


def _head_start_disabled() -> bool:
    raw = os.environ.get('NAOTA_WARM_NEW_THREAD', '1')
    return raw.strip().lower() in {'0', 'false', 'off', 'no'}


def _swap_in_new_thread(key: str) -> bool:
    parked = warm_pool.POOL.peek(key)
    idle = parked is not None and not parked.busy
    plan = getattr(parked.handle, 'new_thread', None) if idle else None
    if plan and parked.kind == 'claude':
        thread_parts, recipe = plan
        return warm_pool.POOL.swap_recipe(key, 'claude', _hash_parts(thread_parts), recipe)
    return False


async def prepare_new_thread(key: str) -> bool:
    """Run when the next turn of this conversation will start a new thread (decided in main, through
    compaction.next_turn_rotates). The parked process resumes the old thread and cannot serve that turn, so it is
    swapped for one started ahead on a new thread, inside the same slot and after the old one is closed: no extra
    memory. True when the swap was queued.

    In two weeks of real traffic this one cause made 38% of Claude turns cold.

    The replacement starts with the system prompt of the turn that just finished, not the one it will serve.
    Warm turns already behave that way (prompt text is not fingerprinted), and demanding the same text would
    defeat the point: in those two weeks the prompt changed between turns on 70% of rotations.
    Set NAOTA_WARM_NEW_THREAD=0 to switch the head start off."""
    if _head_start_disabled():
        return False
    try:
        return _swap_in_new_thread(key)
    except Exception as exc:  # noqa: BLE001 - losing the head start only costs the seconds it saves
        _log(f'[claude warm] prepare new thread: {type(exc).__name__}: {exc}')
        return False


def _options_with_fingerprint(engine, own_prompt: bool = False):
    built = engine._options()
    snapshot = fingerprint_parts(engine, built, own_prompt)
    return built, _hash_parts(snapshot), snapshot


async def _as_stream(blocks):
    """Content blocks wrapped as a stream of one user message, the form the SDK takes them in."""
    message = {'role': 'user', 'content': blocks}
    yield {'type': 'user', 'message': message, 'parent_tool_use_id': None}


# Watchdog notices per timed-out wait: (Vietnamese, English), each formatted with the limit in whole seconds.
_STALL_TEXT = {
    'tool': (
        'Tool chạy quá {s}s chưa xong - đã dừng để tránh treo server. '
        '(tăng NAOTA_CLAUDE_TOOL_TIMEOUT nếu tác vụ thật sự dài hơn, đặt 0 để bỏ hẳn trần)',
        'A tool ran over {s}s without finishing - stopped to avoid hanging the server. '
        '(raise NAOTA_CLAUDE_TOOL_TIMEOUT if the job really takes longer, set 0 to remove the limit)',
    ),
    'first': (
        'Claude chưa trả lời gì sau {s}s - đã dừng để tránh treo server. Hay gặp khi '
        'hội thoại đã rất dài: lượt đầu phải nạp lại toàn bộ ngữ cảnh nên lâu. Mở hội thoại mới '
        'thường hết ngay. (NAOTA_CLAUDE_FIRST_TIMEOUT=0 để bỏ hẳn trần này)',
        'Claude had not answered after {s}s - stopped to avoid hanging the server. '
        'Common when the conversation is very long: the first turn must reload the whole context, '
        'which is slow. A new conversation usually fixes it. '
        '(NAOTA_CLAUDE_FIRST_TIMEOUT=0 removes this limit)',
    ),
    'silent': (
        'Claude đang trả lời rồi im {s}s - đã dừng để tránh treo server. '
        '(NAOTA_CLAUDE_IDLE_TIMEOUT=0 để bỏ hẳn trần này)',
        'Claude went silent for {s}s mid-answer - stopped to avoid hanging the server. '
        '(NAOTA_CLAUDE_IDLE_TIMEOUT=0 removes this limit)',
    ),
}


def _earliest(current, candidate):
    """Pick the (timeout, reason) pair that fires first; a None timeout means no limit."""
    if current[0] is None or candidate[0] < current[0]:
        return candidate
    return current


class _Turn:
    """What one turn on the warm lane keeps track of while it runs."""

    def __init__(self, limits: dict):
        self.limits = limits
        self.tools_running = 0
        self.ran_tool = False
        self.heard = False
        # Set when another process consumed the refresh token; only a new process rereads the file.
        self.auth_race = False
        # The ResultMessage arrived, so the client is in a known state and may be parked.
        self.clean = False
        # Background tasks of Claude Code were still running at the end: keep the process for them.
        self.linger = False

    def _watchdog(self):
        phase = 'silent' if self.heard else 'first'
        if self.tools_running > 0:
            phase = 'tool'
        return self.limits[phase], phase

    def next_wait(self, completion, background, loop):
        """The (timeout seconds or None, reason) to use for the next read from the client."""
        pick = self._watchdog()
        if completion.deadline is not None:
            pick = _earliest(pick, (max(0.0, completion.deadline - loop.time()), 'result'))
        bg_due = background.due(completion, loop.time())
        if bg_due is not None:
            pick = _earliest(pick, bg_due)
        return pick

    def stall_error(self, reason: str) -> str:
        import localefmt

        limit_s = int(self.limits[reason])
        vi_text, en_text = (template.format(s=limit_s) for template in _STALL_TEXT[reason])
        return localefmt.chu(vi_text, en_text)

    def finish(self, engine, result, completion) -> None:
        """Called at the ResultMessage. Parking is allowed only from a known state: a successful result with
        nothing left running in the background."""
        ok = not getattr(result, 'is_error', False)
        self.linger = ok and bool(completion.tasks)
        self.clean = all(
            (
                ok,
                bool(engine.session_id),
                not self.auth_race,
                not completion.tasks,
                not completion.untracked_work,
            )
        )

    def note_event(self, engine, event: dict) -> None:
        if event.get('auth_refresh_race') or event.get('dua_token'):
            self.auth_race = True
        kind = event['type']
        if kind == 'tool_result':
            self.tools_running = max(0, self.tools_running - 1)
        elif kind == 'tool_call':
            self.ran_tool = True
            self.tools_running += 1
        elif event.get('resume_failed'):
            engine.session_id = None


def _adopt_session(engine, session_id) -> None:
    if engine.naota_vault and session_id != engine.session_id:
        with contextlib.suppress(Exception):
            import session_brain

            session_brain.record(session_id, engine.naota_vault)
    engine.session_id = session_id


def _claim_slot(engine, key: str, digest: str, parts: dict, allow_warm: bool):
    """The conversation's parked process if it fits. Returns (slot or None, notes on why it ran cold)."""
    if not allow_warm:
        return None, {'cold': 'warm_start_failed'}
    notes = {}
    parked = warm_pool.POOL.peek(key)
    stale = parked is not None and parked.fingerprint != digest
    if stale and getattr(parked.handle, 'parts', None):
        notes['cold_parts'] = changed_parts(parked.handle.parts, parts)
        if engine.session_id:
            what = ', '.join(notes['cold_parts'])
            _log(f'[claude warm] {key[:12]}: config changed ({what}), opening a new process')
    # With no session (new or rotated thread) only a process that prepare_new_thread started for exactly this
    # setup can match; anything else runs cold as before.
    taken = warm_pool.POOL.take(key, 'claude', digest, notes)
    if taken is None or taken.handle.quiet():
        return taken, notes
    warm_pool.POOL.release(taken, keep=False)
    notes['cold'] = 'leftover_output'
    return None, notes


def _explain_new_thread(engine, miss: dict) -> None:
    """Relabel a sessionless miss as "new_thread" when that is what it is: nothing was parked, or the parked
    process resumes the thread this turn is leaving."""
    if engine.session_id:
        return
    label = miss.get('cold')
    resumed_old = label == 'config_changed' and 'resume' in miss.get('cold_parts', ())
    if resumed_old or label == 'not_held':
        miss['cold'] = 'new_thread'


async def _wait_token_queue() -> None:
    with contextlib.suppress(Exception):
        import claude_token_gate

        position = await claude_token_gate.xep_hang()
        if position:
            _log(f'[claude token] xếp hàng làm mới: {position}')


def _init_timeout_diagnosis(engine, exc, started: float):
    if 'Control request timeout: initialize' not in str(exc):
        return None
    found = engine._startup_diagnosis(started)
    elapsed = time.time() - started
    _log(f'[claude init timeout] tag={engine.tag} sau={elapsed:.0f}s chan_doan={found}')
    return found


_STREAM_END = object()


async def _read_next(replies, timeout):
    """The next reply within `timeout` seconds, or _STREAM_END when the stream is over. A timeout raises."""
    with contextlib.suppress(StopAsyncIteration):
        return await asyncio.wait_for(replies.__anext__(), timeout=timeout)
    return _STREAM_END


async def _timeout_event(reason: str, ctx, result_limit) -> dict:
    """The last event of a turn whose wait ran out, for every reason except the background nudge."""
    engine, client, turn, completion, background = ctx
    if reason == 'result':
        _log(
            f'[claude completion] tag={engine.tag} session={engine.session_id} '
            f'end_turn without result after {result_limit}s'
        )
        return dict(
            type='final',
            content=completion.text,
            session_id=engine.session_id,
            completion_recovered=True,
        )
    if reason == 'bg':
        return {'type': 'text', 'content': background.gave_up_text()}
    notice = turn.stall_error(reason)
    with contextlib.suppress(Exception):
        await client.interrupt()
    return {'type': 'error', 'content': notice}


async def _query(engine, prompt, key: str, allow_warm: bool) -> AsyncIterator[dict]:
    import claude_bg_wait
    import claude_sdk_engine as eng
    import claude_thread_full
    from claude_agent_sdk import ResultMessage

    turn = _Turn(
        {
            'silent': eng.tran_watchdog('NAOTA_CLAUDE_IDLE_TIMEOUT', '0'),
            'tool': eng.tran_watchdog('NAOTA_CLAUDE_TOOL_TIMEOUT', '0'),
            'first': eng.tran_watchdog('NAOTA_CLAUDE_FIRST_TIMEOUT', '0'),
        }
    )
    result_limit = eng.tran_watchdog('NAOTA_CLAUDE_RESULT_TIMEOUT', '30')
    engine._sweep_stale_tmp()
    startup_limit = eng.ap_tran_khoi_dong()
    engine._stderr_tail.clear()
    ev_loop = asyncio.get_running_loop()
    # Done in a worker thread: _options loads plugins and writes the prompt file, and fingerprinting stats files.
    own_prompt = not (engine.session_id or isinstance(prompt, str))
    options, digest, parts = await asyncio.to_thread(_options_with_fingerprint, engine, own_prompt)
    pooled, miss = _claim_slot(engine, key, digest, parts, allow_warm)
    _explain_new_thread(engine, miss)

    handle: Optional[ClaudeHandle] = pooled.handle if pooled is not None else None
    if pooled is not None:
        engine._cleanup_tmp()  # the process is up already; this turn's prompt file is not used
    completion = eng._CompletionWatch(
        result_limit if getattr(options, 'include_hook_events', False) else None
    )
    began = time.time()
    sysprompt_text = engine.system_prompt if not engine.system_prompt_raw else None
    try:
        await _wait_token_queue()
        must_open = handle is None
        if must_open:
            handle = _blank_handle()
        handle.attach_turn(engine)
        if must_open:
            await _open(_warm_options(engine, options, handle), handle)
        client = handle.client
        with eng._LOCK:
            eng._ACTIVE[client] = (engine.tag, ev_loop)
        outgoing = _as_stream(prompt) if isinstance(prompt, list) else prompt
        try:
            await client.query(outgoing)
        except Exception as exc:
            if pooled is not None:
                raise _WarmStartFailed(f'{type(exc).__name__}: {exc}')
            raise
        reused = pooled is not None
        yield _warm_event(reused, miss, opened_ahead=reused and not engine.session_id)

        background = claude_bg_wait.BackgroundWait(claude_bg_wait.bg_wait_cap())
        replies = client.receive_response().__aiter__()
        turn_open = True
        while turn_open:
            timeout, reason = turn.next_wait(completion, background, ev_loop)
            try:
                message = await _read_next(replies, timeout)
            except asyncio.TimeoutError:
                if reason == 'bg_nudge':
                    background.nudge()
                    await client.query(claude_bg_wait.BG_NUDGE)
                    replies = client.receive_response().__aiter__()
                    continue
                ctx = (engine, client, turn, completion, background)
                yield await _timeout_event(reason, ctx, result_limit)
                if reason == 'bg':
                    turn.linger = bool(completion.tasks)
                break
            if message is _STREAM_END:
                break

            turn.heard = True
            if background.observe(message):
                yield {'type': 'text', 'content': '\n\n'}
            mapped, new_session = eng.map_message(message)
            if new_session:
                _adopt_session(engine, new_session)
            for item in mapped:
                turn.note_event(engine, item)
                yield background.merge(claude_thread_full.after_tools(item, turn.ran_tool))
            completion.observe(message, turn.tools_running, ev_loop.time())
            if isinstance(message, ResultMessage):
                if background.keep_going(message, completion, ev_loop.time()):
                    replies = client.receive_response().__aiter__()
                else:
                    turn.finish(engine, message, completion)
                    turn_open = False
    except _WarmStartFailed:
        turn.clean = turn.linger = False
        raise
    except Exception as exc:
        turn.clean = turn.linger = False
        if engine.session_id and resume_lost(str(exc), engine._stderr_tail):
            # This account's folder does not hold the thread: start a new one from history.
            engine.session_id = None
            yield resume_lost_event()
            return
        diagnosis = _init_timeout_diagnosis(engine, exc, began)
        # From 12/11/2026 a bare exit code is replaced by the reason `claude` printed.
        import claude_exit_reason

        failure = {'type': 'error', 'content': eng.loi_de_hieu(exc, startup_limit, diagnosis)}
        yield claude_exit_reason.rewrite(failure, engine._stderr_tail)
    finally:
        if handle is not None:
            await _settle(
                engine, options, key, pooled, handle, turn, completion, sysprompt_text, eng
            )
        engine._cleanup_tmp()


async def _park(engine, options, key, pooled, handle: ClaudeHandle, sysprompt_text) -> None:
    """A clean turn: record the state it ended in and return the process to the pool."""
    options.resume = engine.session_id
    snapshot = await asyncio.to_thread(fingerprint_parts, engine, options)
    fp_now = _hash_parts(snapshot)
    handle.parts = snapshot
    handle.new_thread = _fresh_thread_plan(engine, options, snapshot, sysprompt_text)
    # A later prewarm resumes the session this turn finished on.
    restart = _reopener(engine, options, sysprompt_text, snapshot)
    if pooled is not None:
        pooled.recipe = restart
        warm_pool.POOL.release(pooled, fingerprint=fp_now)
        return
    new_slot = warm_pool.POOL.admit(key, 'claude', fp_now, handle, recipe=restart)
    if new_slot is None:  # no room in the pool
        await handle.close()
        return
    warm_pool.POOL.release(new_slot)


async def _settle(
    engine, options, key, pooled, handle: ClaudeHandle, turn, completion, sysprompt_text, eng
):
    """After the turn: park the process, keep it for its background tasks, or shut it."""
    if handle.client is not None:
        with eng._LOCK:
            eng._ACTIVE.pop(handle.client, None)
    handle.detach_turn()
    if turn.clean:
        await _park(engine, options, key, pooled, handle, sysprompt_text)
    elif turn.linger and handle.alive():
        if pooled is not None:
            warm_pool.POOL.detach(pooled)
        _linger(handle, completion)
    elif pooled is None:
        await handle.close()
    else:
        warm_pool.POOL.release(pooled, keep=False)
