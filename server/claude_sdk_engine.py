"""Naota's Claude engine, driven through the official claude-agent-sdk.

This is the one and only Claude engine (the old Popen path is gone). What the rest of the
server relies on:
  - ClaudeSDK(system_prompt, cwd, tag, allowed_tools, model), plus attributes that callers
    set afterwards (session_id, mcp_config, mcp_strict, disallowed_tools, max_wall_s, ...);
  - `query(prompt)` is an async generator of dicts whose type is text, tool_call,
    tool_result, final or error;
  - `cancel_all(tag)` interrupts the running turns of a tag family (claude_cli.cancel_all
    forwards to it).

Sign-in never happens here. The engine starts the real `claude` binary and lets Anthropic's
own product handle the login, which is the existing Claude Code session (the subscription)
unless the owner picks an API key on the Models page; then `claude_auth.env_cho_cli` passes
ANTHROPIC_API_KEY to the child process. Same abilities either way, only the payer differs.

When `allowed_tools` is set (the safe background forks of loops and workflows), each tool call
goes through the `can_use_tool` callback: anything outside the allowlist, built-in Bash and
Write included, is refused call by call and written to an audit log, rather than trusting a
static flag."""

import asyncio
import collections
import contextlib
import fnmatch
import json
import os
import re
import sys
import threading
import time


def _load_sdk():
    """The claude_agent_sdk module, or None when it is missing or too old to use.

    The SDK warns when allowed_tools hides can_use_tool. That overlap is exactly how the gate is
    meant to work (listed tools pass on their own, the rest reach the gate and are refused), so the
    warning is muted; an SDK without that warning class counts as unusable."""
    with contextlib.suppress(Exception):
        import claude_agent_sdk
        import warnings

        warnings.filterwarnings('ignore', category=claude_agent_sdk.CanUseToolShadowedWarning)
        return claude_agent_sdk
    return None


_sdk = _load_sdk()
_SDK_OK = _sdk is not None

from config import STATE_DIR
import hub_trace
import localefmt

_AUDIT_PATH = STATE_DIR / 'logs' / 'sdk_tool_audit.jsonl'

# Running client -> (tag, event loop), so cancel_all can interrupt by tag family like claude_cli.
_ACTIVE = {}
_LOCK = threading.Lock()


def sdk_available() -> bool:
    return _SDK_OK


def _track(client, tag, loop):
    with _LOCK:
        _ACTIVE[client] = (tag, loop)


def _untrack(client):
    with _LOCK:
        _ACTIVE.pop(client, None)


def _in_family(running_tag, wanted):
    """A turn belongs to `wanted` when the tags match or it is a child tag ('chat' covers 'chat:abc')."""
    return wanted is None or running_tag == wanted or str(running_tag).startswith(f'{wanted}:')


def cancel_all(tag=None) -> int:
    """Interrupt the SDK turns of one tag family (all of them when tag is None). Returns how many."""
    with _LOCK:
        targets = [
            (client, loop) for client, (owner, loop) in _ACTIVE.items() if _in_family(owner, tag)
        ]
    for client, loop in targets:
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(client.interrupt(), loop)
    return len(targets)


def _log_tool_decision(tag, tool_name, allowed, reason=''):
    """Append one allow/deny decision to the JSONL audit and echo it to stderr.

    The turn must survive a failed write, so file errors are swallowed."""
    entry = {'ts': time.time(), 'tag': tag, 'tool': tool_name, 'allowed': allowed, 'reason': reason}
    with contextlib.suppress(Exception):
        os.makedirs(_AUDIT_PATH.parent, exist_ok=True)
        with open(_AUDIT_PATH, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + '\n')
    verdict = 'ALLOW' if allowed else 'DENY '
    note = f' ({reason})' if reason else ''
    print(f'[sdk-audit] {tag} {verdict} {tool_name}{note}', file=sys.stderr)


def _number(raw, fallback):
    """float(raw), or float(fallback) when raw is not a number (fallback is only parsed then)."""
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(fallback)


def tran_watchdog(name: str, default: str):
    """One watchdog cap read from the environment, in seconds. None means no cap at all.

    Why "no cap" exists, and why it is the default for the silence caps: the watchdog treats
    "no SDK message for a while" as a hang, but the SDK only emits a message when the model
    finishes a block. While the model thinks at high effort, or writes a long file body for the
    Write tool, the channel is completely quiet and nothing is wrong. That really happened: a
    request to "design a .md file" was killed at second 180 while the file was being written.

    Killing a healthy turn is worse than letting it run long: the owner can always press Stop,
    and background work has its own wall-clock cap (`max_wall_s`), so nothing hangs forever.

    Zero or a negative number disables the cap; an unreadable value falls back to the default
    instead of crashing the chat turn."""
    seconds = _number(os.getenv(name, default), default)
    return seconds if seconds > 0 else None


_DEFAULT_STARTUP_LIMIT = (
    '300'  # seconds for `claude` to finish starting (the SDK's own default is 60)
)


def ap_tran_khoi_dong():
    """Raise the SDK's wait for the `initialize` control request. Returns the seconds now in
    force, or None when the owner set the SDK variable themselves and it is left alone.

    During initialize `claude` connects every MCP server before it accepts work, and the SDK
    gives up after 60 seconds with `Control request timeout: initialize`. With the Naota hub
    plus the connectors of the Claude account, 60 seconds is easily exceeded, and the owner
    used to get a bare English line after a long wait.

    The SDK reads this limit only from `CLAUDE_CODE_STREAM_CLOSE_TIMEOUT` (milliseconds, hard
    floor of 60 s); there is no option for it, so it has to go into this process's environment."""
    wanted = os.getenv('NAOTA_CLAUDE_INIT_TIMEOUT')
    if wanted is None and os.getenv('CLAUDE_CODE_STREAM_CLOSE_TIMEOUT'):
        return None
    seconds = _number(_DEFAULT_STARTUP_LIMIT if wanted is None else wanted, _DEFAULT_STARTUP_LIMIT)
    # Below the SDK's 60 s floor a setting would only pretend to work.
    seconds = max(seconds, 60.0)
    os.environ['CLAUDE_CODE_STREAM_CLOSE_TIMEOUT'] = str(int(seconds * 1000))
    return seconds


_SLOW_HUB_SECONDS = 30.0  # the Naota tool hub taking longer than this to answer counts as slow


def _startup_limit_text(limit):
    """The startup cap as text for the error line.

    From the second turn on `limit` is None: the first turn already wrote the SDK variable, so
    later turns see it and treat it as set by the owner. The real number still sits in that
    variable (milliseconds), so it is read back from there instead of printing a vague phrase."""
    if limit:
        return f'{int(limit)}s'
    seconds = _number(os.getenv('CLAUDE_CODE_STREAM_CLOSE_TIMEOUT', ''), 0) / 1000.0
    if seconds > 0:
        return f'{int(seconds)}s'
    return localefmt.chu('trần cho phép', 'the allowed limit')


def _secs(value):
    return '<1s' if value < 1 else f'{value:.0f}s'


def _lower_first(text):
    return text[0].lower() + text[1:]


_SIGN_IN_HINT = (
    'Kiểm tra đăng nhập Claude ở trang Models rồi gửi lại tin nhắn.',
    'Check the Claude sign-in on the Models page, then send the message again.',
)
_SOURCE_HINT = (
    'Nghi nhất là một NGUỒN DỮ LIỆU (MCP) chết hoặc chậm: mở trang Kết nối, bấm Kiểm tra, '
    'tắt nguồn đang đỏ rồi gửi lại tin nhắn. (NAOTA_CLAUDE_INIT_TIMEOUT=<giây> để nới thêm trần này)',
    'A dead or slow DATA SOURCE (MCP) is the prime suspect: open the Connections page, click '
    'Check, turn off the red source and send the message again. '
    '(NAOTA_CLAUDE_INIT_TIMEOUT=<seconds> raises this limit)',
)


