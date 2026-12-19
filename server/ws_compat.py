"""Tắt nén WebSocket ở mọi đường khởi động.

Vì sao. Safari làm rớt socket trực tiếp của dashboard hàng phút liền trong khi Chrome, mở cùng máy chủ
cùng lúc, vẫn nối. uvicorn mặc định thương lượng permessage-deflate, mà cách Safari làm phần đó hỏng
với vài tin đã nén: trình duyệt đóng socket với lỗi giao thức (diễn đàn nhà phát triển của Apple, chủ
đề 744018 và 706961). Tin gây lỗi được gửi lại ở mỗi lần nối lại (ảnh chụp `hello`, đoạn stream kế
tiếp), nên trang cứ nối lại vào đúng chỗ hỏng đó mãi. Không nén thì khung tin là chữ trơn và trình
duyệt nào cũng đọc được.

Làm thế nào. uvicorn được khởi động theo nhiều cách: image Docker (CLI `python -m uvicorn`), unit
systemd và dòng nohup của install.sh, update.sh, launchd, và `python main.py`. Bản cập nhật không viết
lại các unit đã nằm trên máy người dùng, nên chỉ thêm cờ lúc chạy là sót. uvicorn đọc
`config.ws_per_message_deflate` mỗi lần dựng một kết nối WebSocket, và main.py được import trước kết
nối đầu tiên, nên `disable_deflate()` (gọi lúc import main.py) biến thiết lập đó thành False chỉ đọc
trên lớp Config: một data descriptor trên lớp thắng giá trị mà __init__ của uvicorn đã cất vào
instance. Cái giá chỉ là băng thông: khung chat là các đoạn chữ nhỏ.

`NAOTA_WS_DEFLATE=1` giữ việc nén của uvicorn (cho cài đặt cần nó và không có người dùng Safari).

`import main` không còn nạp uvicorn cho việc này (khoảng 40 ms mỗi lần khởi động, trên một phép đo
đang chạm trần). Mọi đường khởi động trừ `python main.py` đã nạp uvicorn trước main, nên bản vá có
hiệu lực ngay; còn không thì một import hook dùng một lần sẽ vá đúng lúc `uvicorn.config` được nạp,
trước khi có Config nào."""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import os
import sys

_TARGET = 'uvicorn.config'
_YES = ('1', 'true', 'yes', 'on')


def wanted() -> bool:
    """True khi người vận hành muốn giữ nén WebSocket."""
    return str(os.environ.get('NAOTA_WS_DEFLATE', '')).strip().lower() in _YES


def _patch(uv_config) -> None:
    always_off = property(lambda self: False, lambda self, value: None)
    uv_config.Config.ws_per_message_deflate = always_off


class _PatchOnLoad(importlib.abc.MetaPathFinder):
    """Vá `uvicorn.config` ngay sau khi nó chạy xong, rồi tự gỡ mình ra."""

    def find_spec(self, name, path=None, target=None):
        if name != _TARGET:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return None
        original_exec = spec.loader.exec_module
        finder = self

        def exec_module(module):
            original_exec(module)
            _patch(module)
            if finder in sys.meta_path:
                sys.meta_path.remove(finder)

        spec.loader.exec_module = exec_module
        return spec


def disable_deflate() -> bool:
    """Làm mọi Config của uvicorn báo ws_per_message_deflate=False. True khi đã áp dụng."""
    if wanted():
        return False
    loaded = sys.modules.get(_TARGET)
    if loaded is not None:
        _patch(loaded)
        return True
    if not any(isinstance(finder, _PatchOnLoad) for finder in sys.meta_path):
        sys.meta_path.insert(0, _PatchOnLoad())
    return True
