"""Claude Code chat turns served by a `claude` process that stays alive between turns.

Spec: toc-do-luot-chat-spec. `ClaudeSDK.query` builds a fresh ClaudeSDKClient per turn and tears it down at the end, so
every turn waits for the CLI to boot and for each MCP server to reconnect before the model even starts. Here the same
turn runs on a client parked in warm_pool; the next turn of that conversation only has to send its message.

This lives in its own module because claude_sdk_engine.py must stay byte for byte the qualified source (its hash is
checked in tests/python/test_plan_limits.py). The turn loop below mirrors `ClaudeSDK.query` and calls the engine's
helpers through the module (`eng.map_message`), so the plan_limits wrapper around it still sees rate-limit events.

Unchanged from a cold turn: the options (the engine's own `_options` builds them), the watchdogs, the events yielded.
Different on a warm client:
- the hub turn header carries the slot's lane key (turn_lane.Lane), re-pointed at whichever turn is running;
- the client connects inside the lane's context, so hooks and in-process plugin tools (tasks the SDK spawns at connect
  time) belong to the running turn rather than to the first one;
- the steer hook and the stderr callback are routed through the handle to the engine of the running turn.
The system prompt stays out of the fingerprint: when Claude Code resumes a session it keeps the system prompt of that
session's first turn (measured), so reusing a process changes nothing the model sees.

`query(cli, prompt, key)` drops back to `cli.query(prompt)` for any turn that does not qualify.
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
    """A system message that may trail a finished turn (anything but a background task's news)."""
    if not isinstance(message, dict) or message.get('type') != 'system':
        return False
    return not str(message.get('subtype') or '').startswith('task_')


class ClaudeHandle(warm_pool.Handle):
    kind = 'claude'

    def __init__(self, client, lane):
        self.client = client
        self.lane = lane
        # Engine of the turn being served right now; hooks and stderr are forwarded to it.
        self.cli = None
        # Fingerprint parts recorded at the last release, to say what changed when a turn misses.
        self.parts = None
        # (parts, recipe) for reopening this very process on a NEW thread; see prepare_new_thread.
        self.new_thread = None
        self.dead = False

    def alive(self) -> bool:
        if self.dead:
            return False
        try:
            process = self.client._transport._process
            if process is None or process.returncode is not None:
                return False
            session = self.client._query
            reader = getattr(session, '_read_task', None)
            if getattr(session, '_closed', False):
                return False
            return reader is None or not reader.done()
        except Exception:  # noqa: BLE001 - the SDK lacks those fields: rely on our own flag
            return True

    def quiet(self) -> bool:
        """True when the previous turn left nothing unread behind.

        The client reads ONE message stream, so whatever the CLI wrote after the last result (news from a background
        task, a turn it began on its own) would be taken as part of the next turn. Plain end-of-turn system notes are
        drained here; anything else means the process is in an unknown state and must not be reused."""
        try:
            import anyio

            stream = self.client._query._message_receive
        except Exception:  # noqa: BLE001
            return True
        while True:
            try:
                pending = stream.receive_nowait()
            except anyio.WouldBlock:
                return True
            except Exception:  # noqa: BLE001 - closed or broken stream: not reusable
                return False
            if not _end_of_turn_note(pending):
                return False

    async def close(self) -> None:
        self.dead = True
        try:
            await self.client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        if self.lane is not None:
            self.lane.close()

    async def steer_hook(self, input_data, tool_use_id, context):
        engine = self.cli
        if engine is None:
            return {}
        return await engine._steer_hook(input_data, tool_use_id, context)

    def on_stderr(self, line):
        engine = self.cli
        if engine is not None:
            engine._on_stderr(line)


def ineligible_reason(cli) -> str:
    """Why this engine must run cold, or "" when a warm process is allowed.

    Only the owner's dashboard chat engine qualifies: the SDK engine, without a tool allowlist (that marks a
    background lane) and without a trial profile."""
    if warm_pool.budget_mb() <= 0:
        return 'pool_off'
    if type(cli).__name__ != 'ClaudeSDK':
        return 'engine_not_sdk'
    if getattr(cli, 'trial_profile', None) is not None:
        return 'trial_profile'
    gated = cli.allowed_tools or getattr(cli, 'team_gate', None) or cli.max_wall_s
    if gated:
        return 'gated_engine'
    if str(cli.tag or '').startswith('chat:'):
        return ''
    return 'not_owner_chat'


def eligible(cli) -> bool:
    return not ineligible_reason(cli)


def _file_stamp(path) -> str:
    """Size and mtime of a file, "-" when it cannot be read."""
    try:
        info = os.stat(path)
    except OSError:
        return '-'
    return f'{info.st_size}:{info.st_mtime_ns}'


def _skills_stamp(root: str) -> str:
    """Digest over every SKILL.md in the mirrored skills folder. Editing a skill touches its file, not the folder,
    so the folder's own stamp is not enough."""
    pieces = [_file_stamp(root)]
    try:
        entries = sorted(os.scandir(root), key=lambda entry: entry.name)
        for entry in entries:
            if entry.is_dir():
                pieces.append(f'{entry.name}={_file_stamp(os.path.join(entry.path, "SKILL.md"))}')
    except OSError:
        pass
    return _sha_text('|'.join(pieces))


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def fingerprint(cli, opts) -> str:
    """Digest of everything that decides whether a warm process still fits this turn, resumed session included."""
    return _hash_parts(fingerprint_parts(cli, opts))


def _hash_parts(parts: dict) -> str:
    return _sha_text(json.dumps(parts, default=str, ensure_ascii=False, sort_keys=True))


def changed_parts(old: dict, new: dict) -> list:
    """Which fingerprint parts differ; a missed warm process logs these names once."""
    differing = {name for name in set(old) | set(new) if old.get(name) != new.get(name)}
    return sorted(differing)


def new_thread_parts(parts: dict) -> dict:
    """Fingerprint parts for the same process opened ahead on a NEW thread: no session to resume. The prompt text
    stays out, exactly as for a resumed process, because a warm process always keeps its starting prompt."""
    adjusted = dict(parts)
    adjusted.update(resume='', new_thread_prompt='')
    return adjusted


def fingerprint_parts(cli, opts, own_prompt: bool = False) -> dict:
    """With `own_prompt`, this turn opens a thread and carries its per-turn context in the SYSTEM prompt (a prompt
    that is not plain text has no room for it, see main._with_turn_context). A process opened ahead never had that
    context, so for this single turn the prompt text is fingerprinted too and no such process can match."""
    parts = _base_parts(cli, opts)
    if own_prompt and not parts['resume']:
        option_prompt = getattr(opts, 'system_prompt', None)
        if not isinstance(option_prompt, str):
            option_prompt = ''
        engine_prompt = str(getattr(cli, 'system_prompt', '') or '')
        parts['new_thread_prompt'] = _sha_text(f'{engine_prompt}\x00{option_prompt}')
    return parts


def _server_shapes(raw):
    """The MCP server config as it matters for reuse: in-process servers by type only, and the per-turn header
    dropped from every remote server's headers."""
    if not isinstance(raw, dict):
        return str(raw)
    import turn_context

    shapes = {}
    for name, conf in raw.items():
        if not isinstance(conf, dict):
            continue
        if conf.get('type') == 'sdk':
            shapes[name] = 'sdk'
            continue
        copy = dict(conf)
        headers = copy.get('headers')
        if isinstance(headers, dict):
            copy['headers'] = {
                header: value for header, value in headers.items() if header != turn_context.HEADER
            }
        shapes[name] = copy
    return shapes


def _plugin_signature(engine) -> str:
    try:
        import plugins_host

        return repr(plugins_host._signature(engine.naota_vault, scope_vault=False))
    except Exception:  # noqa: BLE001
        return ''


def _auth_digest(env: dict) -> str:
    credentials = sorted(
        (name, value) for name, value in env.items() if name.startswith(('ANTHROPIC_', 'CLAUDE_'))
    )
    return hashlib.sha256(json.dumps(credentials).encode()).hexdigest()


def _prompt_kind(option_prompt) -> str:
    if isinstance(option_prompt, dict):
        return option_prompt.get('type')
    return 'raw' if option_prompt else ''


def _option_list(opts, name: str) -> list:
    return list(getattr(opts, name, None) or [])


def _base_parts(engine, options) -> dict:
    env = getattr(options, 'env', None) or {}
    cli_path = getattr(options, 'cli_path', None) or ''
    cwd = str(getattr(options, 'cwd', '') or '')
    config_dir = (
        env.get('CLAUDE_CONFIG_DIR')
        or os.environ.get('CLAUDE_CONFIG_DIR')
        or os.path.expanduser('~/.claude')
    )

    def in_cwd(*names):
        return _file_stamp(os.path.join(cwd, *names))

    flags = getattr(options, 'extra_args', None) or {}
    parts = {
        'cli': [str(cli_path), _file_stamp(cli_path) if cli_path else ''],
        'cwd': cwd,
        'model': getattr(options, 'model', None),
        'effort': getattr(options, 'effort', None),
        'settings': str(getattr(options, 'settings', None)),
        'permission_mode': getattr(options, 'permission_mode', None),
        'setting_sources': _option_list(options, 'setting_sources'),
        'disallowed_tools': _option_list(options, 'disallowed_tools'),
        'stream_flags': [
            bool(getattr(options, 'include_partial_messages', False)),
            bool(getattr(options, 'include_hook_events', False)),
        ],
        'system_prompt_type': _prompt_kind(getattr(options, 'system_prompt', None)),
        'mcp_servers': _server_shapes(getattr(options, 'mcp_servers', None)),
        'plugins': _plugin_signature(engine),
        'auth_env': _auth_digest(env),
        'mode': engine.naota_mode,
        'vault': str(engine.naota_vault or ''),
        'hooks': bool(getattr(options, 'hooks', None)),
        'resume': str(getattr(options, 'resume', None) or ''),
        # Set only when fingerprint_parts is called with own_prompt=True.
        'new_thread_prompt': '',
        # Claude Code reads the files below once, at start-up: a new skill or an edited CLAUDE.md needs a fresh
        # process to take effect.
        'claude_md': in_cwd('CLAUDE.md'),
        'skills': _skills_stamp(os.path.join(cwd, '.claude', 'skills')),
        'mcp_json': in_cwd('.mcp.json'),
        'project_settings': [
            in_cwd('.claude', 'settings.json'),
            in_cwd('.claude', 'settings.local.json'),
        ],
        # The credentials file is deliberately absent: Claude Code rewrites it on every run, so its stamp would
        # change each turn and nothing would ever be reused. Signing in or out through Naota drops the Claude slots
        # instead (warm_pool.drop_kind in main's /claude/login* and /claude/logout).
        'user_settings': _file_stamp(os.path.join(config_dir, 'settings.json')),
        'strict_mcp': bool(getattr(options, 'strict_mcp_config', False)),
        # CLI flags also take effect only at start-up (switching Claude in Chrome on adds `--chrome`). The prompt
        # file's path is new every turn, so like the prompt text it is ignored.
        'cli_flags': {
            flag: value for flag, value in flags.items() if flag != 'append-system-prompt-file'
        },
    }
    return parts


def _warm_options(engine, options, handle: ClaudeHandle):
    """The engine's own options, redirected to the slot: the lane key goes in the hub header, and hooks and stderr
    go through the handle."""
    import turn_context

    servers = getattr(options, 'mcp_servers', None)
    hub = servers.get('naota') if isinstance(servers, dict) else None
    if isinstance(hub, dict) and isinstance(hub.get('headers'), dict):
        rerouted = dict(hub)
        rerouted['headers'] = {**hub['headers'], turn_context.HEADER: handle.lane.key}
        options.mcp_servers = {**servers, 'naota': rerouted}
    if getattr(options, 'hooks', None):
        from claude_agent_sdk import HookMatcher

        steering = {
            event: [HookMatcher(matcher=None, hooks=[handle.steer_hook])]
            for event in options.hooks
            if event in ('PostToolUse', 'PostToolUseFailure')
        }
        options.hooks = steering or None
    if getattr(options, 'stderr', None) is not None:
        options.stderr = handle.on_stderr
    return options


async def _open(options, handle: ClaudeHandle):
    from claude_agent_sdk import ClaudeSDKClient

    client = ClaudeSDKClient(options=options)
    handle.client = client
    # At connect time the SDK spawns its reader task, and later every hook and in-process tool task, each copying the
    # context of the caller. Connecting from inside the lane's context ties them all to the lane. Running
    # create_task through ctx.run works on every supported Python (the context= argument needs 3.11).
    spawn = asyncio.get_running_loop().create_task
    await handle.lane.context().run(spawn, client.connect())
    return handle


def _reopener(engine, base_options, sysprompt_text: Optional[str], parts: Optional[dict] = None):
    """A coroutine factory that starts this same process again later (prewarm), on the session it ended with.

    The turn's prompt file is deleted by then, so it is rewritten for the start-up and removed afterwards. `parts`
    is stored on the new handle so that a later miss can say what changed."""
    import copy

    async def reopen() -> ClaudeHandle:
        options = copy.copy(base_options)
        prompt_file = None
        flags = dict(getattr(options, 'extra_args', None) or {})
        if sysprompt_text is not None and 'append-system-prompt-file' in flags:
            prompt_file = engine._write_sysprompt_file(sysprompt_text)
            flags['append-system-prompt-file'] = prompt_file
            options.extra_args = flags
        handle = ClaudeHandle(None, turn_lane.Lane())
        handle.engine = engine
        handle.parts = parts
        options = _warm_options(engine, options, handle)
        try:
            return await _open(options, handle)
        except BaseException:
            await handle.close()
            raise
        finally:
            if prompt_file:
                try:
                    os.unlink(prompt_file)
                except OSError:
                    pass
            handle.engine = None

    return reopen


class _WarmStartFailed(Exception):
    """The warm process rejected the message before the turn began; the turn is rerun cold."""


def mark_background(cli, mark) -> None:
    """Launch this engine's `claude` carrying tien_trinh_nen's environment mark, and record the mark for the turn's
    tag. A command left running (`nohup ffmpeg ... &`, a background task alive when the turn ends) is then adopted and
    reported back to the chat once it finishes.

    The instance's `_options` is wrapped rather than edited (claude_sdk_engine.py is pinned). Calling this again is
    harmless, which matters because a Telegram engine lives across turns."""
    try:
        import tien_trinh_nen

        env_mark = tien_trinh_nen.env_mark(mark)
        if not env_mark:
            return
        tien_trinh_nen.note_mark(getattr(cli, 'tag', ''), mark)
        if getattr(cli, '_naota_bg_env', None) == env_mark:
            return
        unwrapped = getattr(cli, '_naota_bg_base', None) or cli._options

        def marked_options():
            options = unwrapped()
            try:
                options.env = {**(getattr(options, 'env', None) or {}), **cli._naota_bg_env}
            except Exception:  # noqa: BLE001 - options without an env: nothing to mark
                pass
            return options

        cli._naota_bg_base = unwrapped
        cli._naota_bg_env = env_mark
        cli._options = marked_options
    except Exception as exc:  # noqa: BLE001 - the mark is an extra, never a reason to fail the turn
        _log(f'[claude warm] background mark: {type(exc).__name__}: {exc}')


# When a turn ends while Claude Code still has background tasks running (the wait reached its cap, or the follow-up
# launched more), closing the process would kill them and the render the owner is waiting for would die with the
# turn. Such a process leaves the pool but stays open until its tasks finish (tien_trinh_nen adopts them and reports
# back), and is closed then.
LINGER_MAX_S = 6 * 3600
_lingering_tasks: set = set()


def _linger(handle: 'ClaudeHandle', completion, cap: float = LINGER_MAX_S) -> None:
    async def wait_then_close():
        event_loop = asyncio.get_running_loop()
        stop_at = event_loop.time() + cap
        try:
            messages = handle.client.receive_messages().__aiter__()
            while completion.tasks:
                remaining = stop_at - event_loop.time()
                if remaining <= 0:
                    _log('[claude warm] background tasks still running at the linger cap, closing')
                    break
                try:
                    message = await asyncio.wait_for(messages.__anext__(), timeout=remaining)
                except (StopAsyncIteration, asyncio.TimeoutError):
                    break
                completion.observe(message, 0, event_loop.time())
        except Exception as exc:  # noqa: BLE001
            _log(f'[claude warm] linger: {type(exc).__name__}: {exc}')
        finally:
            await handle.close()

    try:
        task = asyncio.get_running_loop().create_task(wait_then_close())
    except RuntimeError:
        return
    _lingering_tasks.add(task)
    task.add_done_callback(_lingering_tasks.discard)


# A lost thread can arrive as an EXCEPTION instead of a ResultMessage. Claude Code 2.1.31x prints "No conversation
# found with session ID" and exits 1 straight away, so the SDK raises (a ProcessError "exit code 1 ... Check stderr
# output for details" on some CLI builds, a ResultError on others) before claude_sdk_engine.map_message ever sees a
# ResultMessage, and the chat used to show that raw error instead of starting a new thread. It happens every time a
# chat moves to another Claude account, since the thread lives in the first account's config folder (measured on
# 2.1.319). It is recognised here because claude_sdk_engine.py must stay the qualified source byte for byte.
_LOST_THREAD_TEXT = 'no conversation found with session id'


def resume_lost(text: str, stderr_lines=()) -> bool:
    try:
        tail = ' '.join(str(line) for line in (stderr_lines or ()))
        haystack = str(text or '') + ' ' + tail
        return _LOST_THREAD_TEXT in haystack.lower()
    except Exception:  # noqa: BLE001
        return False


def resume_lost_event() -> dict:
    """The same event map_message gives a lost thread, so the caller primes a new thread from saved history."""
    import localefmt

    notice = localefmt.chu(
        'Phiên Claude cũ không còn trên máy (mạch hội thoại phía Claude Code đã mất). Naota mở mạch mới và '
        'mồi lại từ lịch sử đã lưu.',
        'The old Claude session is no longer on this machine (Claude Code lost the conversation thread). '
        'Naota opens a new thread and primes it from the saved history.',
    )
    return {'type': 'error', 'resume_failed': True, 'content': notice}


async def cold_query(cli, prompt) -> AsyncIterator[dict]:
    """`cli.query` as is, except that a lost thread signalled by an exit code becomes the `resume_failed` event, and
    a full thread after a tool already ran is not flagged for a rerun (claude_thread_full.after_tools)."""
    import claude_thread_full

    resumed = bool(getattr(cli, 'session_id', None))
    tool_ran = False
    async for event in cli.query(prompt):
        if event.get('type') == 'tool_call':
            tool_ran = True
        lost = (
            resumed
            and event.get('type') == 'error'
            and not event.get('resume_failed')
            and resume_lost(event.get('content'), getattr(cli, '_stderr_tail', ()))
        )
        if lost:
            cli.session_id = None
            event = resume_lost_event()
        yield claude_thread_full.after_tools(event, tool_ran)


async def query(cli, prompt, key: str) -> AsyncIterator[dict]:
    """One chat turn: on the conversation's warm `claude` when a fitting one is held, otherwise cold, and the process
    is kept for later when the pool has room. Yields the same events as `ClaudeSDK.query`."""
    import tien_trinh_nen

    mark_background(cli, tien_trinh_nen.mark_for(getattr(cli, 'tag', '')) or key)
    if not key:
        cold_reason = 'no_key'
    else:
        cold_reason = ineligible_reason(cli)
        if not cold_reason and not cli.is_available():
            cold_reason = 'engine_unavailable'
    if cold_reason:
        yield {'type': 'warm', 'warm': False, 'cold': cold_reason}
        async for event in cold_query(cli, prompt):
            yield event
        return
    try:
        async for event in _query(cli, prompt, key, allow_warm=True):
            yield event
    except _WarmStartFailed as exc:
        _log(
            f'[claude warm] the warm process failed before the turn started ({exc}), running it cold'
        )
        async for event in _query(cli, prompt, key, allow_warm=False):
            yield event


def _warm_event(warm: bool, why: dict, opened_ahead: bool = False) -> dict:
    """What the caller is told once the message is out: warm, or cold and the reason. `opened_ahead` flags a new
    thread served by the process prepare_new_thread opened for it."""
    event = {'type': 'warm', 'warm': bool(warm)}
    if warm:
        if opened_ahead:
            event['opened_ahead'] = True
        return event
    reason = event['cold'] = why.get('cold') or 'unknown'
    if reason in ('config_changed', 'new_thread') and why.get('cold_parts'):
        event['cold_parts'] = list(why['cold_parts'])[:12]
    return event


def _fresh_thread_plan(engine, options, snapshot: dict, sysprompt_text):
    """(parts, recipe) that would reopen this exact configuration on a NEW thread. Nothing starts here."""
    import copy

    unresumed = copy.copy(options)
    unresumed.resume = None
    parts = new_thread_parts(snapshot)
    return parts, _reopener(engine, unresumed, sysprompt_text, parts)


async def prepare_new_thread(key: str) -> bool:
    """Called when the conversation's next turn will open a new thread (main decides, compaction.next_turn_rotates).
    Its idle process resumes the old thread and cannot serve that turn, so it is replaced by one opened ahead on a
    new thread. It reuses the same idle and the old process is closed first, so no extra RAM is used. Returns True
    when the swap was scheduled.

    Over two weeks of real turns, 38% of Claude turns ran cold for exactly this reason.

    The new process starts on the system prompt of the turn that just ended, not the one it will serve. Every warm
    turn already works that way (the prompt text is not fingerprinted), and insisting on identical text would make
    this useless: over the same two weeks the prompt differed from the previous turn's on 70% of rotated turns.
    NAOTA_WARM_NEW_THREAD=0 turns the head start off."""
    setting = os.environ.get('NAOTA_WARM_NEW_THREAD', '1').strip().lower()
    if setting in ('0', 'false', 'off', 'no'):
        return False
    try:
        idle = warm_pool.POOL.peek(key)
        if idle is None or idle.busy:
            return False
        plan = getattr(idle.handle, 'new_thread', None)
        if not plan or idle.kind != 'claude':
            return False
        parts, recipe = plan
        return warm_pool.POOL.swap_recipe(key, 'claude', _hash_parts(parts), recipe)
    except Exception as exc:  # noqa: BLE001 - a missed head start only loses the seconds it would have saved
        _log(f'[claude warm] prepare new thread: {type(exc).__name__}: {exc}')
        return False


def _options_with_fingerprint(engine, own_prompt: bool = False):
    options = engine._options()
    parts = fingerprint_parts(engine, options, own_prompt)
    return options, _hash_parts(parts), parts


async def _as_stream(blocks):
    """A content-block prompt sent as a one-message stream, which is how the SDK accepts it."""
    yield {
        'type': 'user',
        'message': {'role': 'user', 'content': blocks},
        'parent_tool_use_id': None,
    }


# Watchdog messages, keyed by the reason a wait timed out. Each entry: Vietnamese, English (filled with the limit
# in whole seconds).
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


class _Turn:
    """Mutable bookkeeping of one warm-lane turn."""

    def __init__(self, limits: dict):
        self.limits = limits
        self.tools_running = 0
        self.ran_tool = False
        self.heard = False
        # Another process used up the refresh token; only a new process reads the renewed file.
        self.auth_race = False
        # Reached its ResultMessage, so the client is in a known state and may be kept.
        self.clean = False
        # Ended with Claude Code's background tasks still running: keep the process alive for them.
        self.linger = False

    def next_wait(self, completion, background, loop):
        """(timeout in seconds or None, reason) for the next read from the client."""
        if self.tools_running > 0:
            timeout, reason = self.limits['tool'], 'tool'
        elif self.heard:
            timeout, reason = self.limits['silent'], 'silent'
        else:
            timeout, reason = self.limits['first'], 'first'
        if completion.deadline is not None:
            remaining = max(0.0, completion.deadline - loop.time())
            if timeout is None or remaining < timeout:
                timeout, reason = remaining, 'result'
        background_due = background.due(completion, loop.time())
        if background_due is not None and (timeout is None or background_due[0] < timeout):
            timeout, reason = background_due
        return timeout, reason

    def stall_error(self, reason: str) -> str:
        import localefmt

        vietnamese, english = _STALL_TEXT[reason]
        seconds = int(self.limits[reason])
        return localefmt.chu(vietnamese.format(s=seconds), english.format(s=seconds))

    def finish(self, engine, result, completion) -> None:
        """The turn reached its ResultMessage. The process may be kept only in a known state: a good result and
        nothing still running in the background."""
        failed = getattr(result, 'is_error', False)
        self.clean = (
            not failed
            and bool(engine.session_id)
            and not self.auth_race
            and not completion.tasks
            and not completion.untracked_work
        )
        self.linger = bool(completion.tasks) and not failed

    def note_event(self, engine, event: dict) -> None:
        if event.get('auth_refresh_race') or event.get('dua_token'):
            self.auth_race = True
        kind = event['type']
        if kind == 'tool_call':
            self.tools_running += 1
            self.ran_tool = True
        elif kind == 'tool_result':
            self.tools_running = max(0, self.tools_running - 1)
        elif event.get('resume_failed'):
            engine.session_id = None


def _adopt_session(engine, session_id) -> None:
    if session_id != engine.session_id and engine.naota_vault:
        try:
            import session_brain

            session_brain.record(session_id, engine.naota_vault)
        except Exception:
            pass
    engine.session_id = session_id


def _claim_slot(engine, key: str, digest: str, parts: dict, allow_warm: bool):
    """Take the conversation's warm process if one fits. Returns (slot or None, cold-reason notes)."""
    if not allow_warm:
        return None, {'cold': 'warm_start_failed'}
    miss = {}
    held = warm_pool.POOL.peek(key)
    if held is not None and held.fingerprint != digest and getattr(held.handle, 'parts', None):
        miss['cold_parts'] = changed_parts(held.handle.parts, parts)
        if engine.session_id:
            listed = ', '.join(miss['cold_parts'])
            _log(f'[claude warm] {key[:12]}: config changed ({listed}), opening a new process')
    # Without a session (a new or rotated thread) only a process that prepare_new_thread opened ahead for exactly
    # this configuration can match; otherwise the turn runs cold as it always did.
    pooled = warm_pool.POOL.take(key, 'claude', digest, miss)
    if pooled is not None and not pooled.handle.quiet():
        warm_pool.POOL.release(pooled, keep=False)
        pooled = None
        miss['cold'] = 'leftover_output'
    return pooled, miss


def _explain_new_thread(engine, miss: dict) -> None:
    """A turn with no session whose miss is really "this is a new thread": nothing was held, or what was held
    resumes the thread this turn leaves behind."""
    if engine.session_id:
        return
    reason = miss.get('cold')
    leaves_thread = reason == 'config_changed' and 'resume' in miss.get('cold_parts', ())
    if reason == 'not_held' or leaves_thread:
        miss['cold'] = 'new_thread'


async def _query(engine, prompt, key: str, allow_warm: bool) -> AsyncIterator[dict]:
    import claude_bg_wait
    import claude_sdk_engine as eng
    import claude_thread_full
    from claude_agent_sdk import ResultMessage

    limits = {
        'silent': eng.tran_watchdog('NAOTA_CLAUDE_IDLE_TIMEOUT', '0'),
        'tool': eng.tran_watchdog('NAOTA_CLAUDE_TOOL_TIMEOUT', '0'),
        'first': eng.tran_watchdog('NAOTA_CLAUDE_FIRST_TIMEOUT', '0'),
    }
    result_limit = eng.tran_watchdog('NAOTA_CLAUDE_RESULT_TIMEOUT', '30')
    turn = _Turn(limits)
    engine._sweep_stale_tmp()
    startup_limit = eng.ap_tran_khoi_dong()
    engine._stderr_tail.clear()
    loop = asyncio.get_running_loop()
    # Off the event loop: _options loads plugins and writes the prompt file, the fingerprint stats files.
    own_prompt = not engine.session_id and not isinstance(prompt, str)
    options, digest, parts = await asyncio.to_thread(_options_with_fingerprint, engine, own_prompt)
    pooled, miss = _claim_slot(engine, key, digest, parts, allow_warm)
    _explain_new_thread(engine, miss)

    handle: Optional[ClaudeHandle] = None
    if pooled is not None:
        handle = pooled.handle
        # The process is already up, so this turn's prompt file is not needed.
        engine._cleanup_tmp()
    watch_result = getattr(options, 'include_hook_events', False)
    completion = eng._CompletionWatch(result_limit if watch_result else None)
    started = time.time()
    sysprompt_text = None if engine.system_prompt_raw else engine.system_prompt
    try:
        try:
            import claude_token_gate

            queued = await claude_token_gate.xep_hang()
            if queued:
                _log(f'[claude token] xếp hàng làm mới: {queued}')
        except Exception:
            pass
        opening = handle is None
        if opening:
            handle = ClaudeHandle(None, turn_lane.Lane())
        handle.lane.attach()
        handle.cli = engine
        if opening:
            await _open(_warm_options(engine, options, handle), handle)
        client = handle.client
        with eng._LOCK:
            eng._ACTIVE[client] = (engine.tag, loop)
        try:
            await client.query(_as_stream(prompt) if isinstance(prompt, list) else prompt)
        except Exception as exc:
            if pooled is None:
                raise
            raise _WarmStartFailed(f'{type(exc).__name__}: {exc}')
        served_warm = pooled is not None
        yield _warm_event(served_warm, miss, opened_ahead=served_warm and not engine.session_id)

        replies = client.receive_response().__aiter__()
        background = claude_bg_wait.BackgroundWait(claude_bg_wait.bg_wait_cap())
        while True:
            timeout, reason = turn.next_wait(completion, background, loop)
            try:
                message = await asyncio.wait_for(replies.__anext__(), timeout=timeout)
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                if reason == 'bg_nudge':
                    background.nudge()
                    await client.query(claude_bg_wait.BG_NUDGE)
                    replies = client.receive_response().__aiter__()
                    continue
                if reason == 'bg':
                    yield {'type': 'text', 'content': background.gave_up_text()}
                    turn.linger = bool(completion.tasks)
                elif reason == 'result':
                    _log(
                        f'[claude completion] tag={engine.tag} session={engine.session_id} '
                        f'end_turn without result after {result_limit}s'
                    )
                    yield {
                        'type': 'final',
                        'content': completion.text,
                        'session_id': engine.session_id,
                        'completion_recovered': True,
                    }
                else:
                    stalled = turn.stall_error(reason)
                    with contextlib.suppress(Exception):
                        await client.interrupt()
                    yield {'type': 'error', 'content': stalled}
                break

            turn.heard = True
            if background.observe(message):
                yield {'type': 'text', 'content': '\n\n'}
            events, session_id = eng.map_message(message)
            if session_id:
                _adopt_session(engine, session_id)
            for event in events:
                turn.note_event(engine, event)
                yield background.merge(claude_thread_full.after_tools(event, turn.ran_tool))
            completion.observe(message, turn.tools_running, loop.time())
            if not isinstance(message, ResultMessage):
                continue
            if background.keep_going(message, completion, loop.time()):
                replies = client.receive_response().__aiter__()
                continue
            turn.finish(engine, message, completion)
            break
    except _WarmStartFailed:
        turn.clean = turn.linger = False
        raise
    except Exception as exc:
        turn.clean = turn.linger = False
        if engine.session_id and resume_lost(str(exc), engine._stderr_tail):
            # The thread is not in this account's folder: prime a new one.
            engine.session_id = None
            yield resume_lost_event()
            return
        diagnosis = None
        if 'Control request timeout: initialize' in str(exc):
            diagnosis = engine._startup_diagnosis(started)
            waited = time.time() - started
            _log(f'[claude init timeout] tag={engine.tag} sau={waited:.0f}s chan_doan={diagnosis}')
        # Since 12/11/2026 an exit code is turned into the reason `claude` printed.
        import claude_exit_reason

        failure = {'type': 'error', 'content': eng.loi_de_hieu(exc, startup_limit, diagnosis)}
        yield claude_exit_reason.rewrite(failure, engine._stderr_tail)
    finally:
        if handle is not None:
            await _settle(
                engine, options, key, pooled, handle, turn, completion, sysprompt_text, eng
            )
        engine._cleanup_tmp()


async def _settle(
    engine, options, key, pooled, handle: ClaudeHandle, turn, completion, sysprompt_text, eng
):
    """After a turn: give the process back to the pool, keep it alive for its background tasks, or close it."""
    if handle.client is not None:
        with eng._LOCK:
            eng._ACTIVE.pop(handle.client, None)
    handle.lane.detach()
    handle.cli = None
    if turn.clean:
        options.resume = engine.session_id
        snapshot = await asyncio.to_thread(fingerprint_parts, engine, options)
        snapshot_digest = _hash_parts(snapshot)
        handle.parts = snapshot
        handle.new_thread = _fresh_thread_plan(engine, options, snapshot, sysprompt_text)
        # A later prewarm resumes the session this turn ended on.
        reopen = _reopener(engine, options, sysprompt_text, snapshot)
        if pooled is not None:
            pooled.recipe = reopen
            warm_pool.POOL.release(pooled, fingerprint=snapshot_digest)
            return
        admitted = warm_pool.POOL.admit(key, 'claude', snapshot_digest, handle, recipe=reopen)
        if admitted is None:
            await handle.close()
        else:
            warm_pool.POOL.release(admitted)
        return
    if turn.linger and handle.alive():
        if pooled is not None:
            warm_pool.POOL.detach(pooled)
        _linger(handle, completion)
    elif pooled is not None:
        warm_pool.POOL.release(pooled, keep=False)
    else:
        await handle.close()