def _startup_culprit(diagnosis):
    """(vi, en): what held `claude` up, judged from the evidence instead of always blaming MCP.

    Three very different stories: claude never reached the hub (stuck earlier: sign-in,
    network, self-update, so turning off sources is useless); the hub answered slowly or not
    yet (the source probe is the real suspect); the hub answered fast (the hub is innocent)."""
    hub = diagnosis.get('hub') or {}
    login_vi, login_en = _SIGN_IN_HINT
    source_vi, source_en = _SOURCE_HINT
    slowest = max([x for x in (hub.get('init_s'), hub.get('list_s')) if x is not None] or [0.0])
    if not diagnosis.get('hub_attached', True):
        return (
            'lượt này không đấu cổng công cụ của Naota nên hub không phải thủ phạm. Nếu máy có đấu '
            'connector của chính Claude Code (claude.ai, cài đặt người dùng) thì kiểm tra chúng; '
            'không thì ' + _lower_first(login_vi),
            'this run did not attach the Naota tool hub, so the hub is not the culprit. If the '
            "machine attaches Claude Code's own connectors (claude.ai, user settings) check "
            'those; otherwise ' + _lower_first(login_en),
        )
    if not hub.get('called'):
        return (
            'nó chưa hề gọi tới cổng công cụ của Naota, nên KHÔNG phải do nguồn MCP. Nó kẹt từ trước '
            'đó, thường vì đăng nhập Claude hết hạn, máy không ra được mạng hoặc đang tự cập nhật. '
            + login_vi,
            'it never reached the Naota tool hub, so it is NOT a data source (MCP). It got stuck '
            'before that, usually an expired Claude sign-in, no network or a self-update. '
            + login_en,
        )
    if hub.get('pending') and hub.get('pending_s', 0.0) >= _SLOW_HUB_SECONDS:
        waited = _secs(hub['pending_s'])
        return (
            f'cổng công cụ của Naota nhận yêu cầu {waited} trước mà chưa trả lời. ' + source_vi,
            f'the Naota tool hub got a request {waited} ago and has not answered. ' + source_en,
        )
    if slowest >= _SLOW_HUB_SECONDS:
        return (
            f'cổng công cụ của Naota trả quá chậm (mất {_secs(slowest)} mới trả lời). ' + source_vi,
            f'the Naota tool hub answered far too slowly ({_secs(slowest)} to reply). ' + source_en,
        )
    listing = hub.get('list_s')
    if listing is not None:
        return (
            f'cổng công cụ của Naota trả lời bình thường (liệt kê công cụ mất {_secs(listing)}), nên '
            'không phải do nguồn MCP. Claude Code kẹt ở bước khác, thường là đăng nhập hết hạn hoặc '
            'mạng. ' + login_vi,
            f'the Naota tool hub answered normally (listing tools took {_secs(listing)}), so it is not '
            'a data source (MCP). Claude Code is stuck on something else, usually an expired sign-in '
            'or the network. ' + login_en,
        )
    return (
        'cổng công cụ của Naota đã nhận kết nối nhưng Claude Code chưa hỏi tới danh sách công cụ, '
        'nên chưa tới bước dò nguồn MCP. Nó kẹt ở bước khác, thường là đăng nhập hết hạn hoặc '
        'mạng. ' + login_vi,
        'the Naota tool hub accepted the connection but Claude Code never asked for the tool '
        'list, so the data sources (MCP) were not even reached. It is stuck on something else, '
        'usually an expired sign-in or the network. ' + login_en,
    )


def _startup_timeout_message(limit_text, diagnosis):
    """The startup-timeout line built from evidence, or None when there is none.

    `diagnosis` = {"hub_attached", "hub": hub_trace.since(...), "stderr": [last lines]}. The
    verdict comes first because the bot's "last turn FAILED" box shows only 160 characters."""
    if not diagnosis:
        return None
    culprit_vi, culprit_en = _startup_culprit(diagnosis)
    said = [str(line).strip() for line in diagnosis.get('stderr') or []]
    printed = ' | '.join([line[:120] for line in said if line][-2:])
    vi = f'Claude Code không khởi động xong trong {limit_text}: {culprit_vi}'
    en = f'Claude Code did not finish starting within {limit_text}: {culprit_en}'
    if printed:
        vi += f' Claude Code in ra: "{printed}"'
        en += f' Claude Code printed: "{printed}"'
    return localefmt.chu(vi, en)


def loi_de_hieu(exc, init_limit=None, diagnosis=None):
    """Turn an SDK exception into a line that tells the owner what to do.

    Anything unrecognised keeps its original text: a guessed cause is worse than plain English.
    With a `diagnosis` (see `_startup_timeout_message`) the startup timeout names the culprit;
    without one it falls back to the general advice."""
    raw = str(exc)
    if 'Control request timeout: initialize' in raw:
        limit_text = _startup_limit_text(init_limit)
        return _startup_timeout_message(limit_text, diagnosis) or _general_startup_advice(
            limit_text
        )
    if 'Control request timeout:' in raw:
        vi = (
            f'Claude Code không phản hồi lệnh điều khiển ({raw}). Gửi lại tin nhắn; còn '
            'lặp lại thì mở hội thoại mới.'
        )
        en = (
            f'Claude Code did not answer a control request ({raw}). Send the message '
            'again; if it keeps happening, start a new conversation.'
        )
        return localefmt.chu(vi, en)
    return f'SDK engine: {type(exc).__name__}: {exc}'


def _general_startup_advice(limit_text):
    """Startup timeout without evidence: point at the data sources, the usual cause."""
    vi = (
        f'Claude Code không khởi động xong trong {limit_text} nên lượt này bị huỷ. Gần '
        'như luôn là do NGUỒN DỮ LIỆU (MCP): lúc khởi động, Claude phải kết nối xong '
        'mọi nguồn rồi mới nhận việc, nên một nguồn chết hoặc chậm là kéo cả lượt chờ '
        'theo rồi hết giờ. Mở trang Kết nối, bấm Kiểm tra để tìm nguồn đang đỏ rồi tắt '
        'nó đi và gửi lại tin nhắn. (NAOTA_CLAUDE_INIT_TIMEOUT=<giây> để nới thêm trần này)'
    )
    en = (
        f'Claude Code did not finish starting within {limit_text}, so this turn was cancelled. '
        'It is almost always a DATA SOURCE (MCP): at startup Claude must connect every source '
        'before taking work, so one dead or slow source makes the whole turn wait until it '
        'times out. Open the Connections page, click Check to find the red source, turn it '
        'off and send the message again. (NAOTA_CLAUDE_INIT_TIMEOUT=<seconds> raises this limit)'
    )
    return localefmt.chu(vi, en)


# What `claude --resume <id>` says when the transcript is gone from this machine. Measured on
# binary 2.1.263: it prints "No conversation found with session ID: <id>" and ends with
# subtype=error_during_execution, is_error=True, the sentence in `errors` and no `result`.
# Transcripts live under ~/.claude/projects/<encoded cwd>/, so the usual causes are a changed
# working folder (chat moved from the project root to the brain, so each old session misses
# exactly once: a session made in folder A resumes from A but not from B) or an update or
# restart that cleared that folder.
_LOST_SESSION_MARKERS = ('no conversation found with session id',)


def is_lost_session(msg) -> bool:
    """Is this ResultMessage the "old session no longer exists" failure? Needs is_error plus the sentence."""
    with contextlib.suppress(Exception):
        if getattr(msg, 'is_error', False):
            pieces = [str(item) for item in getattr(msg, 'errors', None) or []]
            pieces.append(str(getattr(msg, 'result', '') or ''))
            said = ' '.join(pieces).lower()
            return any(marker in said for marker in _LOST_SESSION_MARKERS)
    return False


