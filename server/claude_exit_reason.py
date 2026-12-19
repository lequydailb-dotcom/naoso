"""Show the reason ``claude`` printed on exit instead of the SDK's "Check stderr output for details".

If the ``claude`` process quits with a non-zero code before sending a result, claude-agent-sdk raises
``ProcessError("Command failed with exit code N", stderr="Check stderr output for details")``. That stderr text is a
fixed placeholder: the SDK passes the real stderr lines to the caller's callback and keeps none of them.
``ClaudeSDK`` does gather those lines (``_stderr_tail``) but quoted them only on a start-up timeout, so the chat
showed a bare "SDK engine: ProcessError: Command failed with exit code 1" with "Error output: Check stderr output
for details" and nothing to act on (customer report, 12/11/2026). Measured on Claude Code 2.1.322 with SDK
0.2.172, four causes produce exactly that message, each visible in ``_stderr_tail``:

- Naota runs as root: "--dangerously-skip-permissions cannot be used with root/sudo privileges for security
  reasons";
- an invalid MCP config: "Error: Invalid MCP configuration:" with the detail on the next line;
- a flag this ``claude`` does not know: "error: unknown option '--...'";
- a bad ``--settings`` value: "Error: Settings file not found: ...".

This is a separate module deliberately. ``claude_sdk_engine.py`` must stay byte-identical to the source the native
trial path was qualified against, so, like claude_secret_hook.py, this wraps ``ClaudeSDK.query`` from the outside.
``claude_cli`` installs it wherever it builds a Claude engine, which covers chat, Telegram, loops, reminders and
Kanban work. ``claude_warm`` runs its own loop and calls ``rewrite`` directly.
"""

from __future__ import annotations

import re

_WRAPPED_FLAG = '_naota_exit_reason'
_PLACEHOLDER = 'check stderr output for details'
_EXIT_CODE = re.compile(r'exit code:?\s*(-?\d+)', re.I)
_KEEP_LINES = 3
_LINE_LIMIT = 200
# quoted lines reach the user, and long dashes are banned there (they also trip text-to-speech)
_DASHES = str.maketrans({'\u2014': '-', '\u2013': '-'})

# (text found in stderr, Vietnamese explanation, English explanation); the first match wins
_KNOWN_CAUSES = (
    (
        'cannot be used with root/sudo',
        'Claude Code từ chối chạy vì Naota đang chạy bằng tài khoản root: ở mức Toàn quyền nó không cho '
        'bỏ qua bước hỏi quyền dưới root. Chạy Naota bằng một tài khoản thường; hoặc nếu máy này dành '
        'riêng cho Naota (VPS, container) thì thêm dòng IS_SANDBOX=1 vào file .env của Naota rồi khởi '
        'động lại.',
        'Claude Code refused to run because Naota runs as root: at Full access it will not skip '
        'permission prompts under root. Run Naota as a regular user; or, if this machine is dedicated '
        "to Naota (a VPS, a container), add the line IS_SANDBOX=1 to Naota' .env file and restart.",
    ),
    (
        'invalid mcp configuration',
        'Claude Code không khởi động được vì cấu hình nguồn dữ liệu (MCP) gửi cho nó không hợp lệ. Mở '
        'trang Kết nối, xem lại nguồn vừa thêm hoặc vừa sửa rồi gửi lại tin nhắn.',
        'Claude Code could not start because the data source (MCP) configuration it was given is '
        'invalid. Open the Connections page, review the source just added or edited, then send the '
        'message again.',
    ),
    (
        'unknown option',
        'Claude Code trên máy không hiểu một tuỳ chọn Naota gửi, thường vì bản đang cài đã cũ. Cập '
        'nhật Claude Code (lệnh `claude update`) rồi gửi lại tin nhắn.',
        'The Claude Code on this machine does not know an option Naota passed, usually because the '
        'installed version is old. Update Claude Code (`claude update`), then send the message again.',
    ),
)
_NO_REASON_VI = (
    ' Nó không in ra lý do nào. Chạy thử lệnh `claude` trong terminal của máy đang chạy Naota để '
    'xem lỗi, hoặc gửi log của server cho người hỗ trợ.'
)
_NO_REASON_EN = (
    ' It printed no reason. Run `claude` in a terminal on the machine running Naota to see the '
    'error, or send the server log to support.'
)


def is_bare_exit(text) -> bool:
    """Whether this is the SDK's exit-code error without any reason of its own."""
    return _PLACEHOLDER in str(text or '').lower()


def _quoted_stderr(stderr_lines) -> list:
    """The last few non-empty stderr lines, trimmed and with long dashes replaced."""
    kept = [str(line).strip().translate(_DASHES) for line in stderr_lines or ()]
    return [line[:_LINE_LIMIT] for line in kept if line][-_KEEP_LINES:]


def _cause_text(stderr_text: str, code: str) -> tuple:
    for needle, vi, en in _KNOWN_CAUSES:
        if needle in stderr_text:
            return vi, en
    return (
        f'Claude Code dừng với mã thoát {code} trước khi trả lời.',
        f'Claude Code stopped with exit code {code} before answering.',
    )


def explain(text, stderr_lines=()):
    """The sentence to show in place of the bare exit-code error, or None when ``text`` is a different error.

    It leads with the conclusion, because a bot's "last turn FAILED" card shows only the first 160 characters."""
    if not is_bare_exit(text):
        return None
    import localefmt

    found = _EXIT_CODE.search(str(text))
    code = found.group(1) if found else '?'
    quoted = _quoted_stderr(stderr_lines)
    vi, en = _cause_text(' '.join(quoted).lower(), code)
    if quoted:
        joined = ' | '.join(quoted)
        vi = f'{vi} Claude Code in ra: "{joined}"'
        en = f'{en} Claude Code printed: "{joined}"'
    else:
        vi, en = vi + _NO_REASON_VI, en + _NO_REASON_EN
    return localefmt.chu(vi, en)


def rewrite(ev, stderr_lines=()):
    """``ev`` with a bare exit-code error replaced by the explained one. Every other event is returned unchanged,
    including a lost thread (``resume_failed``), which callers handle by priming a fresh one."""
    try:
        if not isinstance(ev, dict) or ev.get('type') != 'error' or ev.get('resume_failed'):
            return ev
        explained = explain(ev.get('content'), stderr_lines)
    except Exception:  # noqa: BLE001 - rewording an error must never lose the error
        return ev
    if not explained:
        return ev
    return {**ev, 'content': explained}


def install() -> bool:
    """Wrap ``ClaudeSDK.query`` once (calling again is harmless). A qualified trial profile keeps the SDK wording."""
    import claude_sdk_engine as eng

    sdk_class = eng.ClaudeSDK
    if getattr(sdk_class.query, _WRAPPED_FLAG, False):
        return True
    inner_query = sdk_class.query

    async def query(self, prompt):
        events = inner_query(self, prompt)
        try:
            async for ev in events:
                if getattr(self, 'trial_profile', None) is None:
                    ev = rewrite(ev, getattr(self, '_stderr_tail', ()))
                yield ev
        finally:
            await events.aclose()

    setattr(query, _WRAPPED_FLAG, True)
    query.__wrapped__ = inner_query
    sdk_class.query = query
    return True
