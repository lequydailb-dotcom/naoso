"""HTTP and WebSocket routes of the Browser page (spec docs/dev/2026-12-trinh-duyet-tren-naota-spec.txt, 5.11).

Each route insists on a real dashboard sign-in, as the Cookies page does: an API token may not
steer this browser, see its pages or store a sign-in taken from it. The browser lives in
browser_panel.py and the downloaded files in browser_downloads.py; this module only exposes them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Body, Query, Request, WebSocket
from fastapi.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

import browser_downloads
import browser_panel
import config
import localefmt
import login_vault

MAX_PACKET = 100_000  # longest text message accepted from the dashboard socket, in characters
MAX_DELETE = 500  # paths accepted by one delete request
AUTO_CLEAN_CHOICES = (0, 30)  # off, or clean files older than a month
_MAX_SITES = 50
_MAX_ONLY = 5000
_DAYS_LIMIT = 3650
_DISCONNECT = 'websocket.disconnect'
_POLICY_VIOLATION = 1008  # WebSocket close code for a refused connection


@dataclass(frozen=True)
class BrowserDeps:
    """Callbacks main.py hands in when it registers these routes."""

    # True only for a real dashboard sign-in (request or websocket), never for an API token.
    has_session: Callable[[object], bool]
    # The brain folder for the dashboard's `brain` value, resolved the way the terminal does it.
    brain_root: Callable[[str], object]
    # Absolute paths attached to a project or a chat; those files count as in use.
    kept_files: Callable[[str], set[str]]
    state_dir: Callable[[], object]
    naota_port: Callable[[], int]


class _Wiring:
    """What `register` received, read by the route handlers."""

    deps: BrowserDeps | None = None


_wiring = _Wiring()


def _brain_folder(brain: str) -> str:
    return str(_wiring.deps.brain_root(brain))


def _as_int(value, fallback):
    """`int(value)`, or `fallback` when the value is not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _error(message: str, status: int = 400, code: str = '') -> JSONResponse:
    return JSONResponse({'ok': False, 'error': message, 'code': code}, status_code=status)


def _refusal(conn):
    """A 401 response when `conn` lacks a dashboard sign-in, otherwise None."""
    if _wiring.deps.has_session(conn):
        return None
    message = localefmt.chu('cần đăng nhập dashboard', 'dashboard sign-in required')
    return JSONResponse({'ok': False, 'error': message}, status_code=401)


_PANEL_ERRORS = (browser_panel.PanelError,)
_SAVE_ERRORS = (browser_panel.PanelError, login_vault.VaultError)


async def _attempt(awaitable, kinds):
    """(result, None), or (None, error) when the awaitable raised one of `kinds`."""
    try:
        return await awaitable, None
    except kinds as exc:
        return None, exc


def _error_for(exc) -> JSONResponse:
    """A panel conflict is 409 with its code; a vault problem is a plain 400."""
    if isinstance(exc, browser_panel.PanelError):
        return _error(str(exc), 409, exc.code)
    return _error(str(exc))


def _auto_clean_days() -> int:
    """The saved auto-clean setting in days; 0 when unset or unreadable."""
    saved = 0
    with contextlib.suppress(TypeError, ValueError):
        saved = (config.read_settings().get('browser') or {}).get('auto_clean_days') or 0
    return _as_int(saved, 0)


def _root_for(payload: dict) -> str:
    return _brain_folder(str(payload.get('brain') or 'brain'))


def _list_or_none(value):
    return value if isinstance(value, list) else None


async def _pump(socket: WebSocket, viewer: browser_panel.Viewer) -> None:
    """Forward viewer.outbox to the socket. A single writer keeps frames and JSON messages apart."""
    while (item := await viewer.outbox.get()) is not None:
        frame = isinstance(item, bytes | bytearray)
        await (
            socket.send_bytes(bytes(item))
            if frame
            else socket.send_text(json.dumps(item, ensure_ascii=False))
        )
    with contextlib.suppress(Exception):  # the other side may have closed first
        await socket.close()


def _command_from(text) -> dict | None:
    """The JSON object in one socket text message, or None for anything else."""
    if not (text and len(text) <= MAX_PACKET):
        return None
    parsed = None
    with contextlib.suppress(ValueError):
        parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else None


async def _read_commands(socket: WebSocket, browser, viewer) -> None:
    """Pass every command from the dashboard to the panel until the socket ends."""
    while not viewer.gone and (message := await socket.receive()).get('type') != _DISCONNECT:
        command = _command_from(message.get('text'))
        if command is not None:
            await browser.handle(viewer, command)


