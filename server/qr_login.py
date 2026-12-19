"""QR sign-in for catalog connectors that bring their own sign-in command (`auth.login`).

This lets a Store pack link an account by QR code, the way personal Zalo does, without a core
module for each service. Zalo itself keeps its own path (`zalo_login.py`): its connector has no
`auth.login` and its duplicate check reads the CLI's own files. Every other connector with
`auth.type: qr` comes through here.

What the connector declares (a pack's copy is validated by `packs._check_qr_login`): transport
stdio, command npx, isolate_home true, and an `auth` block of type qr whose `login` holds `args`
(a list of strings) and an optional `timeout_s` (300 by default), plus a list of `warnings`.

`login.args` is run with the connector's own `command` inside a fresh HOME. That HOME becomes the
connection's `home_dir`, and the MCP later runs in the same HOME, so it reads the session the
sign-in saved. The helper reports progress as one JSON object per stdout line, keyed by `event`:

    qr        carries `text` (the payload) or `dataUrl` (a base64 PNG data URL)
    scanned   optional; the phone has scanned and is syncing
    login     carries `id` (account id) and `name` (display name)
    error     carries `message`

Other stdout lines are ignored. A QR sent as text is rendered here with segno, so the helper
does not need an image library.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path

import localefmt
import mcp_catalog
import mcp_store
import winproc
from config import STATE_DIR

# The first run also downloads the package, hence more time than Zalo's 180 seconds.
DEFAULT_TIMEOUT_S = 300
MIN_TIMEOUT_S = 60
MAX_TIMEOUT_S = 600
SESSION_TTL_S = 15 * 60
# sid -> {state, qr, label, conn_id, error, proc, home, connector_id, ts}
_sessions: dict = {}
_sessions_lock = threading.Lock()

_FINAL_STATES = ('done', 'error')
_WAITING_STATES = ('starting', 'qr', 'scanned')
# Only a picture the helper drew itself is accepted: the value ends up in <img src="..."> on the page.
_DATA_URL = re.compile(r'^data:image/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]{1,400000}$')


def _finished(session) -> bool:
    return session.get('state') in _FINAL_STATES


def _failed(message: str) -> dict:
    return {'ok': False, 'error': message}


def _discard_home(folder) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def _valid_args(args) -> bool:
    if not isinstance(args, list) or not args:
        return False
    return all(isinstance(arg, str) and arg for arg in args)


def login_spec(connector) -> dict:
    """The connector's usable `auth.login` block, or {}."""
    auth = (connector or {}).get('auth') or {}
    login = auth.get('login')
    usable = (
        str(auth.get('type') or '') == 'qr'
        and isinstance(login, dict)
        and _valid_args(login.get('args'))
    )
    return login if usable else {}


def _timeout(login) -> int:
    try:
        seconds = int(login.get('timeout_s') or DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError, OverflowError):
        # OverflowError covers a JSON 1e999, which loads as infinity.
        seconds = DEFAULT_TIMEOUT_S
    if seconds < MIN_TIMEOUT_S:
        return MIN_TIMEOUT_S
    return min(seconds, MAX_TIMEOUT_S)


def _command_line(connector, login):
    """The sign-in command line: the connector's command found on PATH, then `login.args`."""
    command = str(connector.get('command') or '').strip()
    executable = shutil.which(command) if command else None
    if not executable:
        return None
    prefix = ['cmd.exe', '/c'] if executable.lower().endswith(('.cmd', '.bat')) else []
    return prefix + [executable, *login['args']]


def qr_png(payload: str) -> str:
    """Render a QR payload as a PNG data URL; "" when segno is absent or the text cannot be encoded."""
    data_url = ''
    # Any failure just means no picture, which beats crashing the sign-in.
    with suppress(Exception):
        import segno

        image = io.BytesIO()
        segno.make(payload, error='l', micro=False).save(image, kind='png', scale=6, border=2)
        data_url = 'data:image/png;base64,' + base64.b64encode(image.getvalue()).decode('ascii')
    return data_url


def _qr_from_event(event: dict) -> str:
    for field in ('dataUrl', 'data_url'):
        candidate = event.get(field)
        if isinstance(candidate, str) and _DATA_URL.match(candidate):
            return candidate
    qr_text = event.get('text') or event.get('qr')
    if isinstance(qr_text, str) and qr_text:
        return qr_png(qr_text)
    return ''


def _saved_connections() -> list:
    # When the store cannot be read, act as if nothing is saved: a sign-in is never blocked on doubt.
    with suppress(Exception):
        return mcp_store.resolved(enabled_only=False)
    return []


def _connection_for_account(connector_id: str, account_id: str):
    """An existing connection of this connector already signed in as account_id, else None."""
    if account_id:
        for conn in _saved_connections():
            same_connector = conn.get('connector_id') == connector_id
            signed_in_as = str((conn.get('config') or {}).get('account_id') or '')
            if same_connector and signed_in_as == account_id:
                return conn
    return None


