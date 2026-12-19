"""Trang Công cụ, phần "công cụ tuỳ chọn": thứ Naota dùng được nhưng không đóng sẵn vào bản cài.

Hiện có trình duyệt để Naota tự kiểm thử giao diện (và tai nghe offline). Lý do tách thành một
tầng riêng chứ không gói thẳng vào ảnh: xem `server/optional_tools.py`.

Xác thực theo đúng luật trang Gói (`routes/packs.py`): cài công cụ là tải mã lạ về máy rồi chạy, nên
đường này đòi PHIÊN ĐĂNG NHẬP THẬT và KHÔNG nhận API token. "Tự động tải một trình duyệt về máy
chủ" đúng là loại việc không nên có đường nào khác để gọi."""

import asyncio
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import localefmt
import optional_tools

router = APIRouter()

# Chờ bao lâu sau khi khởi động mới tự tải trình duyệt, để không tranh tài nguyên lúc server lên.
_AUTO_INSTALL_DELAY_S = 60


@dataclass
class ToolsDeps:
    co_phien: Callable[[Request], bool]
    lam_moi_hub: Callable[[], None]


_DEPS: Optional[ToolsDeps] = None
# Giữ tham chiếu mạnh tới task tải lúc khởi động, kẻo bộ gom rác thu mất.
_TASKS: set = set()


def _sign_in_required() -> JSONResponse:
    message = localefmt.chu('cần đăng nhập', 'sign-in required')
    return JSONResponse({'ok': False, 'error': message}, status_code=401)


def _answer(result: dict):
    """Kết quả của optional_tools: ok thì trả thẳng, không ok thì kèm mã 400."""
    if result.get('ok'):
        return result
    return JSONResponse(result, status_code=400)


async def _tool_id(request: Request) -> str:
    body = await request.json()
    return str(body.get('id') or 'browser')


async def _install_after_delay() -> None:
    await asyncio.sleep(_AUTO_INSTALL_DELAY_S)
    try:
        outcome = await optional_tools.auto_install_browser(on_ready=_DEPS.lam_moi_hub)
    except Exception as err:  # noqa: BLE001 - nút ở trang Công cụ vẫn còn để cài tay
        outcome = f'error: {type(err).__name__}: {err}'
    print(f'[cong-cu] automatic browser download: {outcome}', file=sys.stderr)


def register(app, deps: ToolsDeps):
    global _DEPS
    _DEPS = deps
    # Dọn thư viện playwright mà model ChatGPT Web (đã gỡ) bỏ lại. Xoá cả trăm MB file nhỏ mất vài
    # giây, nên chạy ở thread riêng cho server khỏi phải chờ lúc khởi động.
    cleanup = threading.Thread(
        target=optional_tools.don_thu_vien_cu, daemon=True, name='naota-don-pylibs'
    )
    cleanup.start()

    @app.on_event('startup')
    async def _auto_install_browser_on_start():
        """Máy chưa có trình duyệt thì tự được tải một cái ở nền, không cần bấm nút.

        Đặt ở hook khởi động chứ không gọi trong `register()`: test import main.py mà không chạy
        app, và test không bao giờ được tải trình duyệt thật."""
        task = asyncio.create_task(_install_after_delay())
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)

    @router.get('/tools/optional')
    async def tools_list(request: Request):
        if _DEPS.co_phien(request):
            # Chạy ở thread phụ: trạng thái đi dò các thư mục đã cài (tai offline cỡ 1 GB) để báo
            # dung lượng, và trang hỏi lại mỗi 2 giây trong lúc cài.
            listing = await asyncio.to_thread(optional_tools.danh_sach)
            return {'ok': True, 'tools': listing}
        return _sign_in_required()

    @router.post('/tools/optional/install')
    async def tools_install(request: Request):
        """Bắt đầu tải ở NỀN rồi trả về ngay.

        Tải cả trăm MB mà giữ kết nối HTTP chờ xong thì trình duyệt tự ngắt giữa chừng, người dùng
        lại tưởng hỏng. Màn hình hỏi tiến độ bằng cách gọi lại GET /tools/optional."""
        if _DEPS.co_phien(request):
            return _answer(optional_tools.bat_dau_cai(await _tool_id(request)))
        return _sign_in_required()

    @router.post('/tools/optional/remove')
    async def tools_remove(request: Request):
        if _DEPS.co_phien(request):
            removed = optional_tools.go(await _tool_id(request))
            if removed.get('ok'):
                # Gỡ xong thì hub nạp lại danh sách công cụ cho khỏi trỏ vào thứ đã mất.
                _DEPS.lam_moi_hub()
            return _answer(removed)
        return _sign_in_required()

    app.include_router(router)
    return router
