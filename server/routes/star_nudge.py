"""Hai route của lời mời tặng sao GitHub trên dashboard; phần quyết định nằm ở star_nudge.py.

- `POST /star-nudge/check {reason}`: dashboard báo một khoảnh khắc (heart, work, load, manual).
  Server đáp có mời hay không, mời bằng câu nào, kèm số sao thật và mốc kế tiếp. Lần mời được
  ghi ngay ở đây (giờ hiện, mốc đã ăn mừng), nên hai thiết bị mở cùng lúc không mời trùng.
- `POST /star-nudge/action {action}`: chủ bấm một trong opened, later, dismiss, never, done.

Trạng thái lưu trong settings.json (khối `star_nudge`), mọi thiết bị của chủ máy dùng chung."""

import asyncio
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import star_nudge


# Đọc toàn bộ settings / ghi một phần settings, trả về bản đã gộp.
SettingsReader = Callable[[], dict]
SettingsWriter = Callable[[dict], dict]


@dataclass
class StarNudgeDeps:
    """Những thứ main.py đưa vào: đọc/ghi settings, đọc kho hội thoại, thư mục trạng thái, phiên bản."""

    version: Callable[[], str]
    state_dir: Path
    # SessionStore._read của kho hội thoại, để đếm mức dùng.
    read_sql: Callable[..., list]
    read_settings: SettingsReader
    update_settings: SettingsWriter


_DEPS: Optional[StarNudgeDeps] = None


def _load_state() -> dict:
    stored = (_DEPS.read_settings() or {}).get('star_nudge')
    return star_nudge.trang_thai(stored)


def _save_state(state: dict) -> None:
    _DEPS.update_settings({'star_nudge': state})


async def _field(request: Request, key: str) -> str:
    """Một trường chữ trong thân JSON; thân rỗng hay không phải object JSON thì coi là ''."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - thân rỗng hoặc không phải JSON
        payload = None
    if not isinstance(payload, dict):
        return ''
    return str(payload.get(key) or '')


def _bad_request(field: str) -> JSONResponse:
    return JSONResponse({'ok': False, 'error': field}, status_code=400)


async def _check(reason: str) -> dict:
    moment = time.time()
    current_version = _DEPS.version() or ''
    state = await asyncio.to_thread(_load_state)
    usage = await asyncio.to_thread(star_nudge.dem_dung, _DEPS.read_sql, moment)
    chosen = star_nudge.chon_khoanh_khac(state, reason, usage, current_version, moment)
    if not chosen:
        # Lần mở app đầu tiên từ khi có tính năng: lấy phiên bản đang chạy làm mốc, để chỉ lần
        # cập nhật SAU mới tính là "vừa có bản mới" (lần cài đầu không phải cập nhật).
        first_seen = reason == 'load' and state['seen_version'] != current_version
        if first_seen:
            await asyncio.to_thread(_save_state, dict(state, seen_version=current_version))
        return {'ok': True, 'show': False}
    kind, step = chosen
    shown = star_nudge.danh_dau_da_hien(state, kind, step, current_version, moment)
    await asyncio.to_thread(_save_state, shown)
    stars_file = Path(_DEPS.state_dir) / 'github_stars.json'
    stars = await asyncio.to_thread(star_nudge.so_sao, stars_file, moment)
    return dict(
        ok=True,
        show=True,
        kind=kind,
        n=step,
        url=star_nudge.REPO_URL,
        count=star_nudge.goi_sao(stars),
        state=state['state'],
    )


async def _act(action: str) -> dict:
    state = await asyncio.to_thread(_load_state)
    updated = star_nudge.ap_hanh_dong(state, action, time.time())
    await asyncio.to_thread(_save_state, updated)
    return {'ok': True, 'state': updated['state']}


def _build_router() -> APIRouter:
    routes = APIRouter()

    @routes.post('/star-nudge/check')
    async def star_check(http_request: Request):
        reason = await _field(http_request, 'reason')
        if reason in star_nudge.LY_DO:
            return await _check(reason)
        return _bad_request('reason')

    @routes.post('/star-nudge/action')
    async def star_action(http_request: Request):
        action = await _field(http_request, 'action')
        if action in star_nudge.HANH_DONG:
            return await _act(action)
        return _bad_request('action')

    return routes


def register(app, deps: StarNudgeDeps):
    """Gắn router vào app. Gọi đúng chỗ cố định trong main.py (route_table.json khoá thứ tự)."""
    global _DEPS
    _DEPS = deps
    mounted = _build_router()
    app.include_router(mounted)
    return mounted