def _refresh_hub() -> None:
    with suppress(Exception):
        import mcp_hub

        mcp_hub.invalidate_cache()


def _complete_login(session, event):
    account_id = str(event.get('id') or '').strip()[:80]
    existing = _connection_for_account(session['connector_id'], account_id)
    if existing:
        shown = str(existing.get('label') or account_id)
        message = localefmt.chu(
            f'Tài khoản vừa quét đã kết nối sẵn ở "{shown}", nên Naota không thêm lần nữa. '
            'Nếu kết nối đó đã bị đăng xuất (không còn chạy), xoá nó ở trang Kết nối rồi quét lại.',
            f'The account you scanned is already connected as "{shown}", so Naota did not add it '
            'again. If that connection was logged out (it no longer works), delete it on the '
            'Connections page and scan again.',
        )
        session.update(state='error', duplicate=True, error=message)
        return
    if session['label']:
        label = session['label'][:60]
    else:
        label = str(event.get('name') or account_id or session['connector_id']).strip()[:60]
    settings = {
        'label': label,
        'config': {'home_dir': session['home'], 'account_id': account_id},
    }
    conn_id, problem = mcp_store.add_connection(session['connector_id'], settings)
    if problem:
        message = localefmt.chu(
            f'Đăng nhập được nhưng không lưu được kết nối: {problem}',
            f'Signed in, but the connection could not be saved: {problem}',
        )
        session.update(state='error', error=message)
        return
    session.update(state='done', label=label, conn_id=conn_id)
    _refresh_hub()


def _parse_line(line: str):
    """The JSON object on a stdout line, or None for npx progress and other noise."""
    text = (line or '').strip()
    parsed = None
    if text.startswith('{'):
        with suppress(json.JSONDecodeError):
            parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else None


def _handle_event(session, event) -> bool:
    """Apply one helper event to the session; True when reading should stop."""
    kind = str(event.get('event') or '').lower()
    if kind == 'qr':
        picture = _qr_from_event(event)
        if picture:
            session.update(state='qr', qr=picture)
    elif kind == 'scanned':
        session.update(state='scanned', qr='')
    elif kind == 'login':
        _complete_login(session, event)
        return True
    elif kind == 'error':
        reason = str(event.get('message') or '')[:500]
        session.update(
            state='error', error=reason or localefmt.chu('Đăng nhập thất bại', 'Sign-in failed')
        )
        return True
    return False


def _stderr_tail(proc) -> str:
    with suppress(Exception):
        return (proc.stderr.read() or '')[-300:].strip()
    return ''


def _wind_up(session_id, session, proc):
    """After stdout closes: reap the process, explain an unfinished sign-in, drop unused folders."""
    try:
        exit_code = proc.wait(timeout=15)
    except Exception:  # noqa: BLE001
        # Still running after 15 seconds (or unwaitable): stop it but keep the session's state.
        cancel(session_id, keep=True)
        exit_code = None
    if not _finished(session):
        tail = _stderr_tail(proc)
        message = localefmt.chu('Đăng nhập chưa xong', 'Sign-in did not complete')
        if exit_code:
            message += f' (exit {exit_code})'
        if tail:
            message += f': {tail}'
        session.update(state='error', error=message)
    if session.get('state') != 'done':
        # A half-linked or duplicate session folder keeps credentials nobody will use or close.
        _discard_home(session['home'])


def _read_helper_output(session_id):
    session = _sessions.get(session_id)
    if session is None:
        return
    proc = session['proc']
    try:
        for line in iter(proc.stdout.readline, ''):
            if _finished(session):
                break
            event = _parse_line(line)
            if event is not None and _handle_event(session, event):
                break
    except Exception as exc:  # noqa: BLE001
        if not _finished(session):
            session.update(state='error', error=f'{type(exc).__name__}: {exc}')
    finally:
        _wind_up(session_id, session, proc)


def _expire_after(session_id, delay):
    time.sleep(delay)
    session = _sessions.get(session_id)
    if session and session.get('state') in _WAITING_STATES:
        session.update(
            state='error',
            error=localefmt.chu(
                'Hết giờ đăng nhập, bấm thử lại', 'The sign-in timed out, press try again'
            ),
        )
        cancel(session_id, keep=True)


def _drop_stale_sessions():
    cutoff = time.time() - SESSION_TTL_S
    stale = [key for key, entry in list(_sessions.items()) if entry['ts'] < cutoff]
    for stale_id in stale:
        cancel(stale_id)
        _sessions.pop(stale_id, None)


