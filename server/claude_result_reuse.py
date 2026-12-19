"""Phần của Claude Code trong tool_result_reuse: bỏ sổ ghi kết quả lặp của một lượt khi Claude Code
nén hội thoại (17/11/2026).

Hub đưa cho lượt Claude Code một dòng tham chiếu thay cho bản lặp y hệt từng byte của một kết quả
tool Naota (tool_result_reuse, phần 3). Điều đó chỉ đúng khi bản trước còn nằm trong hội thoại của
Claude Code, mà Claude Code sẽ tóm tắt hội thoại khi nó dài. SDK báo việc đó qua hook PreCompact;
module này thêm một hook quên sổ ghi của lượt hiện tại, nên sau khi nén, mọi bản lặp lại được gửi
nguyên. Hook không đổi gì Claude Code thấy và không trả quyết định nào, nên không thể chặn hay sửa
một lần nén.

Cố ý để ngoài claude_sdk_engine.py: file đó phải giữ nguyên từng byte của mã nguồn native đã kiểm
định (tests/python/test_plan_limits.py, test_claude_cho_viec_nen_0453.py). Giống claude_secret_hook,
ở đây bọc ClaudeSDK._options một lần; claude_cli cài nó trước hook bí mật, vốn phải luôn là lớp bọc
ngoài cùng."""

from __future__ import annotations

_MARK = '_naota_result_reuse_hook'


async def compact_hook(input_data, tool_use_id, context):
    """PreCompact: quên sổ ghi kết quả tool lặp của lượt này. Không bao giờ chặn, không quyết định gì."""
    try:
        import tool_result_reuse

        tool_result_reuse.forget_current_turn()
    except Exception:  # noqa: BLE001 - chuyện tiết kiệm không được cản một lần nén
        return {}
    return {}


def _present(matchers) -> bool:
    return any(compact_hook in (getattr(entry, 'hooks', None) or []) for entry in matchers)


def add_to_options(opts):
    """Thêm hook PreCompact vào ClaudeAgentOptions đã dựng, đứng sau các hook đã có. Trả `opts`."""
    if opts is None or not hasattr(opts, 'hooks'):
        return opts
    from claude_agent_sdk import HookMatcher

    hooks = dict(getattr(opts, 'hooks', None) or {})
    existing = list(hooks.get('PreCompact') or [])
    if _present(existing):
        return opts
    hooks['PreCompact'] = [*existing, HookMatcher(matcher=None, hooks=[compact_hook])]
    opts.hooks = hooks
    return opts


def _wrapped_by_us(method) -> bool:
    """Lớp bọc của module này đã có ở đâu đó trong chuỗi chưa, dù các lớp bọc được cài theo thứ tự nào."""
    while method is not None:
        if getattr(method, _MARK, False):
            return True
        method = getattr(method, '__wrapped__', None)
    return False


def install() -> bool:
    """Bọc ClaudeSDK._options một lần; gọi lại không sao. False khi SDK đã cài không có hook."""
    import claude_sdk_engine as eng

    sdk = eng.ClaudeSDK
    if _wrapped_by_us(sdk._options):
        return True
    if not sdk.pre_tool_hooks_supported():
        return False
    inner = sdk._options

    def _options(self):
        built = inner(self)
        # Trial kiểm định chạy đúng options của nó, không thêm gì.
        if getattr(self, 'trial_profile', None) is not None:
            return built
        try:
            return add_to_options(built)
        except Exception:  # noqa: BLE001 - chuyện tiết kiệm không bao giờ được chặn một lượt bắt đầu
            return built

    setattr(_options, _MARK, True)
    _options.__wrapped__ = inner
    sdk._options = _options
    return True