def _looks_like_refresh_race(text: str, is_error: bool) -> bool:
    """Did the turn end because two turns refreshed the token at once?

    The main signal is the CLI's own is_error together with the race sentence. Without is_error,
    only a result that is nothing but the raw error (anchored at the start) counts, so a good
    answer that happens to say "already used", or an explanation of an OAuth error, is left alone."""
    with contextlib.suppress(Exception):
        import claude_token_gate as gate

        if is_error and gate.la_loi_tranh_lam_moi(text):
            return True
        return bool(gate.la_loi_tho_tranh_lam_moi(text))
    return False


def _system_session(data):
    """Session id from a SystemMessage, noting the real Fast mode state on the way (bolt tooltip)."""
    state = data.get('fast_mode_state')
    if state:
        with contextlib.suppress(Exception):
            import fast_mode

            fast_mode.remember(
                'anthropic-cli', str(state), str(data.get('fast_mode_disabled_reason') or '')
            )
    return data.get('session_id')


def _assistant_events(blocks):
    """Text blocks with words in them become `text`, tool use blocks become `tool_call`."""
    from claude_agent_sdk import TextBlock, ToolUseBlock

    found = []
    for block in blocks:
        if isinstance(block, ToolUseBlock):
            call = {'type': 'tool_call', 'name': block.name or '', 'input': block.input or {}}
            call['id'] = getattr(block, 'id', '') or ''
            found.append(call)
        elif isinstance(block, TextBlock) and (block.text or '').strip():
            found.append({'type': 'text', 'content': block.text})
    return found


def _tool_result_events(content):
    """One `tool_result` per result block of a user message, its text clipped to 500 characters."""
    from claude_agent_sdk import ToolResultBlock

    blocks = content if isinstance(content, list) else []
    return [_tool_result(block) for block in blocks if isinstance(block, ToolResultBlock)]


def _tool_result(block):
    body = block.content
    if isinstance(body, list):
        body = ' '.join(piece.get('text', '') for piece in body if isinstance(piece, dict))
    return {
        'type': 'tool_result',
        'content': str(body or '')[:500],
        'tool_use_id': getattr(block, 'tool_use_id', '') or '',
        'is_error': bool(getattr(block, 'is_error', False)),
    }


def _race_with_login_kept(auth_race):
    """The race only counts as harmless while the credentials file still holds a token.

    A machine that is really signed out must still light the red lamp, even if its output
    happens to look like the race."""
    if not auth_race:
        return False
    with contextlib.suppress(Exception):
        import claude_token_gate as gate

        return gate.con_dang_nhap()
    return False


def _update_brain_lamp(result_text, is_error, race_only):
    """Brain health lamp on the dashboard and Telegram: red on a sign-in failure, off on a clean run.

    A dead brain cannot report itself, so this is the place to catch it. A token refresh race
    (two people on one Claude account, chatting just as the token expires) is not a lost sign-in:
    the other turn used the refresh token first and the session is intact. A red lamp telling them
    to reconnect on Models would send them the wrong way, and pressing Disconnect would even wipe
    the credentials guard's backup, turning one failed turn into a real lost sign-in."""
    with contextlib.suppress(Exception):
        import connect_health

        if race_only:
            connect_health.engine_run_ok('claude')
        elif not connect_health.flag_engine_auth_error('claude', result_text) and not is_error:
            connect_health.engine_run_ok('claude')


def _ending_error(msg, resume_failed):
    """The extra error event for a failed ending, or None.

    A lost session used to pass its dead id along in `final`; main.py saved it and the next turn
    resumed the same dead id, so the conversation was stuck for good. Now the event carries a
    machine flag and the session id is dropped so the caller primes a new thread from the saved
    history (as the Codex path does). An error with no text explains itself instead of leaving
    the dashboard with an empty "(no content returned)" line, often seen after an interrupt."""
    if resume_failed:
        return {
            'type': 'error',
            'resume_failed': True,
            'content': localefmt.chu(
                'Phiên Claude cũ không còn trên máy (mạch hội thoại phía '
                'Claude Code đã mất). Naota mở mạch mới và mồi lại từ '
                'lịch sử đã lưu.',
                'The old Claude session is no longer on this machine (Claude Code lost '
                'the conversation thread). Naota opens a new thread and primes it from '
                'the saved history.',
            ),
        }
    if msg.is_error and not (msg.result or '').strip():
        return {
            'type': 'error',
            'content': localefmt.chu(
                f'Claude kết thúc lỗi ({msg.subtype}) - không có nội dung trả về. '
                'Gửi lại tin nhắn; nếu vẫn lặp lại, mở hội thoại mới '
                '(phiên cũ có thể đã hỏng sau khi bị ngắt giữa chừng).',
                f'Claude ended with an error ({msg.subtype}) - nothing was returned. '
                'Send the message again; if it keeps happening, start a new conversation '
                '(the old session may have broken after being interrupted).',
            ),
        }
    return None


def _race_notice():
    """What the owner reads instead of the raw error when a turn lost the token refresh race."""
    vi = (
        'Lượt này rơi đúng lúc phiên đăng nhập Claude đang được làm mới nên bị chặn giữa '
        'chừng. Phiên KHÔNG mất - gửi lại tin nhắn là chạy tiếp bình thường. Hay gặp khi '
        'hai người cùng chat trên một tài khoản Claude.'
    )
    en = (
        'This turn hit the moment the Claude sign-in was being refreshed, so it was cut off '
        'midway. The session is NOT lost - send the message again and it continues '
        'normally. This often happens when two people chat on one Claude account.'
    )
    return localefmt.chu(vi, en)


def _input_tokens(usage):
    keys = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')
    return sum((usage.get(key) or 0) for key in keys)


def _result_events(msg):
    usage = msg.usage or {}
    # Same narrow test as the auth_refresh_race flag: every result containing "already used" was
    # once taken for the race and a successful answer got replaced by the error notice.
    auth_race = _looks_like_refresh_race(msg.result or '', bool(msg.is_error))
    race_only = _race_with_login_kept(auth_race)
    _update_brain_lamp(msg.result or '', msg.is_error, race_only)
    resume_failed = is_lost_session(msg)
    extra = _ending_error(msg, resume_failed)
    events = [] if extra is None else [extra]
    session = None if resume_failed else msg.session_id
    events.append(
        {
            'type': 'final',
            'content': _race_notice() if race_only else (msg.result or ''),
            # Machine-readable, so background fallbacks need not read the text: a person can
            # just resend, but a background job cannot and has to move on to the next brain.
            'dua_token': race_only,
            'resume_failed': resume_failed,
            # A failed ending that still has text also comes out as `final`. Whoever needs to know
            # whether the turn really succeeded (the Resonance receipt) reads this flag.
            'is_error': bool(msg.is_error),
            'subtype': msg.subtype,
            # Ended by the token refresh race (narrow test in claude_token_gate.la_loi_tranh_lam_moi):
            # not an answer from the model, even when the CLI did not set is_error.
            'auth_refresh_race': auth_race,
            'session_id': session,
            'cost_usd': msg.total_cost_usd,
            'duration_ms': msg.duration_ms,
            'tokens_in': _input_tokens(usage),
            'tokens_out': usage.get('output_tokens') or 0,
        }
    )
    return events, session