def _pack_refusal(pack: str):
    """Why a pack connector may not run its sign-in command, or '' when it may.

    The command belongs to the pack, so the pack must have passed the installer's consent screen
    (a ledger row), even without Python of its own, and its code must still match what was agreed.
    """
    try:
        import packs as store_packs

        agreed = store_packs.da_dong_y_ma(pack)
        code_ok, reason = store_packs.code_allowed(pack) if agreed else (False, '')
    except Exception as exc:  # noqa: BLE001
        agreed, code_ok, reason = True, False, str(exc)
    if not agreed:
        return localefmt.chu(
            f'Gói {pack} chưa được cài qua Kho (chưa ai đồng ý cho nó chạy lệnh), '
            'nên chưa đăng nhập được.',
            f'The pack {pack} was not installed through the store (nobody agreed to let it run '
            'commands), so it cannot sign in.',
        )
    if code_ok:
        return ''
    return localefmt.chu(
        f'Mã của gói {pack} đã đổi sau khi bạn đồng ý cài, hoặc không kiểm được ({reason}). '
        'Cài lại gói rồi thử.',
        f'The code of the pack {pack} changed after you agreed to install it, or could not be '
        f'checked ({reason}). Reinstall the pack and try again.',
    )


def _session_home(connector_id: str, label, session_id: str) -> Path:
    folder = f'{connector_id}-{mcp_store._slugify(label or connector_id)}-{session_id[:6]}'
    return STATE_DIR / 'connector-home' / folder


def _launch(command_line, home: str):
    environment = dict(os.environ)
    environment['HOME'] = home
    environment['USERPROFILE'] = home
    # No console window on Windows. Elsewhere a separate process group, so `winproc.kill_tree`
    # reaches both npx and the node helper beneath it. Without that, cancelling killed only npx;
    # the helper held the pipe open, could still link the device into a folder being deleted,
    # and every retry left one more of them running.
    return subprocess.Popen(
        command_line,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding='utf-8',
        errors='replace',
        env=environment,
        creationflags=winproc.no_window(),
        start_new_session=os.name != 'nt',
    )


def start(connector_id: str, label: str | None = None) -> dict:
    """Begin one QR sign-in. Returns {ok, sid} or {ok: False, error}."""
    _drop_stale_sessions()
    connector = mcp_catalog.get(connector_id)
    login = login_spec(connector)
    if not (connector and login):
        return _failed(
            localefmt.chu(
                'Kết nối này không đăng nhập bằng QR', 'This connector does not sign in by QR code'
            )
        )
    pack = str(connector.get('_pack') or '')
    refusal = _pack_refusal(pack) if pack else ''
    if refusal:
        return _failed(refusal)
    command_line = _command_line(connector, login)
    if not command_line:
        return _failed(
            localefmt.chu(
                'Cần cài Node.js 20+ (lệnh npx) trên máy chạy Naota, tải tại nodejs.org',
                'Node.js 20+ (the npx command) must be installed on the machine running Naota, '
                'from nodejs.org',
            )
        )
    session_id = uuid.uuid4().hex[:10]
    home_path = _session_home(connector_id, label, session_id)
    home_path.mkdir(parents=True, exist_ok=True)
    home = str(home_path)
    deadline_s = _timeout(login)
    try:
        proc = _launch(command_line, home)
    except OSError as exc:
        _discard_home(home)
        return _failed(
            localefmt.chu(
                f'Không chạy được lệnh đăng nhập: {exc}',
                f'Could not run the sign-in command: {exc}',
            )
        )
    session = {
        'state': 'starting',
        'qr': '',
        'label': (label or '').strip(),
        'conn_id': '',
        'error': '',
        'proc': proc,
        'home': home,
        'connector_id': connector_id,
        'ts': time.time(),
    }
    with _sessions_lock:
        _sessions[session_id] = session
    workers = ((_read_helper_output, (session_id,)), (_expire_after, (session_id, deadline_s)))
    for target, args in workers:
        threading.Thread(target=target, args=args, daemon=True).start()
    return {'ok': True, 'sid': session_id}


def status(sid: str) -> dict:
    session = _sessions.get(sid)
    if session is None:
        return {
            'state': 'error',
            'error': localefmt.chu(
                'Phiên đăng nhập không còn (hết hạn?)', 'The sign-in session is gone (expired?)'
            ),
        }
    view = {'state': session['state']}
    for field in ('qr', 'label', 'conn_id', 'error'):
        view[field] = session.get(field, '')
    return view


def _stop_process(proc) -> None:
    with suppress(Exception):
        if proc.poll() is not None:
            return
        # Kill the whole tree: on Windows npx runs under `cmd.exe /c`, and the node grandchild
        # would otherwise keep the session folder locked.
        if not winproc.kill_tree(proc.pid):
            proc.kill()


def cancel(sid: str, keep: bool = False) -> dict:
    session = _sessions.get(sid)
    if session:
        _stop_process(session['proc'])
        if not keep and session.get('state') != 'done':
            session['state'] = 'error'
            session['error'] = session.get('error') or localefmt.chu('Đã huỷ', 'Cancelled')
    return {'ok': True}
