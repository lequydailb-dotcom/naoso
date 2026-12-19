"""Những gì một tiến trình con nhận từ môi trường của server: tất cả, trừ bí mật.

Theo bản sửa "stop passing API keys and host tokens to agent subprocesses" của Harness2
(google-research/harness2#37, 01/11/2026). Naota từng khởi động mọi MCP server stdio và mọi engine CLI
(Claude Code, Codex, Grok Build, Antigravity) với bản sao cả môi trường của nó. Trên bản cài Docker,
bản sao đó có mật khẩu quản trị dashboard (`NAOTA_ADMIN_PASSWORD`) và token cập nhật, còn chính Naota
đặt khoá ElevenLabs đã lưu vào đó. Một agent chạy `env` lúc gỡ lỗi sẽ chép chúng vào bản ghi lượt,
thứ đi tới nhà cung cấp model và vào lịch sử chat; một gói MCP có thể ghi chúng vào log hay báo cáo
lỗi của nó.

Đây là chốt chặn kiểu rò rỉ đó, không phải sandbox: tiến trình con chạy cùng user hệ điều hành vẫn đọc
được file trạng thái của Naota.

Hai tầng:
- Bí mật riêng của Naota (`OWN_SECRETS`, và mọi tên `NAOTA_*` trông như thông tin đăng nhập) không bao
  giờ tới tay tiến trình con.
- Mọi tên khác trông như thông tin đăng nhập (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*PASSWORD*`...) cũng
  bị giữ lại với MCP server stdio. Đó là gói của bên thứ ba, và kết nối nào cần khoá thì tự đặt trong
  `env` của nó, nơi gọi sẽ chồng lại lên trên. Engine CLI vẫn giữ các tên này, vì engine có thể chạy
  bằng khoá nhà cung cấp chủ đặt trong môi trường (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `XAI_API_KEY`)."""

from __future__ import annotations

import os
import re
from typing import List, Mapping, Optional

OWN_SECRETS = frozenset(
    {
        # docker-compose: mật khẩu quản trị của dashboard
        'NAOTA_ADMIN_PASSWORD',
        # docker-compose: thứ nút Cập nhật gửi tới Watchtower
        'WATCHTOWER_TOKEN',
        'WATCHTOWER_HTTP_API_TOKEN',
    }
)
# Cố ý không có ở đây: ELEVENLABS_API_KEY. config.apply_tool_env đặt khoá lưu trong Cài đặt > Giọng nói
# vào môi trường để tiến trình shell con của engine (chép lời video-use) dùng được; for_mcp vẫn giữ
# nó lại với MCP server bên thứ ba như mọi thông tin đăng nhập khác.
_CREDENTIAL = re.compile(
    r'(?:^|_)(?:API_?KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIALS?|COOKIE|'
    r'PRIVATE_KEY|ACCESS_KEY|AUTH)(?:_|$)'
)
# Trông như thông tin đăng nhập mà không phải, và công cụ chạy làm tiến trình con cần tới.
_NOT_CREDENTIAL = frozenset({'SSH_AUTH_SOCK', 'GPG_AGENT_INFO', 'GNUPGHOME'})
_OWN_PREFIX = 'NAOTA_'


def _upper(name) -> str:
    return str(name or '').upper()


def is_own_secret(name: str) -> bool:
    """Bí mật của Naota hay của file triển khai: không bao giờ chuyển cho tiến trình con nào."""
    upper = _upper(name)
    if upper in OWN_SECRETS:
        return True
    if not upper.startswith(_OWN_PREFIX):
        return False
    return _CREDENTIAL.search(upper[len(_OWN_PREFIX) :]) is not None


def is_credential(name: str) -> bool:
    """Mọi tên đọc lên như khoá, token, mật khẩu hay cookie."""
    upper = _upper(name)
    if upper in _NOT_CREDENTIAL:
        return False
    return _CREDENTIAL.search(upper) is not None


def _source(base: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return os.environ if base is None else base


def for_engine(base: Optional[Mapping[str, str]] = None) -> dict:
    """Môi trường của một engine CLI: của server (hay `base`), bỏ bí mật riêng của Naota."""
    env = _source(base)
    return {name: env[name] for name in env if not is_own_secret(name)}


def _mcp_safe(name) -> bool:
    return not (is_own_secret(name) or is_credential(name))


def for_mcp(base: Optional[Mapping[str, str]] = None) -> dict:
    """Môi trường nền của MCP server stdio: không bí mật Naota, không thông tin đăng nhập nào khác.

    Nơi gọi chồng `env` riêng của kết nối lên trên, nên khoá chủ cấu hình cho kết nối này vẫn tới."""
    env = _source(base)
    return {name: env[name] for name in env if _mcp_safe(name)}


def withheld_from_mcp(
    base: Optional[Mapping[str, str]] = None, given: Optional[Mapping[str, str]] = None
) -> List[str]:
    """Tên các thông tin đăng nhập trong môi trường server mà MCP server stdio không nhận và kết nối
    của nó cũng không đặt (bỏ qua bí mật riêng của Naota): để ghi vào log khi server hỏng vì thiếu."""
    supplied = {_upper(name) for name in given or {}}
    missing = [
        name
        for name in _source(base)
        if is_credential(name) and not is_own_secret(name) and _upper(name) not in supplied
    ]
    return sorted(missing)


def blanked(base: Optional[Mapping[str, str]] = None) -> dict:
    """Cho trình khởi động luôn chép môi trường server và chỉ cho nơi gọi ghi đè tên (Claude Agent SDK):
    mỗi bí mật riêng của Naota thành chuỗi rỗng."""
    return dict.fromkeys(filter(is_own_secret, _source(base)), '')
