"""Claude in Chrome cho chat của chủ trên engine Claude Code.

Claude Code chỉ thêm các tool `mcp__claude-in-chrome__*` vào một lần chạy print-mode (thứ Agent SDK
khởi động) khi nhận `--chrome` hoặc CLAUDE_CODE_ENABLE_CFC=1: lựa chọn "Enabled by default" của
`/chrome` (`claudeInChromeDefaultEnabled` trong `.claude.json`) chỉ có tác dụng với `claude` chạy
tương tác. Vì thế chủ đã ghép extension và bật lựa chọn đó vẫn không có tool trình duyệt trong chat
Naota. Giờ Naota truyền `--chrome` cho lượt chat của chủ khi lựa chọn đó bật và `claude` này biết cờ
đó. Đo trên Claude Code 2.1.340, không trình duyệt, không extension: 20 tool xuất hiện, khởi động
không lâu hơn, còn với khoá API hay đăng nhập `setup-token` thì CLI lặng lẽ không thêm gì.

Cố ý nằm trong module riêng: `claude_sdk_engine.py` bị ghim từng byte vào đúng mã nguồn mà đường
trial native đã được kiểm định, nên giống claude_secret_hook.py, ở đây bọc `ClaudeSDK._options` từ bên
ngoài. Chỉ `main._cli_chrome` bật `chrome`; bot khách, lần chạy có cổng và trial kiểm định không bao
giờ mang cờ này."""

from __future__ import annotations

import json
import os
from pathlib import Path

_MARK = '_naota_chrome'
_SETTING = 'claudeInChromeDefaultEnabled'


def _config_file() -> Path:
    custom = (os.environ.get('CLAUDE_CONFIG_DIR') or '').strip()
    folder = Path(custom).expanduser() if custom else Path.home()
    return folder / '.claude.json'


def default_on() -> bool:
    """ "Enabled by default" trong `/chrome` của Claude Code có bật không, và `claude` này có biết
    `--chrome` không. Tắt khi file cấu hình không có hay không đọc được, nên máy chưa từng cài Chrome
    không thấy gì khác."""
    try:
        settings = json.loads(_config_file().read_text(encoding='utf-8')) or {}
        enabled = settings.get(_SETTING) is True
    except (OSError, ValueError, AttributeError):
        return False
    if not enabled:
        return False
    import claude_cli

    return claude_cli.co_co('--chrome')


def _wants_chrome(eng, opts) -> bool:
    if not getattr(eng, 'chrome', False) or getattr(eng, 'allowed_tools', None):
        return False
    if not hasattr(opts, 'extra_args'):
        return False
    return (getattr(eng, 'naota_mode', None) or 'full') == 'full'


def add_to_options(eng, opts):
    """Thêm `--chrome` vào options đã dựng khi `eng.chrome` bật, lượt chạy ở quyền đầy đủ và không có
    cổng. Tool trình duyệt không phải tool của hub, nên lượt "suggest" hay "auto" không được có.
    Trả lại `opts`."""
    if _wants_chrome(eng, opts):
        flags = dict(getattr(opts, 'extra_args', None) or {})
        flags['chrome'] = None
        opts.extra_args = flags
    return opts


def _already_wrapped(method) -> bool:
    layer = method
    while layer is not None:
        if getattr(layer, _MARK, False):
            return True
        layer = getattr(layer, '__wrapped__', None)
    return False


def install() -> bool:
    """Bọc ClaudeSDK._options một lần; gọi lại cũng không sao."""
    import claude_sdk_engine as eng

    sdk = eng.ClaudeSDK
    if _already_wrapped(sdk._options):
        return True
    inner = sdk._options

    def _options(self):
        built = inner(self)
        if getattr(self, 'trial_profile', None) is not None:
            return built
        try:
            return add_to_options(self, built)
        except Exception:  # noqa: BLE001 - tool trình duyệt không bao giờ được chặn một lượt bắt đầu
            return built

    setattr(_options, _MARK, True)
    _options.__wrapped__ = inner
    sdk._options = _options
    return True