def map_message(msg):
    """Translate one SDK message into (events in the engine contract, session id or None).

    No CLI or sign-in needed, so it can be tested offline."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, UserMessage

    routes = (
        (SystemMessage, lambda m: ([], _system_session(m.data or {}))),
        (AssistantMessage, lambda m: (_assistant_events(m.content), None)),
        (UserMessage, lambda m: (_tool_result_events(m.content), None)),
        (ResultMessage, _result_events),
    )
    for kind, translate in routes:
        if isinstance(msg, kind):
            return translate(msg)
    return [], None


_TASK_DONE_STATES = ('completed', 'failed', 'stopped', 'killed')


class _CompletionWatch:
    """Notices a finished answer when the CLI never sends its closing ResultMessage.

    Only one shape counts: the main thread ended a message with end_turn while no tool, hook or
    background task is still open. That starts a short grace timer (`deadline`); any other
    activity cancels it."""

    def __init__(self, grace):
        self._grace = grace
        self.deadline = None
        self.text = ''
        self.open_hooks = set()
        self.tasks = set()
        self.untracked_work = False
        # The streamed message currently being assembled (partial messages).
        self._live_id = None
        self._live_text = ''
        self._live_stop = None
        self._live_closed = False

    def _stop_timer(self):
        self.deadline = None

    def _start_timer(self, answer, tools_running, now):
        if (
            self._grace is not None
            and answer.strip()
            and not tools_running
            and not self.open_hooks
            and not self.tasks
            and not self.untracked_work
        ):
            self.text = answer
            self.deadline = now + self._grace

    def _on_system(self, subtype, data):
        if subtype.startswith('hook_'):
            self._stop_timer()
            hook_id = data.get('hook_id')
            if not hook_id:
                self.untracked_work = True  # an unnamed hook cannot be paired with its end
            elif subtype == 'hook_started':
                self.open_hooks.add(hook_id)
            elif subtype == 'hook_response':
                self.open_hooks.discard(hook_id)
        elif subtype.startswith('task_'):
            self._stop_timer()
            task_id = data.get('task_id')
            state = data.get('status') or (data.get('patch') or {}).get('status')
            if not task_id:
                self.untracked_work = True
            elif state in _TASK_DONE_STATES:
                self.tasks.discard(task_id)
            else:
                self.tasks.add(task_id)
        elif subtype == 'status' and data.get('status'):
            self._stop_timer()  # e.g. the history is being compacted

    def _on_stream(self, streamed, tools_running, now):
        event = streamed.event or {}
        kind = event.get('type')
        if kind == 'ping':
            return
        self._stop_timer()
        if streamed.parent_tool_use_id:
            return  # a sub-agent's stream says nothing about the main answer
        if kind == 'message_start':
            self._live_id = (event.get('message') or {}).get('id')
            self._live_text, self._live_stop, self._live_closed = '', None, False
        elif kind == 'content_block_start':
            block = event.get('content_block') or {}
            if block.get('type') == 'text':
                self._live_text += block.get('text') or ''
        elif kind == 'content_block_delta':
            delta = event.get('delta') or {}
            if delta.get('type') == 'text_delta':
                self._live_text += delta.get('text') or ''
        elif kind == 'message_delta':
            self._live_stop = (event.get('delta') or {}).get('stop_reason')
        elif kind == 'message_stop':
            self._live_closed = True
            if self._live_stop == 'end_turn':
                self._start_timer(self._live_text, tools_running, now)

    def _on_message(self, message, is_assistant, text_type, tools_running, now):
        # The full AssistantMessage can arrive after the stream already closed that very message;
        # that repeat must not cancel the timer message_stop started.
        repeat = (
            is_assistant
            and self._live_closed
            and self._live_id
            and message.message_id == self._live_id
        )
        if not repeat or message.parent_tool_use_id:
            self._stop_timer()
        if message.parent_tool_use_id or not is_assistant:
            return  # sub-agent traffic and tool results never end the main answer
        if message.error:
            self._stop_timer()
        elif message.stop_reason == 'end_turn':
            pieces = [block.text or '' for block in message.content if isinstance(block, text_type)]
            self._start_timer(''.join(pieces), tools_running, now)

    def observe(self, msg, tools_running, now):
        from claude_agent_sdk import (
            AssistantMessage,
            StreamEvent,
            SystemMessage,
            TextBlock,
            UserMessage,
        )

        if isinstance(msg, SystemMessage):
            self._on_system(msg.subtype, msg.data or {})
        elif isinstance(msg, StreamEvent):
            self._on_stream(msg, tools_running, now)
        elif isinstance(msg, (AssistantMessage, UserMessage)):
            self._on_message(msg, isinstance(msg, AssistantMessage), TextBlock, tools_running, now)


def _allowlist_admits(tool_name, patterns):
    """fnmatch patterns ('mcp__naota__pos_*') plus the prefix form of claude's --allowedTools.

    A bare 'mcp__<server>' (no wildcard) admits every tool of that server. Without that branch
    the 'mcp__naota' pattern from mcp_hub.allow_patterns() matched nothing, and background lanes
    (kanban, loops) lost every MCP tool while the connectors were perfectly alive."""
    return any(_pattern_admits(tool_name, pattern) for pattern in patterns)


def _pattern_admits(tool_name, pattern):
    if tool_name == pattern or fnmatch.fnmatch(tool_name, pattern):
        return True
    whole_server = pattern.startswith('mcp__') and '*' not in pattern
    return whole_server and tool_name.startswith(f'{pattern}__')


def _as_sdk_tool(make_tool, spec, routes, mode, hooked):
    """Wrap one plugin tool as an SDK tool whose handler calls the Python route directly."""
    import plugins_host

    name = spec['fn']
    call = routes[name]['call']
    if hooked:
        call = plugins_host.wrap_with_hooks(name, call, mode, None)

    async def handler(args):
        result = await call(args or {})
        return {'content': [{'type': 'text', 'text': str(result)}]}

    schema = spec.get('schema') or {'type': 'object', 'properties': {}}
    return make_tool(name, spec.get('description') or name, schema)(handler)


def _turn_header():
    """(header name, key) that marks the hub calls of the running turn, or None outside a turn.

    No key means "nobody is talking", which must never break the turn, so errors only log."""
    try:
        import turn_context

        key = turn_context.issue_key()
    except Exception as exc:  # noqa: BLE001
        print(f'[sdk engine] khoá lượt lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)
        return None
    return (turn_context.HEADER, key) if key else None


_LIMIT_WORDS = re.compile(r'usage limit|limit reached|hết lượt|rate limit', re.I)


async def _first_result(client, result_type):
    """Connect, send the one-word ping and wait for its closing result (None if none comes)."""
    await client.connect()
    await client.query('Reply with the single word: warm')
    async for reply in client.receive_response():
        if isinstance(reply, result_type):
            return reply


def _ping_report(result):
    """What warm_ping returns for the ResultMessage it got (or None)."""
    if result is None:
        return {'ok': False, 'reason': 'no result'}
    said = str(getattr(result, 'result', '') or '')
    if getattr(result, 'is_error', False):
        hit_limit = bool(_LIMIT_WORDS.search(said))
        return {'ok': False, 'reason': said[:200] or 'API error', 'limit': hit_limit}
    usage = getattr(result, 'usage', None) or {}
    return {
        'ok': True,
        'cache_read': int(usage.get('cache_read_input_tokens') or 0),
        'cache_write': int(usage.get('cache_creation_input_tokens') or 0),
        'output': int(usage.get('output_tokens') or 0),
    }


class _TurnLimits:
    """The watchdog caps of one turn, read when it starts. None means no cap."""

    def __init__(self):
        # Silence in the middle of an answer. Off by default (see tran_watchdog): silence is not
        # a hang, and cutting a healthy turn loses both the work and the tokens.
        self.idle = tran_watchdog('NAOTA_CLAUDE_IDLE_TIMEOUT', '0')
        # A tool that started and has not returned yet. This measures something real: a child
        # process is alive out there. One hour, so a command waiting on input or a locked file
        # cannot hold the session forever.
        self.tool = tran_watchdog('NAOTA_CLAUDE_TOOL_TIMEOUT', '3600')
        # Waiting for the very first event. Long conversations make it slow (big context to
        # reload, thinking before the first word, sometimes compaction), so also off by default.
        self.first = tran_watchdog('NAOTA_CLAUDE_FIRST_TIMEOUT', '0')
        # Main model said end_turn with no tool open, but the closing ResultMessage may never come.
        # Only this state gets a short wait; plain text, tool_use or a sub-agent answer do not.
        self.result = tran_watchdog('NAOTA_CLAUDE_RESULT_TIMEOUT', '30')


class ClaudeSDK:
    """Claude through the Agent SDK, Naota's only Claude engine (built by claude_cli.claude_engine)."""

    def __init__(self, system_prompt=None, cwd=None, tag='chat', allowed_tools=None, model=None):
        self.system_prompt = system_prompt
        self.cwd = cwd or os.getcwd()
        self.session_id = None
        self.tag = tag
        self.allowed_tools = allowed_tools
        self.model = model
        self.mcp_config = None
        self.mcp_strict = False
        self.disallowed_tools = None
        self.max_wall_s = None
        # Thinking depth (low|medium|high|xhigh|max), set by `main._cli_do_sau`. None passes
        # nothing and Claude Code keeps its own default.
        self.effort = None
        # Both set by _apply_mcp: the permission level (suggest|auto|full) that in-process plugins
        # enforce, and the brain being worked on, handed to plugins as context.
        self.naota_mode = None
        self.naota_vault = None
        # Tool gate id of a gated Team step (team_gate.py). When set, a PreToolUse hook refuses an
        # outside action before it runs unless the owner approved that exact call; hooks still
        # fire under bypassPermissions.
        self.team_gate = None
        # True sends the system prompt bare, without the claude_code preset. The token-saving path
        # depends on it: its prompt is a few hundred tokens, and the preset would put Claude Code's
        # full prompt back and eat the whole saving.
        self.system_prompt_raw = False
        self._tmp_files = []  # temporary system prompt files, removed after each query
        # The last lines `claude` printed on stderr, so a startup timeout can quote why it stuck.
        # Cleared at the start of every query.
        self._stderr_tail = collections.deque(maxlen=40)
        # Whether this turn attached the Naota tool hub (None = not known yet); set by _options.
        self._hub_attached = None

    def _on_stderr(self, line):
        """Receive one stderr line of the `claude` process.

        Without a callback the SDK lets `claude` inherit the server's stderr, so every line lands
        in the log. With one, the SDK pipes stderr to us, so it is printed again here to keep
        that trail."""
        shown = (line or '').rstrip('\r\n')
        if shown.strip():
            self._stderr_tail.append(shown[:300])
            print(f'[claude stderr] {shown}', file=sys.stderr)

    def _startup_diagnosis(self, t_start):
        """Evidence for a startup timeout: did `claude` reach the hub, and what did it print.

        Gathering evidence must never hide the original error, so failures return None."""
        with contextlib.suppress(Exception):
            return {
                'hub_attached': self._hub_attached is not False,
                'hub': hub_trace.since(t_start),
                'stderr': list(self._stderr_tail),
            }
        return None

    def is_available(self) -> bool:
        if not _SDK_OK:
            return False
        profile = getattr(self, 'trial_profile', None)
        if profile is not None:
            return os.path.isfile(profile.pin['cli_path'])
        import claude_cli

        return claude_cli.find_claude_cli() is not None

    def reset_session(self):
        self.session_id = None

    async def _permission_gate(self, tool_name, input_data, context):
        """can_use_tool for the safe background mode: a real per-call allowlist (see _allowlist_admits)."""
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        granted = self.allowed_tools or []
        admitted = _allowlist_admits(tool_name, granted)
        why = '' if admitted else 'ngoài whitelist chế độ nền an toàn'
        _log_tool_decision(self.tag, tool_name, admitted, why)
        if admitted:
            return PermissionResultAllow()
        # Say plainly that this is the background session's permission fence, not a broken
        # connector: without it the agent once concluded "OAuth is dead, re-auth needed" and told
        # the user something false.
        refusal = (
            f"Tool '{tool_name}' bị chặn bởi rào quyền phiên nền an toàn: phiên "
            f'này chỉ được dùng {", ".join(granted)}.'
        )
        if tool_name.startswith('mcp__'):
            refusal += (
                ' Kết nối MCP/connector KHÔNG hỏng - đừng thử đăng nhập lại hay chẩn '
                'đoán OAuth. Việc này cần quyền rộng hơn thì báo lại người giao việc.'
            )
        return PermissionResultDeny(message=refusal)

    def _plugins_server(self, only=None):
        """An in-process MCP server made of the plugin tools (plugins_host), or None when there are none.

        The SDK engine calls the Python handlers directly instead of going through the HTTP hub.
        min_mode is enforced inside the routes of plugin_tools(mode), and pre/post hooks wrap the
        calls as on the hub. `only` is the set of tool names a gated session was granted
        (plugins_host.grant_patterns); every other plugin tool stays out."""
        import plugins_host
        from claude_agent_sdk import create_sdk_mcp_server, tool as make_tool

        mode = (self.naota_mode or 'full').strip().lower()
        # The vault only tells a plugin which brain it works in (image-chatgpt saves into that
        # brain's attachments/). It comes explicitly from _apply_mcp, never guessed from cwd: chat
        # once ran with cwd at the project root and the guess went wrong there. Vault-private
        # plugins are still not loaded (scope_vault=False), as before.
        specs, routes = plugins_host.plugin_tools(mode, self.naota_vault, scope_vault=False)
        specs = [spec for spec in specs if only is None or spec['fn'] in only]
        if not specs:
            return None
        # has_tool_hooks/wrap_with_hooks do not know scope_vault yet, so they get vault None: their
        # default scope_vault=True would otherwise load the vault-private plugins after all.
        hooked = plugins_host.has_tool_hooks(None)
        tools = [_as_sdk_tool(make_tool, spec, routes, mode, hooked) for spec in specs]
        return create_sdk_mcp_server('naota-plugins', tools=tools)

    @staticmethod
    def _gan_khoa_luot(servers):
        """Add this turn's key (X-Naota-Turn) to the hub entry, so the hub's pre/post_tool_call hooks
        know who is talking (see turn_context).

        Done per query because it runs inside the turn and every query builds a NEW client; the
        config file is shared by every turn of the brain and must never carry a turn key."""
        hub = servers.get('naota')
        headers = hub.get('headers') if isinstance(hub, dict) else None
        # Only a hub entry that already sends headers gets the key; anything else stays as it is.
        stamp = _turn_header() if isinstance(headers, dict) else None
        if stamp is None:
            return servers
        name, key = stamp
        return {**servers, 'naota': {**hub, 'headers': {**headers, name: key}}}

    @staticmethod
    def _with_plugin_server(table, plugins):
        merged = {**(table or {}), 'naota-plugins': plugins}
        hub = merged.get('naota')
        if isinstance(hub, dict) and hub.get('headers') is not None:
            # Ask the hub to drop its own plugin group so the model never sees the same tool twice.
            merged['naota'] = {**hub, 'headers': {**hub['headers'], 'X-Naota-No-Plugins': '1'}}
        return merged

    def _mcp_servers(self):
        """(mcp_servers for the options, strict).

        Reads the config file written by _apply_mcp into a dict and adds the in-process plugin
        server. A gated fork (allowed_tools) stays as isolated as the CLI: only the config file
        (usually no MCP at all) and no plugin server, apart from tools its allowlist names one by
        one (a Kanban "image" job, a workflow step with `tools:`); the allowlist and the
        permission gate still stop everything else."""
        table = None
        if self.mcp_config:
            loaded = self._read_mcp_config()
            if loaded is None:
                # Unreadable here: hand claude the raw path and let it try.
                return str(self.mcp_config), self.mcp_strict
            table = self._gan_khoa_luot(loaded)
        plugins = None
        if not self.allowed_tools:
            plugins = self._plugin_server_or_none(None)
        else:
            import plugins_host

            granted = plugins_host.granted_plugin_tools(self.allowed_tools)
            if granted:
                plugins = self._plugin_server_or_none(granted)
        if plugins is not None:
            table = self._with_plugin_server(table, plugins)
        return table, self.mcp_strict

    def _read_mcp_config(self):
        """The server table of the mcp_config file, or None when the file cannot be read."""
        try:
            with open(self.mcp_config, encoding='utf-8') as fh:
                return dict(json.load(fh).get('mcpServers') or {})
        except Exception as exc:
            print(f'[sdk engine] đọc mcp_config lỗi ({exc}) - truyền path thô', file=sys.stderr)
            return None

    def _plugin_server_or_none(self, granted):
        try:
            return self._plugins_server(granted)
        except Exception as exc:
            problem = f'{type(exc).__name__}: {exc}'
            print(f'[sdk engine] plugin in-process lỗi: {problem}', file=sys.stderr)
            return None

    def _write_sysprompt_file(self, text):
        """Write the system prompt to a temp file for --append-system-prompt-file and return its
        path; query() removes it afterwards."""
        import tempfile

        naming = {'suffix': '.txt', 'prefix': 'naota-sysprompt-'}
        try:
            folder = STATE_DIR / 'tmp'
            os.makedirs(folder, exist_ok=True)
            handle, prompt_path = tempfile.mkstemp(dir=str(folder), **naming)
        except Exception:
            handle, prompt_path = tempfile.mkstemp(**naming)  # the system temp folder will do
        with os.fdopen(handle, 'w', encoding='utf-8') as fh:
            fh.write(text)
        self._tmp_files.append(prompt_path)
        return prompt_path

    def _cleanup_tmp(self):
        leftovers, self._tmp_files = self._tmp_files, []
        for path in leftovers:
            with contextlib.suppress(Exception):
                os.unlink(path)

    @staticmethod
    def _sweep_stale_tmp(max_age_s=3600):
        """Remove prompt files left by a turn that crashed or was killed before its cleanup.

        Best effort: only files older than max_age_s, every error ignored."""
        with contextlib.suppress(Exception):
            cutoff = time.time() - max_age_s
            # A missing folder simply globs to nothing.
            for leftover in (STATE_DIR / 'tmp').glob('naota-sysprompt-*.txt'):
                with contextlib.suppress(Exception):
                    if leftover.stat().st_mtime < cutoff:
                        leftover.unlink()

    @staticmethod
    def _completion_signals(kw, fields):
        """Ask for hook events and partial messages, which _CompletionWatch needs.

        Only when the binary in use really supports both flags: an older CLI that does not show
        running hooks must never lead us to conclude the turn is over."""
        if 'include_hook_events' in fields and 'include_partial_messages' in fields:
            with contextlib.suppress(Exception):
                import claude_cli

                chosen = kw.get('cli_path')
                flags = ('--include-hook-events', '--include-partial-messages')
                if (
                    chosen
                    and chosen == claude_cli.find_claude_cli()
                    and all(claude_cli.co_co(flag) for flag in flags)
                ):
                    kw['include_hook_events'] = kw['include_partial_messages'] = True

    def _system_prompt_options(self, kw, fields):
        """The system prompt goes through a FILE (--append-system-prompt-file), not the command line.

        On Windows a command line over 32767 characters makes CreateProcess fail; Python reports
        FileNotFoundError and the SDK mislabels it "Claude Code not found at ...\\_bundled\\claude.exe".
        Naota's prompt (CLAUDE.md plus many brain notes) easily passes that size. An SDK without
        extra_args falls back to inline, which only suits short prompts."""
        preset = {'type': 'preset', 'preset': 'claude_code'}
        prompt = self.system_prompt
        kw['system_prompt'] = preset
        if prompt and self.system_prompt_raw:
            # Bare, no preset: the token-saving path. Still the real `claude` binary.
            kw['system_prompt'] = prompt
        elif prompt and 'extra_args' in fields:
            kw['extra_args'] = {'append-system-prompt-file': self._write_sysprompt_file(prompt)}
        elif prompt:
            kw['system_prompt'] = {**preset, 'append': prompt}

    @staticmethod
    def _auth_env():
        """Extra environment for API key mode (ANTHROPIC_API_KEY), empty on the subscription."""
        try:
            import claude_auth

            return claude_auth.env_cho_cli()
        except Exception as exc:  # noqa: BLE001 - a broken setting must not break the chat turn
            print(
                f'[sdk engine] không đọc được chế độ auth: {type(exc).__name__}: {exc}',
                file=sys.stderr,
            )
            return {}

    def _denied_tools(self):
        """disallowed_tools plus the memory guard (Naota Core spec 13, 14).

        The learning switch is a hard rule for Claude Code too. It writes files natively, not
        through the hub, so the guard goes in as deny rules on its own tools."""
        denied = list(self.disallowed_tools or [])
        with contextlib.suppress(Exception):
            import memory_control

            rules = memory_control.claude_deny_rules(self.naota_vault)
            denied += [rule for rule in rules if rule not in denied]
        return denied

    def _hook_options(self, kw, fields):
        # A chat turn reads what the owner sends while it runs, after each tool call
        # (steer_inbox.py); so does a channel turn ("telegram:<chat>") whose gateway opened an inbox.
        if 'hooks' in fields and self._steer_on():
            with contextlib.suppress(Exception):
                from claude_agent_sdk import HookMatcher

                kw['hooks'] = {
                    'PostToolUse': [HookMatcher(matcher=None, hooks=[self._steer_hook])],
                    'PostToolUseFailure': [HookMatcher(matcher=None, hooks=[self._steer_hook])],
                }
        if 'hooks' in fields and self.team_gate:
            with contextlib.suppress(Exception):
                import claude_agent_sdk as sdk_types

                gate = sdk_types.HookMatcher(matcher=None, hooks=[self._team_gate_hook])
                kw['hooks'] = {**(kw.get('hooks') or {}), 'PreToolUse': [gate]}

    def _permission_options(self, kw):
        if not self.allowed_tools:
            # Same as `claude -p --dangerously-skip-permissions`: no prompts, and the machine's
            # settings are loaded (ambient MCP, CLAUDE.md, user config).
            kw['permission_mode'] = 'bypassPermissions'
            kw['setting_sources'] = ['user', 'project', 'local']
            return
        # Safe background mode: the allowlist passes on its own, every other tool reaches
        # _permission_gate and is refused. Filesystem settings stay unloaded, because an allow rule
        # in the user's settings could slip past the gate.
        kw['allowed_tools'] = list(self.allowed_tools)
        kw['permission_mode'] = 'default'
        kw['can_use_tool'] = self._permission_gate

    def _options(self):
        profile = getattr(self, 'trial_profile', None)
        if profile is not None:
            return profile.options(self)
        from claude_agent_sdk import ClaudeAgentOptions

        fields = getattr(ClaudeAgentOptions, '__dataclass_fields__', {})
        kw = {'cwd': self.cwd}
        # Which binary runs: the Node build installed on the machine, preferred over the Bun
        # binary bundled in the SDK. The SDK's own lookup tries `_bundled/claude` before PATH, and
        # Bun needs the `getrandom` syscall (kernel 3.17+). On older kernels (old Synology NAS
        # at 3.10, ancient VPS kernels, some CI) Bun panics with errno 38, aborts, and the SDK
        # reports "Command failed with exit code -6" while the Node `claude` in the same box
        # works fine. Everything else in Naota (auth, native MCP, status checks) already calls
        # the machine's `claude`, so the bundled copy is only the fallback for machines without
        # the CLI. `tim_binary` rather than shutil.which, because background processes on macOS
        # get a minimal PATH that misses Homebrew/nvm installs (see claude_cli._THU_MUC_BIN_THEM).
        # A PATH pointing back at the bundled Bun binary is refused here too.
        if 'cli_path' in fields:
            chosen = (os.environ.get('NAOTA_CLAUDE_CLI') or '').strip()
            if not chosen:
                try:
                    from claude_cli import tim_binary

                    chosen = tim_binary('claude') or ''
                except Exception:
                    chosen = ''
            if chosen and '_bundled' not in chosen.replace('\\', '/'):
                kw['cli_path'] = chosen
        self._completion_signals(kw, fields)
        self._system_prompt_options(kw, fields)
        # The SDK caps one stdio message at 1 MB by default; a tool returning an image (video
        # frames, screenshots) overflows it and ends in SDKJSONDecodeError.
        if 'max_buffer_size' in fields:
            kw['max_buffer_size'] = 32 * 1024 * 1024
        # Collect `claude`'s stderr so a startup timeout can name its cause (see `_on_stderr`).
        if 'stderr' in fields:
            kw['stderr'] = self._on_stderr
        # API key mode: MERGE with os.environ, never replace it. The SDK hands this dict straight
        # to the child, and an environment holding only the key has no PATH or HOME, so the
        # process dies before it says hello.
        auth_env = self._auth_env()
        if auth_env and 'env' in fields:
            kw['env'] = {**os.environ, **auth_env}
        if self.model:
            kw['model'] = self.model
        # Thinking depth uses Claude Code's real `--effort` flag instead of "think harder" words in
        # the prompt: the SDK's scale matches Naota's (low|medium|high|xhigh|max) so the top two
        # levels really differ, no prompt tokens are spent on it, and no odd sentence gets stuck
        # to the user's message. `main._cli_do_sau` checks `claude --help` for the flag first and
        # this checks the SDK field, because an unknown CLI flag fails the whole turn.
        if self.effort and 'effort' in fields:
            kw['effort'] = self.effort
        # main._cli_fast sets Fast mode for a chat turn. Every other run (loops, reminders, bots)
        # states fastMode false, so a /fast saved in the user's ~/.claude/settings.json cannot make
        # background work run, and bill, fast.
        if 'settings' in fields:
            kw['settings'] = getattr(self, 'fast_settings', None) or '{"fastMode": false}'
        if self.session_id:
            kw['resume'] = self.session_id
        mcp_table, strict = self._mcp_servers()
        # A startup timeout needs to know whether the hub was attached at all, so it does not blame
        # a hub that was never there. A raw path (unreadable config) counts as attached.
        self._hub_attached = isinstance(mcp_table, str) or (
            bool(mcp_table) and 'naota' in mcp_table
        )
        if mcp_table is not None:
            kw['mcp_servers'] = mcp_table
            if strict:
                kw['strict_mcp_config'] = True
        denied = self._denied_tools()
        if denied:
            kw['disallowed_tools'] = denied
        self._hook_options(kw, fields)
        self._permission_options(kw)
        return ClaudeAgentOptions(**kw)

    @staticmethod
    def pre_tool_hooks_supported() -> bool:
        """Can this SDK refuse a tool call before it runs (PreToolUse hooks)? A gated Team step needs it."""
        with contextlib.suppress(Exception):
            import claude_agent_sdk as current

            if _SDK_OK and hasattr(current, 'HookMatcher'):
                option_fields = getattr(current.ClaudeAgentOptions, '__dataclass_fields__', {})
                return 'hooks' in option_fields
        return False

    async def _team_gate_hook(self, input_data, tool_use_id, context):
        """PreToolUse of a gated Team step: an outside action is refused before it runs and recorded
        as the step's approval request. Fails closed: an error here refuses the call."""
        data = input_data or {}
        name = str(data.get('tool_name') or '')
        try:
            import team_gate

            approved, reason = await asyncio.to_thread(
                team_gate.native_check, self.team_gate, name, data.get('tool_input') or {}
            )
        except Exception as exc:  # noqa: BLE001
            approved = False
            reason = f'Naota không kiểm được quyền của lời gọi này ({type(exc).__name__}), đã chặn.'
        if approved:
            return {}
        _log_tool_decision(self.tag, name, False, 'chờ chủ nhóm duyệt')
        decision = {
            'hookEventName': 'PreToolUse',
            'permissionDecision': 'deny',
            'permissionDecisionReason': reason,
        }
        return {'hookSpecificOutput': decision}

    def _steer_on(self) -> bool:
        """Does this turn read what the owner sends midway? Web chat turns always; a channel turn
        only when its gateway opened an inbox (bot_gateway._turn; customer bots do not).
        Background forks and loops never."""
        tag = str(self.tag or '')
        if tag.startswith('chat:'):
            return True
        if not tag.startswith('telegram:'):
            return False
        with contextlib.suppress(Exception):
            import steer_inbox

            inbox = steer_inbox.INBOX
            return inbox.running(steer_inbox.current_sid())
        return False

    async def _steer_hook(self, input_data, tool_use_id, context):
        """PostToolUse: hand the turn what the owner sent meanwhile, as extra context the model reads
        before its next step. Main thread only: a sub-agent's tool call carries agent_id."""
        data = input_data or {}
        note = None
        with contextlib.suppress(Exception):
            if not data.get('agent_id'):
                import steer_inbox

                inbox = steer_inbox.INBOX
                note = inbox.take_note_for_tag(self.tag)
                if not note and str(self.tag or '').startswith('telegram:'):
                    # A channel turn is keyed by its gateway, not by the engine tag.
                    note = inbox.take_note_current()
        if note:
            event = data.get('hook_event_name') or 'PostToolUse'
            return {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': note}}
        return {}

    async def warm_ping(self, timeout_s: float = 120.0) -> dict:
        """One tool-less request forked from this chat's Claude session, so the provider re-reads the
        cached prefix and keeps it alive (cache_keepwarm.py).

        Same options as the chat turn, so the prefix is byte-identical; a fork that is not saved
        leaves the conversation untouched; every tool is refused and only one turn is allowed.
        Never raises. Returns {ok, cache_read, cache_write, output} or {ok: False, reason, limit?}."""
        if not self.session_id:
            return {'ok': False, 'reason': 'no Claude session yet'}
        if not self.is_available():
            return {'ok': False, 'reason': 'claude-agent-sdk not ready'}
        try:
            import claude_cli

            needed = ('--no-session-persistence', '--fork-session')
            if not all(claude_cli.co_co(flag) for flag in needed):
                why = 'this claude version cannot fork a session without saving it'
                return {'ok': False, 'reason': why}
            from claude_agent_sdk import ClaudeSDKClient, PermissionResultDeny, ResultMessage
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'reason': f'{type(exc).__name__}: {exc}'}

        async def refuse_tools(tool_name, input_data, context):
            return PermissionResultDeny(message='Naota keep-warm ping: no tools')

        client = None
        try:
            options = await asyncio.to_thread(self._options)
            options.resume = self.session_id
            options.fork_session = True
            extra = dict(getattr(options, 'extra_args', None) or {})
            extra['no-session-persistence'] = None
            options.extra_args = extra
            options.can_use_tool = refuse_tools
            options.max_turns = 1
            client = ClaudeSDKClient(options=options)
            result = await asyncio.wait_for(_first_result(client, ResultMessage), timeout=timeout_s)
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'reason': f'{type(exc).__name__}: {str(exc)[:200]}'}
        finally:
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.disconnect()
            self._cleanup_tmp()
        return _ping_report(result)

    @staticmethod
    async def _queue_for_token_refresh():
        """Wait in line only right when the token is about to expire: two turns refreshing at once
        leave the second with "refresh token was already used" and a false lost sign-in. Outside
        that narrow window it returns at once. See claude_token_gate."""
        with contextlib.suppress(Exception):
            import claude_token_gate

            note = await claude_token_gate.xep_hang()
            if note:
                print(f'[claude token] xếp hàng làm mới: {note}', file=sys.stderr)

    @staticmethod
    async def _send_prompt(client, prompt):
        if not isinstance(prompt, list):
            await client.query(prompt)
            return

        # A turn with IMAGES: `prompt` is a list of Anthropic content blocks. The SDK then takes a
        # stream of messages instead of a string; send exactly ONE user message carrying them.
        async def single_message(blocks=prompt):
            message = {'role': 'user', 'content': blocks}
            yield {'type': 'user', 'message': message, 'parent_tool_use_id': None}

        await client.query(single_message())

    def _adopt_session(self, sid):
        if sid != self.session_id and self.naota_vault:
            # Project label for the Token page: the raw log only knows the cwd, which is the
            # project root in every session, so record which brain this one belongs to.
            with contextlib.suppress(Exception):
                import session_brain

                session_brain.record(sid, self.naota_vault)
        self.session_id = sid

    async def query(self, prompt):
        if not self.is_available():
            yield {
                'type': 'error',
                'content': localefmt.chu(
                    'claude-agent-sdk chưa sẵn sàng (pip install claude-agent-sdk '
                    '+ cài/đăng nhập Claude Code CLI).',
                    'claude-agent-sdk is not ready (pip install claude-agent-sdk '
                    '+ install/sign in to the Claude Code CLI).',
                ),
            }
            return
        from claude_agent_sdk import ClaudeSDKClient, ResultMessage

        limits = _TurnLimits()
        self._sweep_stale_tmp()  # prompt files left by an earlier turn that crashed
        setup_profile = getattr(self, 'trial_profile', None)
        client_factory = getattr(setup_profile, 'create_client', None)
        # A client from the trial profile keeps its verified process environment exactly; its own
        # initialize timeout and lifetime stay bounded separately. Ordinary clients get the
        # raised startup cap first.
        init_limit = ap_tran_khoi_dong() if client_factory is None else None
        self._stderr_tail.clear()  # keep only this turn's lines
        event_loop = asyncio.get_running_loop()
        # Built off the event loop: it reads the MCP config, loads every plugin (importing its code
        # the first time) and writes the prompt file, which used to freeze every open page for that
        # long (loop_watch caught it). `to_thread` copies the context variables, so the per-turn hub
        # key still lands.
        options = await asyncio.to_thread(self._options)
        grace = limits.result if getattr(options, 'include_hook_events', False) else None
        completion = _CompletionWatch(grace)
        # The trial profile may build the client with its own transport. A failure there must
        # surface before connect/query: falling back would skip that transport's boundary.
        client = (
            ClaudeSDKClient(options=options) if client_factory is None else client_factory(options)
        )
        began = time.time()
        open_tools = 0  # tool calls whose result has not come back yet
        got_first = False  # whether any event arrived yet (decides which cap applies)
        try:
            await self._queue_for_token_refresh()
            await client.connect()
            _track(client, self.tag, event_loop)
            profile = getattr(self, 'trial_profile', None)
            if profile is not None:
                await profile.before_query()
            await self._send_prompt(client, prompt)
            replies = client.receive_response().__aiter__()
            while True:
                limit, reason = self._next_wait(
                    limits, open_tools, got_first, completion.deadline, event_loop.time(), began
                )
                try:
                    reply = await asyncio.wait_for(replies.__anext__(), timeout=limit)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    if reason == 'finish':
                        print(
                            f'[claude completion] tag={self.tag} session={self.session_id} '
                            f'end_turn without result after {limits.result}s',
                            file=sys.stderr,
                        )
                        # Keep the answer and the thread. No made-up token counts or cost, and the
                        # prompt is not sent again (a mail tool may already have run).
                        yield {
                            'type': 'final',
                            'content': completion.text,
                            'session_id': self.session_id,
                            'completion_recovered': True,
                        }
                        break
                    with contextlib.suppress(Exception):
                        await client.interrupt()
                    yield {'type': 'error', 'content': self._timeout_message(reason, limits)}
                    break
                got_first = True
                if profile is None:
                    events, sid = map_message(reply)
                else:
                    events = profile.observe(reply)
                    sid = getattr(reply, 'session_id', None)
                if sid:
                    self._adopt_session(sid)
                for event in events:
                    kind = event['type']
                    if kind == 'tool_call':
                        open_tools += 1
                    elif kind == 'tool_result':
                        open_tools = max(0, open_tools - 1)
                    elif event.get('resume_failed'):
                        self.session_id = None  # a dead id would trap the next turn as well
                    yield event
                completion.observe(reply, open_tools, event_loop.time())
                if isinstance(reply, ResultMessage):
                    break
        except Exception as exc:
            yield self._failure_event(exc, init_limit, began)
        finally:
            _untrack(client)
            with contextlib.suppress(Exception):
                await client.disconnect()
            self._cleanup_tmp()  # this turn's temporary system prompt file

    def _failure_event(self, exc, init_limit, started):
        """The error event for an exception that ended the turn."""
        diagnosis = None
        if 'Control request timeout: initialize' in str(exc):
            # Startup timeout: collect the evidence (did claude reach the hub, what did it print)
            # so the message names the real culprit, and log it in full for later.
            diagnosis = self._startup_diagnosis(started)
            waited = time.time() - started
            print(
                f'[claude init timeout] tag={self.tag} sau={waited:.0f}s chan_doan={diagnosis}',
                file=sys.stderr,
            )
        event = {'type': 'error', 'content': loi_de_hieu(exc, init_limit, diagnosis)}
        if getattr(self, 'trial_profile', None) is not None:
            code = getattr(exc, 'status_code', None)
            event['error_type'] = type(exc).__name__
            event['status_code'] = code if type(code) is int else None
        return event

    def _next_wait(self, limits, tools_running, got_first, due, now, started):
        """(seconds to wait or None, why), the same watchdog as the CLI engine.

        The cap and its reason are fixed together: any cap may be "no limit", so working the
        reason back out at timeout time leads to the wrong message (and once to int(None) blowing
        up mid-chat). `due` is the completion watch's deadline on the loop clock `now`; the
        wall-clock cap of background forks counts from `started`."""
        if tools_running > 0:
            limit, reason = limits.tool, 'tool'
        elif got_first:
            limit, reason = limits.idle, 'idle'
        else:
            limit, reason = limits.first, 'first'
        shorter = []
        if due is not None:
            shorter.append((max(0.0, due - now), 'finish'))
        if self.max_wall_s:
            shorter.append((max(1.0, self.max_wall_s - (time.time() - started)), 'wall'))
        for left, why in shorter:
            if limit is None or left < limit:
                limit, reason = left, why
        return limit, reason

    def _timeout_message(self, reason, limits):
        """The error line for a watchdog cap that ran out, chosen by the reason fixed with it."""
        if reason == 'wall':
            cap = int(self.max_wall_s)
            vi = f'Fork vượt trần {cap}s - đã dừng (cap wall-clock nền).'
            en = f'Fork went over the {cap}s limit - stopped (background wall-clock cap).'
        elif reason == 'tool':
            cap = int(limits.tool)
            vi = (
                f'Tool chạy quá {cap}s chưa xong - đã dừng để tránh treo server. (tăng '
                'NAOTA_CLAUDE_TOOL_TIMEOUT nếu tác vụ thật sự dài hơn, đặt 0 để bỏ hẳn trần)'
            )
            en = (
                f'A tool ran over {cap}s without finishing - stopped to avoid hanging the '
                'server. (raise NAOTA_CLAUDE_TOOL_TIMEOUT if the job really takes longer, '
                'set 0 to remove the limit)'
            )
        elif reason == 'first':
            cap = int(limits.first)
            vi = (
                f'Claude chưa trả lời gì sau {cap}s - đã dừng để tránh treo server. Hay gặp '
                'khi hội thoại đã rất dài: lượt đầu phải nạp lại toàn bộ ngữ cảnh nên lâu. '
                'Mở hội thoại mới thường hết ngay. (NAOTA_CLAUDE_FIRST_TIMEOUT=0 để bỏ hẳn '
                'trần này)'
            )
            en = (
                f'Claude had not answered after {cap}s - stopped to avoid hanging the server. '
                'Common when the conversation is very long: the first turn must reload the '
                'whole context, which is slow. A new conversation usually fixes it. '
                '(NAOTA_CLAUDE_FIRST_TIMEOUT=0 removes this limit)'
            )
        else:
            cap = int(limits.idle)
            vi = (
                f'Claude đang trả lời rồi im {cap}s - đã dừng để tránh treo server. '
                '(NAOTA_CLAUDE_IDLE_TIMEOUT=0 để bỏ hẳn trần này)'
            )
            en = (
                f'Claude went silent for {cap}s mid-answer - stopped to avoid hanging the '
                'server. (NAOTA_CLAUDE_IDLE_TIMEOUT=0 removes this limit)'
            )
        return localefmt.chu(vi, en)
