"""Keep Claude Code's own Write/Edit tools inside the brain when a run is below Full access.

Background jobs at the "auto" level (loops, reminders, Kanban work) start Claude Code with a tool
whitelist: Read, Write, Edit, Glob, Grep, LS and the hub. That whitelist only checks tool names.
Write and Edit are Claude Code's built-in tools and accept any path on the machine, while the
hub's guard for files that run or configure code (`mcp_hub._ghi_vung_bao_ve`) only covers the
hub's own `naota_write_file`. Text such a job reads (a web page, an email, a customer message)
could therefore steer it into writing `<brain>/Naota/loops/x.md` with `mode: full`, or
`<brain>/plugins/x/plugin.py`, and so reach Full access or Python inside the server.

This PreToolUse hook closes that gap on whitelisted runs below Full access. It refuses a write
that lands outside both the brain and the run's working folder, or on a path inside them that
runs or configures code (`team_gate.protected_rel`). The owner's chat and every Full-access run
are unaffected (no whitelist, or level `full`), and a gated Team step keeps its own hook.

As with claude_secret_hook.py, the hook is attached by wrapping `ClaudeSDK._options` from the
outside, because claude_sdk_engine.py must stay byte-identical to the source the native trial
path was qualified with."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

_MARK = '_naota_write_scope_hook'
_GUARDED_TOOLS = frozenset({'Write', 'Edit', 'MultiEdit', 'NotebookEdit'})
_PATH_FIELDS = ('file_path', 'notebook_path', 'path')
_PATH_ERRORS = (OSError, ValueError)

_WHY_UNREADABLE = 'không đọc được đường dẫn'
_WHY_PROTECTED = (
    'đây là nơi chứa mã chạy hoặc việc chạy toàn quyền '
    '(plugins/, Naota/, .claude, .git, cấu hình engine)'
)
_WHY_OUTSIDE = 'nằm ngoài bộ não và thư mục làm việc của việc này'


def _below_full(level: str) -> bool:
    """Whether a permission level resolves to anything less than Full access."""
    try:
        from mcp_catalog import effective_perm

        return effective_perm('full', level) != 'full'
    except Exception:  # noqa: BLE001 - without the catalog, only the literal 'full' counts
        return level != 'full'


def restricted(engine) -> bool:
    """True when the engine runs a whitelisted background job below Full access."""
    level = str(getattr(engine, 'naota_mode', None) or '').strip().lower()
    exempt = (
        not getattr(engine, 'allowed_tools', None)
        or bool(getattr(engine, 'team_gate', None))
        or level == 'gated'
    )
    # A whitelist with no level attached is the safe background lane, never Full access.
    return not exempt and (_below_full(level) if level else True)


def _resolved(candidate) -> Path | None:
    try:
        return Path(str(candidate)).expanduser().resolve()
    except _PATH_ERRORS:
        return None


def roots_of(engine) -> list:
    """The resolved brain folder and working folder of the engine, without duplicates."""
    roots = []
    for candidate in (getattr(engine, 'naota_vault', None), getattr(engine, 'cwd', None)):
        folder = _resolved(candidate) if candidate else None
        if folder is not None and folder not in roots:
            roots.append(folder)
    return roots


def _message(path: str, reason: str) -> str:
    return (
        f"Naota CHẶN ghi vào '{path}': {reason}. "
        'Việc này đang chạy dưới mức Toàn quyền nên chỉ ghi được file thường trong bộ não đang làm '
        'việc. Đây là rào bảo mật, không phải lỗi ổ đĩa hay sandbox. Ghi nội dung vào chỗ khác '
        'trong bộ não (ví dụ drafts/), hoặc đưa nội dung vào câu trả lời để chủ tự lưu.'
    )


def _target_path(tool_input) -> str:
    """The first non-empty path field of a write call, as text."""
    fields = tool_input if isinstance(tool_input, dict) else {}
    return next((str(fields[key]) for key in _PATH_FIELDS if fields.get(key)), '')


def _absolute(raw: str, roots: list, cwd) -> Path:
    """Resolve `raw`, anchoring a relative path at `cwd`, else the first root, else the process cwd."""
    target = Path(raw).expanduser()
    if not target.is_absolute():
        anchor = cwd or (roots[0] if roots else os.getcwd())
        target = Path(str(anchor)) / target
    return target.resolve()


def _judge(raw: str, roots: list, cwd) -> str:
    """The refusal for writing to `raw`, '' when it is an ordinary file inside a root."""
    try:
        target = _absolute(raw, roots, cwd)
    except _PATH_ERRORS:
        return _message(raw, _WHY_UNREADABLE)
    from team_gate import protected_rel

    base = next((folder for folder in roots if target.is_relative_to(folder)), None)
    if base is None:
        return _message(raw, _WHY_OUTSIDE)
    return _message(raw, _WHY_PROTECTED) if protected_rel(target.relative_to(base)) else ''


def refusal_for(tool_name: str, tool_input, roots: list, cwd=None) -> str:
    """The refusal text for this call, '' when it may go ahead. No engine or SDK involved."""
    raw = _target_path(tool_input) if tool_name in _GUARDED_TOOLS else ''
    # Not a write tool, or nothing to judge (Claude Code rejects a write without a path).
    return _judge(raw, roots, cwd) if raw else ''


def _marked(func):
    """Tag a callable as ours, so neither the hook nor the wrapper is ever added twice."""
    setattr(func, _MARK, True)
    return func


def _log_block(tool: str, tag: str) -> None:
    # Logging must never undo the refusal, so any failure here is ignored.
    with contextlib.suppress(Exception):
        from security_log import record

        record('agent_secret_blocked', detail=f'claude:{tool} write scope; {tag[:40]}')


def _deny(reason: str) -> dict:
    decision = {
        'hookEventName': 'PreToolUse',
        'permissionDecision': 'deny',
        'permissionDecisionReason': reason,
    }
    return {'hookSpecificOutput': decision}


def _checked(tool: str, payload: dict, roots: list, cwd) -> str:
    """`refusal_for`, failing closed: an error inside the check becomes a refusal."""
    try:
        return refusal_for(tool, payload.get('tool_input') or {}, roots, cwd)
    except Exception as exc:  # noqa: BLE001
        return (
            f'Naota không kiểm được đường dẫn ghi của lời gọi này ({type(exc).__name__}), đã chặn.'
        )


def make_hook(engine):
    """Build the PreToolUse callback for one engine (marked so it is never added twice)."""
    scope = roots_of(engine)
    cwd = getattr(engine, 'cwd', None)
    tag = str(getattr(engine, 'tag', '') or '')

    async def guard(payload, tool_use_id, context):
        """PreToolUse check for the write tools; every other tool passes untouched."""
        call = payload or {}
        tool = str(call.get('tool_name') or '')
        reason = _checked(tool, call, scope, cwd) if tool in _GUARDED_TOOLS else ''
        if reason:
            _log_block(tool, tag)
        return _deny(reason) if reason else {}

    return _marked(guard)


def _already_hooked(matchers: list) -> bool:
    return any(
        getattr(callback, _MARK, False)
        for matcher in matchers
        for callback in getattr(matcher, 'hooks', None) or []
    )


def add_to_options(engine, opts):
    """Put the hook first in built ClaudeAgentOptions for a restricted run; returns `opts`."""
    if opts is not None and hasattr(opts, 'hooks') and restricted(engine):
        import claude_agent_sdk

        by_event = dict(getattr(opts, 'hooks', None) or {})
        existing = list(by_event.get('PreToolUse') or [])
        if not _already_hooked(existing):
            first = claude_agent_sdk.HookMatcher(matcher=None, hooks=[make_hook(engine)])
            by_event['PreToolUse'] = [first, *existing]
            opts.hooks = by_event
    return opts


def _is_wrapped(method) -> bool:
    """Whether our wrapper sits anywhere in the `__wrapped__` chain of `method`."""
    link = method
    while link is not None and not getattr(link, _MARK, False):
        link = getattr(link, '__wrapped__', None)
    return link is not None


def install() -> bool:
    """Wrap `ClaudeSDK._options` once (idempotent). False when the SDK has no PreToolUse hooks."""
    import claude_sdk_engine

    sdk = claude_sdk_engine.ClaudeSDK
    if _is_wrapped(sdk._options):
        return True
    supported = bool(sdk.pre_tool_hooks_supported())
    if supported:
        inner = sdk._options

        def _options(self):
            built = inner(self)
            # A native trial run keeps exactly the options it was qualified with.
            if getattr(self, 'trial_profile', None) is not None:
                return built
            return add_to_options(self, built)

        _options.__wrapped__ = inner
        sdk._options = _marked(_options)
    return supported
