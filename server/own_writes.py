"""Những file chính server ghi lại bên trong bộ não, để bước team không bị đổ lỗi vì chúng.

Bước team có cổng kiểm sẽ lấy dấu các file chạy hay cấu hình mã trong thư mục của nó
(team_gate.protect_snapshot) và dừng lại chờ chủ khi một file đổi. Có những file Naota tự ghi: phần
cài engine đặt mục hub vào `<brain>/.agents/mcp_config.json` (Antigravity) và `<brain>/.grok/config.toml`
(Grok), và một thành viên khác của cùng team có thể khởi động việc cài đó giữa chừng bước. Lần ghi
đó không phải của bước.

Mọi lần ghi như vậy đi qua `server_write(path)`, nơi ghi chữ ký file trước và sau thành một mắt xích
sau -> trước. `settled(path, before, now)` lần ngược các mắt xích từ chữ ký hiện tại và trả lời từ
`before` tới giờ có phải chỉ server ghi hay không. Ai khác sửa thì chuỗi đứt: lần ghi sau của server
nối ngược về chữ ký lạ đó chứ không về ảnh chụp, nên bước vẫn bị dừng. Điều này quan trọng vì các
hàm ghi gộp vào file sẵn có (giữ mục chúng không thêm): mục một agent lén chèn vào vẫn sống sót qua
lần ghi lại và vẫn phải được báo."""

from __future__ import annotations

import contextlib
import os
import threading

MAX_PATHS = 500
MAX_LINKS = 32

_GUARD = threading.Lock()
# đường dẫn đã chuẩn hoá -> {chữ ký sau: chữ ký trước}; thứ tự chèn là thứ tự cũ tới mới.
_LINKS: dict = {}


def _key(path) -> str:
    raw = str(path)
    try:
        return os.path.normcase(os.path.realpath(raw))
    except Exception:  # noqa: BLE001
        return raw


def signature(path) -> tuple | None:
    """(size, mtime_ns), đúng dạng team_gate.protect_snapshot giữ; None khi file không có."""
    try:
        info = os.stat(str(path))
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def _drop_oldest(table: dict, keep: int) -> None:
    while len(table) > keep:
        del table[next(iter(table))]


def record(path, before: tuple | None, after: tuple | None) -> None:
    if before != after:
        key = _key(path)
        with _GUARD:
            chain = _LINKS.pop(key, None) or {}
            chain[after] = before
            _drop_oldest(chain, MAX_LINKS)
            # Chèn lại ở cuối, nên đường dẫn lâu không đụng tới bị bỏ trước.
            _LINKS[key] = chain
            _drop_oldest(_LINKS, MAX_PATHS)


@contextlib.contextmanager
def server_write(path):
    """Bọc một lần server tự ghi (hay xoá) `path`."""
    start = signature(path)
    try:
        yield
    finally:
        record(path, start, signature(path))


def _walk_back(chain: dict, start):
    """Các chữ ký trước đó, lần ngược từ `start` theo mắt xích; dừng khi hết hoặc gặp vòng."""
    visited = set()
    step = start
    while step in chain and step not in visited:
        visited.add(step)
        step = chain[step]
        yield step


def settled(path, before: tuple | None, now: tuple | None) -> bool:
    """True khi đi từ `before` tới `now` chỉ qua các lần server ghi."""
    if before == now:
        return True
    with _GUARD:
        chain = dict(_LINKS.get(_key(path)) or {})
    return any(earlier == before for earlier in _walk_back(chain, now))


def clear() -> None:
    """Chỉ dùng trong test."""
    with _GUARD:
        _LINKS.clear()