def _build_router() -> APIRouter:
    api = APIRouter()

    @api.websocket('/ws/browser')
    async def browser_ws(socket: WebSocket, brain: str = Query('brain')):
        allowed = _refusal(socket) is None
        await (_serve_socket(socket, brain) if allowed else socket.close(code=_POLICY_VIOLATION))

    async def _serve_socket(socket: WebSocket, brain: str) -> None:
        await socket.accept()
        browser = browser_panel.current()
        viewer = browser_panel.Viewer(brain_root=str(_wiring.deps.brain_root(brain) or ''))
        sender = asyncio.create_task(_pump(socket, viewer))
        try:
            with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                _done, problem = await _attempt(browser.connect(viewer), _PANEL_ERRORS)
                if problem is not None:
                    viewer.send({'type': 'error', 'code': problem.code, 'message': str(problem)})
                await _read_commands(socket, browser, viewer)
        finally:
            await browser.disconnect(viewer)
            viewer.close()
            try:
                await asyncio.wait_for(sender, 2)
            except Exception:  # noqa: BLE001 - includes the timeout
                sender.cancel()

    @api.get('/browser/status')
    async def browser_status(req: Request):
        if (refused := _refusal(req)) is not None:
            return refused
        state = await asyncio.to_thread(browser_panel.current().status)
        return {'ok': True, **state}

    @api.post('/browser/close')
    async def browser_close(req: Request):
        if (refused := _refusal(req)) is not None:
            return refused
        await browser_panel.current().stop('manual')
        return {'ok': True}

    @api.get('/browser/save-login/preview')
    async def save_preview(req: Request, tab: str = Query('')):
        if (refused := _refusal(req)) is not None:
            return refused
        preview, problem = await _attempt(browser_panel.current().save_preview(tab), _PANEL_ERRORS)
        if problem is not None:
            return _error_for(problem)
        return {'ok': True, **preview}

    @api.post('/browser/save-login')
    async def save_login(req: Request, data: dict = Body(None)):
        if (refused := _refusal(req)) is not None:
            return refused
        body = data or {}
        sites = _list_or_none(body.get('sites')) or []
        saving = browser_panel.current().save_login(
            str(body.get('tab') or ''),
            [str(site)[:253] for site in sites[:_MAX_SITES]],
            str(body.get('login_id') or ''),
            str(body.get('name') or '')[:80],
        )
        saved, problem = await _attempt(saving, _SAVE_ERRORS)
        if problem is not None:
            return _error_for(problem)
        return {'ok': True, 'login': saved}

    @api.get('/browser/downloads')
    async def downloads_list(req: Request, brain: str = Query('brain')):
        if (refused := _refusal(req)) is not None:
            return refused
        root = _brain_folder(brain)
        listing = await asyncio.to_thread(
            browser_downloads.listing, root, _wiring.deps.kept_files(root)
        )
        relative = Path(browser_downloads.downloads_dir(root)).relative_to(root).as_posix()
        return {'ok': True, **listing, 'auto_clean_days': _auto_clean_days(), 'folder': relative}

    @api.post('/browser/downloads/delete')
    async def downloads_delete(req: Request, data: dict = Body(None)):
        if (refused := _refusal(req)) is not None:
            return refused
        body = data or {}
        paths = _list_or_none(body.get('paths')) or []
        if not 0 < len(paths) <= MAX_DELETE:
            return _error(
                localefmt.chu(
                    f'Gửi từ 1 tới {MAX_DELETE} file mỗi lần.',
                    f'Send between 1 and {MAX_DELETE} files at a time.',
                )
            )
        targets = [str(path) for path in paths]
        outcome = await asyncio.to_thread(browser_downloads.delete_paths, _root_for(body), targets)
        return {'ok': True, **outcome}

    @api.post('/browser/downloads/cleanup')
    async def downloads_cleanup(req: Request, data: dict = Body(None)):
        if (refused := _refusal(req)) is not None:
            return refused
        body = data or {}
        days = _as_int(body.get('older_than_days', 30), None)
        if days is None or not 0 <= days <= _DAYS_LIMIT:
            return _error(localefmt.chu('Số ngày không hợp lệ.', 'Invalid number of days.'))
        root = _root_for(body)
        # The server always computes the list itself and never trusts one from the client (spec
        # 5.11). The paths the owner previewed can only narrow it, so a file that appeared after
        # the preview is never swept along.
        seen = _list_or_none(body.get('only'))
        narrowed = None if seen is None else [str(path) for path in seen[:_MAX_ONLY]]
        outcome = await asyncio.to_thread(
            browser_downloads.cleanup,
            root,
            days,
            _wiring.deps.kept_files(root),
            body.get('dry_run') is not False,
            None,
            narrowed,
        )
        return {'ok': True, **outcome}

    @api.post('/browser/downloads/auto-clean')
    async def downloads_auto_clean(req: Request, data: dict = Body(None)):
        if (refused := _refusal(req)) is not None:
            return refused
        days = _as_int((data or {}).get('days', 0), -1)
        if days not in AUTO_CLEAN_CHOICES:
            return _error(
                localefmt.chu('Chỉ nhận 0 (tắt) hoặc 30 ngày.', 'Only 0 (off) or 30 days.')
            )
        await asyncio.to_thread(config.update_settings, {'browser': {'auto_clean_days': days}})
        return {'ok': True, 'auto_clean_days': days}

    return api


async def _on_shutdown() -> None:
    active = browser_panel.current()
    if active is None or not active.running:
        return
    await active.stop('server')


def register(app, deps: BrowserDeps) -> browser_panel.BrowserPanel:
    """Create the shared browser panel, mount the routes and stop the browser on server shutdown."""
    _wiring.deps = deps
    panel_deps = browser_panel.PanelDeps(state_dir=deps.state_dir, naota_port=deps.naota_port)
    instance = browser_panel.BrowserPanel(panel_deps)
    browser_panel.PANEL = instance
    instance.cleanup_leftovers()
    app.include_router(_build_router())
    # On stop: write linked sign-ins back to the vault, then close the browser and its process tree.
    app.on_event('shutdown')(_on_shutdown)
    return instance
