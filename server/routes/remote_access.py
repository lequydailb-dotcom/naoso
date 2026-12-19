"""Settings page switch that puts Naota on the Internet (Cloudflare Tunnel or Tailscale serve).

remote_tunnel.py runs the tunnel. Here we only read the submitted form, refuse unless the caller is a
real signed-in browser and an admin password exists, then store the settings the supervisor follows."""

import asyncio
from dataclasses import dataclass
from collections.abc import Callable

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse

import config as cfgmod
import localefmt
import remote_tunnel


@dataclass
class RemoteAccessDeps:
    """Hooks from main.py.

    `browser_session_error(request)` gives back a 403 response for anything but a signed-in browser
    (an API token alone must never expose the machine), or None. main.py passes _doi_phien_that."""

    browser_session_error: Callable[[Request], JSONResponse | None]


# Refusals the enable route can give: (Vietnamese, English, HTTP status, extra JSON flags).
_REFUSALS = {
    'no_password': (
        'Đặt mật khẩu đăng nhập trước (Cài đặt, mục Tài khoản), rồi mới mở Naota ra Internet.',
        'Set a login password first (Settings, Account), then open Naota to the Internet.',
        409,
        {'need_password': True},
    ),
    'bad_mode': ('Chế độ không hợp lệ.', 'Unknown mode.', 400, {}),
    'no_tailscale': (
        'Máy này chưa cài Tailscale. Cài Tailscale, đăng nhập, rồi bấm Bật lại.',
        'Tailscale is not installed on this computer. Install it, sign in, then turn this on again.',
        409,
        {'need_tailscale': True},
    ),
    'tailscale_signed_out': (
        'Tailscale trên máy này chưa đăng nhập hoặc đang tắt. Mở app Tailscale để đăng nhập trước.',
        'Tailscale on this computer is signed out or off. Open the Tailscale app and sign in first.',
        409,
        {'need_tailscale_login': True},
    ),
    'token_unreadable': (
        'Không tìm thấy token trong nội dung vừa dán. Hãy dán cả dòng lệnh Cloudflare đưa, '
        'hoặc chuỗi bắt đầu bằng eyJ.',
        'No tunnel token found in what you pasted. Paste the whole command Cloudflare shows, '
        'or the string starting with eyJ.',
        400,
        {},
    ),
    'token_missing': (
        'Dán token của tunnel Cloudflare trước.',
        'Paste your Cloudflare tunnel token first.',
        400,
        {},
    ),
}


def _refuse(reason: str) -> JSONResponse:
    text_vi, text_en, status, flags = _REFUSALS[reason]
    payload = {'ok': False, 'error': localefmt.chu(text_vi, text_en)}
    payload.update(flags)
    return JSONResponse(payload, status_code=status)


async def _tailscale_problem() -> str | None:
    """Name the refusal when Tailscale cannot serve yet, so the button answers right away.

    The supervisor still copes if this changes later; this only spares the owner a silent failure.
    """
    manager = remote_tunnel.MANAGER
    if not manager.tailscale_binary():
        return 'no_tailscale'
    state = await asyncio.to_thread(manager.tailscale_status, True)
    return None if state.get('backend') == 'Running' else 'tailscale_signed_out'


def _token_patch(raw_token: str) -> tuple[str | None, dict]:
    """Read the pasted tunnel token. Returns (refusal or None, settings to add)."""
    pasted = (raw_token or '').strip()
    found = remote_tunnel.extract_token(pasted) if pasted else ''
    if pasted and not found:
        return 'token_unreadable', {}
    if found:
        return None, {'token': found}
    stored = str(remote_tunnel.section().get('token') or '')
    if remote_tunnel.token_info(stored):
        return None, {}
    return 'token_missing', {}


async def _live_status() -> dict:
    # status() can call the tailscale CLI in a subprocess, so run it on a worker thread.
    current = await asyncio.to_thread(remote_tunnel.MANAGER.status)
    return {'ok': True, **current}


def _build_router(deps: RemoteAccessDeps) -> APIRouter:
    api = APIRouter()

    @api.get('/remote-access/status')
    def remote_access_status():
        payload = {'ok': True}
        payload.update(remote_tunnel.MANAGER.status())
        return payload

    @api.post('/remote-access/enable')
    async def remote_access_enable(
        request: Request, mode: str = Form('quick'), token: str = Form('')
    ):
        denied = deps.browser_session_error(request)
        if denied is not None:
            return denied
        password_on = cfgmod.auth_enabled()
        if not password_on:
            return _refuse('no_password')
        chosen = (mode or '').strip().lower()
        if chosen not in remote_tunnel.MODES:
            return _refuse('bad_mode')
        changes = {'enabled': True, 'mode': chosen}
        problem = None
        if chosen == 'tailscale':
            problem = await _tailscale_problem()
        elif chosen == 'token':
            problem, extra = _token_patch(token)
            changes.update(extra)
        if problem:
            return _refuse(problem)
        cfgmod.update_settings({remote_tunnel.SETTINGS_KEY: changes})
        tunnel = remote_tunnel.MANAGER
        # start() first stops and waits for any running tunnel: keep that off the event loop.
        await asyncio.to_thread(tunnel.start)
        return await _live_status()

    @api.post('/remote-access/disable')
    async def remote_access_disable():
        cfgmod.update_settings({remote_tunnel.SETTINGS_KEY: {'enabled': False}})
        tunnel = remote_tunnel.MANAGER
        await asyncio.to_thread(tunnel.stop)
        return await _live_status()

    return api


async def _start_on_boot():
    tunnel = remote_tunnel.MANAGER
    # autostart() may run tasklist or ps through kill_stray, hence the worker thread.
    await asyncio.to_thread(tunnel.autostart)


async def _stop_on_exit():
    tunnel = remote_tunnel.MANAGER
    await asyncio.to_thread(tunnel.stop, 3, True)


def register(app, deps: RemoteAccessDeps):
    built = _build_router(deps)
    app.include_router(built)
    # Bring the tunnel back after a reboot or update if the owner left it on; stop it with the server.
    app.on_event('startup')(_start_on_boot)
    app.on_event('shutdown')(_stop_on_exit)
    return built
