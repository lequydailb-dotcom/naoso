"""Hook PreToolUse giữ mọi lượt Claude Code tránh xa các file bí mật của Naota.

Cố ý nằm ở module riêng: `claude_sdk_engine.py` bị ghim từng byte vào đúng mã nguồn mà đường trial
native đã được kiểm định (docs/superpowers/evidence/2026-10-25-m5-native-qualification-cli310.json),
nên giống claude_bg_wait.py và các lớp bọc trong claude_cli.py, file này bọc `ClaudeSDK._options` từ
bên ngoài thay vì sửa nó. `claude_cli` cài nó ở chỗ dựng mọi engine Claude (chat, loop, nhắc việc, bot,
Teams).

Hook hỏi secret_guard.check_tool ở mọi lời gọi tool (Bash, Read, Edit, Write, Grep, Glob...), ở mọi
mức quyền, và từ chối lời gọi chạm tới settings.json trong thư mục trạng thái, .secret_key, phiên,
token, nhật ký bảo mật hay đăng nhập gói. Mỗi lần từ chối được ghi vào nhật ký bảo mật. Bước Team có
cổng giữ hook PreToolUse riêng của nó: hook này được thêm bên cạnh. Hồ sơ trial đã kiểm định
(`trial_profile`) tự dựng options và không bị đụng tới."""

from __future__ import annotations

_MARK = '_naota_secret_hook'


def _deny(reason: str) -> dict:
    decision = {
        'hookEventName': 'PreToolUse',
        'permissionDecision': 'deny',
        'permissionDecisionReason': reason,
    }
    return {'hookSpecificOutput': decision}


async def secret_guard_hook(input_data, tool_use_id, context):
    """PreToolUse: từ chối lời gọi đọc hay ghi một file bí mật của Naota.

    Chính bộ kiểm có lỗi thì cho qua: đây là dây báo động đặt thêm trên các rào khác, không bao giờ là
    rào duy nhất."""
    request = input_data or {}
    try:
        import secret_guard

        tool_name = str(request.get('tool_name') or '')
        tool_input = request.get('tool_input') or {}
        hit = secret_guard.check_tool(tool_name, tool_input)
    except Exception:  # noqa: BLE001
        return {}
    if not hit:
        return {}
    secret_guard.note_blocked(f'claude:{tool_name}', hit, str(tool_input)[:80])
    return _deny(secret_guard.refusal(hit))


def _has_guard(matchers) -> bool:
    return any(secret_guard_hook in (getattr(entry, 'hooks', None) or []) for entry in matchers)


def add_to_options(opts):
    """Thêm hook vào ClaudeAgentOptions đã dựng, đứng trước mọi hook PreToolUse đã có. Trả `opts`."""
    if opts is None or not hasattr(opts, 'hooks'):
        return opts
    from claude_agent_sdk import HookMatcher

    hooks = dict(getattr(opts, 'hooks', None) or {})
    existing = list(hooks.get('PreToolUse') or [])
    if _has_guard(existing):
        return opts
    hooks['PreToolUse'] = [HookMatcher(matcher=None, hooks=[secret_guard_hook]), *existing]
    opts.hooks = hooks
    return opts


def install() -> bool:
    """Bọc ClaudeSDK._options một lần; gọi lại không sao. False khi SDK đã cài không có hook PreToolUse.

    Chỉ xét lớp ngoài cùng: lớp bọc nào khác cài sau thì hook này bọc lại lên trên, để luôn ở ngoài."""
    import claude_sdk_engine as eng

    sdk = eng.ClaudeSDK
    if getattr(sdk._options, _MARK, False):
        return True
    if not sdk.pre_tool_hooks_supported():
        return False
    inner = sdk._options

    def _options(self):
        built = inner(self)
        if getattr(self, 'trial_profile', None) is not None:
            return built
        try:
            return add_to_options(built)
        except Exception:  # noqa: BLE001 - bộ kiểm không bao giờ được chặn một lượt bắt đầu
            return built

    setattr(_options, _MARK, True)
    _options.__wrapped__ = inner
    sdk._options = _options
    return True
