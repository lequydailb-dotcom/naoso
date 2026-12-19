"""Zalo sign-in by QR code, inside Naota's own UI (connector "zalo", run by the naota-zalo CLI).

The path of one sign-in:
  1. POST /connect/zalo/start launches `npx -y --prefer-offline <package> login --json`, with HOME
     pointed at a fresh session folder that belongs to this sign-in alone.
  2. The CLI prints {"event": "qr", "dataUrl": ...}; the dialog shows that picture.
  3. The owner scans it with the Zalo app. On success a connection is created on its own: its
     `config.home_dir` names the session folder, and `mcp_store.resolved` sets HOME/USERPROFILE
     to it whenever the MCP server starts.
The folder is also watched directly (`_watch_folder`): the QR picture and the account the CLI writes
there replace JSON lines that sometimes never arrive.

Checked against zalo-agent-cli 1.6.2 and unchanged in naota-zalo 1.0.0: the active account is
global PER HOME folder (still named ~/.zalo-agent-cli so existing sign-ins survive). Hence one home
per connection, which lets several Zalo accounts run side by side.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid

import mcp_store
import localefmt
import winproc
from config import STATE_DIR

# A Zalo QR code lives briefly: after three minutes it is treated as expired.
_TIMEOUT = 180
_SESS_TTL = 900
# Seconds between looks into the session folder for a QR picture or a saved account.
_POLL_S = 1.0
# Once an account shows up in the folder, the CLI's own success line gets this long to arrive first.
_SAVED_GRACE_S = 3.0
# sid -> {state, qr, label, target, conn_id, error, proc, home, ts}
_sessions = {}
# Guards every switch to "done" or "error". The stdout reader, the folder watcher, the timeout and a
# cancel can all race to end one sign-in; without the lock it could finish twice (two connections) or
# delete a folder that a connection was just saved with.
_lock = threading.RLock()

_SUCCESS_EVENTS = {'login', 'login_success', 'success', 'ready', 'logged_in', 'authenticated'}
# The CLI says {"event": "login_error", "message": ...} when the QR flow breaks.
_ERROR_EVENTS = {'error', 'failed', 'login_error'}
# Must equal zalo_cli.CLI_PACKAGE and the catalog pin.
_CLI_PACKAGE = 'https://codeload.github.com/vuongtex/naota-zalo/tar.gz/refs/tags/v1.11.0'

_CLI_FOLDER = '.zalo-agent-cli'
_OPEN_STATES = ('starting', 'qr')
_CLOSED_STATES = ('done', 'error')


def _sweep():
    now = time.time()
    stale = [sid for sid, sess in _sessions.items() if now - sess['ts'] > _SESS_TTL]
    for sid in stale:
        cancel(sid)
        _sessions.pop(sid, None)


def _npx_argv():
    launcher = shutil.which('npx')
    if not launcher:
        return None
    command = [launcher, '-y', '--prefer-offline', _CLI_PACKAGE, 'login', '--json']
    # A .cmd/.bat shim on Windows has to go through cmd.exe.
    if launcher.lower().endswith(('.cmd', '.bat')):
        return ['cmd.exe', '/c', *command]
    return command


def _cli_dir(home) -> str:
    return os.path.join(str(home or ''), _CLI_FOLDER)


def _qr_path(home):
    return os.path.join(_cli_dir(home), 'qr.png')


def _png_data_url(path) -> str:
    """Return the PNG at `path` as a data URL. '' while it is missing, over 2 MB, not a PNG, or
    still being written (no IEND near the end yet)."""
    try:
        if os.path.getsize(path) > 2_000_000:
            return ''
        with open(path, 'rb') as handle:
            content = handle.read()
    except OSError:
        return ''
    complete = content.startswith(b'\x89PNG\r\n\x1a\n') and b'IEND' in content[-12:]
    if not complete:
        return ''
    return 'data:image/png;base64,' + base64.b64encode(content).decode('ascii')


def _qr_from_event(obj, home):
    """The QR picture from a CLI event: an inline data URL first, then a named PNG file, then the
    CLI's default qr.png in the session folder."""
    for field in ('dataUrl', 'data_url', 'image'):
        candidate = obj.get(field)
        if isinstance(candidate, str) and candidate.startswith('data:image'):
            return candidate
    named_file = obj.get('file')
    if isinstance(named_file, str) and os.path.isfile(named_file):
        from_file = _png_data_url(named_file)
        if from_file:
            return from_file
    return _png_data_url(_qr_path(home))


def _load_accounts_file(home):
    """Parsed `accounts.json` of one session folder. Raises OSError or ValueError like json.load."""
    with open(os.path.join(_cli_dir(home), 'accounts.json'), encoding='utf-8') as handle:
        return json.load(handle)


def _registry(home) -> dict:
    """ownId -> display name, read from the CLI's `accounts.json` in one session folder. {} when the
    file is missing or only half written."""
    try:
        parsed = _load_accounts_file(home)
    except (OSError, ValueError):
        return {}
    entries = parsed.get('accounts') if isinstance(parsed, dict) else parsed
    if not isinstance(entries, list):
        return {}
    names = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        own_id = str(entry.get('ownId') or '').strip()
        if own_id:
            names[own_id] = str(entry.get('name') or '').strip()
    return names


def account_ids(home) -> set:
    """Every Zalo account id (ownId) signed in under one session folder, taken from the CLI's
    `accounts.json` and from its `credentials/cred_<ownId>.json` files. Empty if neither exists."""
    found = set(_registry(home))
    try:
        cred_files = os.listdir(os.path.join(_cli_dir(home), 'credentials'))
    except OSError:
        return found
    for file_name in cred_files:
        if len(file_name) > 10 and file_name.startswith('cred_') and file_name.endswith('.json'):
            found.add(file_name[5:-5])
    return found


def conn_home(c) -> str:
    """Session folder (HOME) a saved Zalo connection runs naota-zalo in; '' when it has none."""
    conn = c or {}
    from_env = (conn.get('env') or {}).get('HOME')
    from_config = (conn.get('config') or {}).get('home_dir')
    return str(from_env or from_config or '')


def _same_folder(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return os.path.realpath(a) == os.path.realpath(b)


def _same_account(own_ids: set, home: str, skip: str = ''):
    """A saved Zalo connection, living in a folder other than `home` (and `skip`), that is already
    signed in as one of `own_ids`; None if there is none.

    Learned from the field (19-20/11/2026): a second Zalo connection is only safe for a different
    account. Zalo allows one live socket per account, so two connections of one nick keep kicking each
    other off and both bots miss most messages. Which account a QR signs in is decided by the phone
    that scans it, and the page gave no sign that it was the nick already connected."""
    if not own_ids:
        return None
    try:
        saved = mcp_store.resolved(enabled_only=False)
    except Exception:  # noqa: BLE001 - when unsure, never block a sign-in
        return None
    for conn in saved:
        if conn.get('connector_id') != 'zalo':
            continue
        folder = conn_home(conn)
        if not folder or _same_folder(folder, home) or _same_folder(folder, skip):
            continue
        if account_ids(folder) & own_ids:
            return conn
    return None


def _connection(conn_id: str):
    """The saved Zalo connection `conn_id`, as `mcp_store.resolved` returns it, or None."""
    try:
        for conn in mcp_store.resolved(enabled_only=False):
            if conn.get('id') == conn_id and conn.get('connector_id') == 'zalo':
                return conn
    except Exception:  # noqa: BLE001
        return None
    return None


def _read_registry_raw(home):
    """`accounts.json` of one folder as (entries, wrapped): the list of account dicts, and whether the
    file nests them under an "accounts" key. ([], False) when missing or unreadable."""
    try:
        parsed = _load_accounts_file(home)
    except (OSError, ValueError):
        return [], False
    wrapped = isinstance(parsed, dict)
    entries = parsed.get('accounts') if wrapped else parsed
    if not isinstance(entries, list):
        return [], wrapped
    return [entry for entry in entries if isinstance(entry, dict)], wrapped


def _write_private(path: str, text: str) -> None:
    """Replace `path` atomically with a file only its owner can read. The temporary copy is created
    owner-only from the first byte, so the session cookie is never briefly world-readable; if anything
    fails, no temporary copy is left behind."""
    staging = path + '.tmp'
    try:
        # A leftover .tmp from an earlier run would keep its old mode through O_CREAT, so drop it.
        try:
            os.remove(staging)
        except FileNotFoundError:
            pass
        descriptor = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(text)
        os.replace(staging, path)
    finally:
        if os.path.exists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass


def copy_sign_in(src_home: str, dst_home: str, own_ids: set) -> bool:
    """Carry the session a QR scan just produced (in the sign-in folder `src_home`) into a
    connection's own folder `dst_home`, and make that account active there. False when the sign-in
    folder has no saved session.

    Only session files are copied. The destination keeps the message history, group joins and
    settings naota-zalo stores beside them, all of which a brand-new folder would lose."""
    source_dir = os.path.join(src_home, _CLI_FOLDER)
    target_dir = os.path.join(dst_home, _CLI_FOLDER)

    def cred_file(folder, own_id):
        return os.path.join(folder, 'credentials', f'cred_{own_id}.json')

    wanted = set(own_ids or ()) | account_ids(src_home)
    moving = sorted(own_id for own_id in wanted if os.path.isfile(cred_file(source_dir, own_id)))
    if not moving:
        return False
    os.makedirs(os.path.join(target_dir, 'credentials'), exist_ok=True)
    for own_id in moving:
        with open(cred_file(source_dir, own_id), encoding='utf-8') as handle:
            _write_private(cred_file(target_dir, own_id), handle.read())

    scanned, _ = _read_registry_raw(src_home)
    entries, wrapped = _read_registry_raw(dst_home)
    scanned_by_id = {str(entry.get('ownId') or '').strip(): entry for entry in scanned}
    active = moving[0]
    for own_id in moving:
        if (scanned_by_id.get(own_id) or {}).get('active'):
            active = own_id
            break

    present = set()
    for entry in entries:
        own_id = str(entry.get('ownId') or '').strip()
        present.add(own_id)
        fresh_name = own_id in scanned_by_id and scanned_by_id[own_id].get('name')
        if fresh_name:
            entry['name'] = scanned_by_id[own_id]['name']
        entry['active'] = own_id == active
    for own_id in moving:
        if own_id in present:
            continue
        template = scanned_by_id.get(own_id) or {'ownId': own_id, 'name': '', 'proxy': None}
        added = dict(template)
        added['active'] = own_id == active
        entries.append(added)

    document = {'accounts': entries} if wrapped else entries
    _write_private(
        os.path.join(target_dir, 'accounts.json'),
        json.dumps(document, ensure_ascii=False, indent=2),
    )
    return True


def _refresh_hub():
    try:
        import mcp_hub

        mcp_hub.invalidate_cache()
    except Exception:
        pass


def _renew(sess, conn, own_ids):
    """Complete a sign-in as a NEW SESSION of the saved connection `conn`. The connection keeps its
    id, name, brains and bots; only the Zalo session is swapped, and naota-zalo restarts on it."""
    name = str(conn.get('label') or 'Zalo')
    folder = conn_home(conn)
    try:
        copied = bool(folder) and copy_sign_in(sess['home'], folder, own_ids)
    except OSError as exc:
        sess.update(
            state='error',
            error=localefmt.chu(
                f'Đăng nhập được nhưng không chép được phiên vào kết nối "{name}": {exc}',
                f'Signed in, but the session could not be copied into the connection "{name}": {exc}',
            ),
        )
        return
    if not copied:
        sess.update(
            state='error',
            error=localefmt.chu(
                'Đăng nhập được nhưng Zalo chưa lưu phiên nào, nên kết nối chưa được làm mới. '
                'Bấm thử lại.',
                'Signed in, but Zalo saved no session, so the connection was not renewed. '
                'Press try again.',
            ),
        )
        return
    conn_id = conn['id']
    try:
        import mcp_client

        # The running naota-zalo still has the old session in memory. If it is mid-send it closes
        # once the send ends, and the next call starts it again on the new session.
        mcp_client.pool.invalidate(conn_id, defer_if_starting=True, defer_if_busy=True)
    except Exception as exc:  # noqa: BLE001
        print(f'[zalo_login] restart {conn_id}: {type(exc).__name__}: {exc}', file=sys.stderr)
    try:
        import connect_health

        connect_health.forget(conn_id)
    except Exception:  # noqa: BLE001
        pass
    # The sign-in folder was only a carrier; `_reader` deletes it once the CLI has exited.
    sess.update(state='done', label=name[:60], conn_id=conn_id, renewed=True, drop_home=True)
    _refresh_hub()


def _scanned_ids(sess, obj) -> set:
    reported = set()
    for field in ('ownId', 'own_id'):
        if str(obj.get(field) or '').strip():
            reported.add(str(obj.get(field)).strip())
    return reported | account_ids(sess['home'])


def _finish_ok(sess, obj):
    own = _scanned_ids(sess, obj)
    target = None
    if sess.get('target'):
        # "Reconnect" on a Zalo card: renew that connection rather than adding another one.
        target = _connection(sess['target'])
        if target is None:
            sess.update(
                state='error',
                error=localefmt.chu(
                    'Kết nối Zalo cần đăng nhập lại không còn nữa (vừa bị xoá?). '
                    'Mở trang Kết nối rồi thử lại.',
                    'The Zalo connection to sign in again is gone (just deleted?). '
                    'Open the Connections page and try again.',
                ),
            )
            return
        known = account_ids(conn_home(target))
        if known and own and not known & own:
            name = str(target.get('label') or 'Zalo')
            sess.update(
                state='error',
                wrong_account=True,
                error=localefmt.chu(
                    f'Nick vừa quét không phải nick của kết nối "{name}", nên Naota không đổi gì. '
                    'Mở app Zalo bằng đúng nick đó rồi quét lại. '
                    'Muốn nối nick khác thì dùng nút thêm kết nối Zalo.',
                    f'The account you scanned is not the account of the connection "{name}", '
                    'so Naota changed nothing. Open the Zalo app signed in as that account and scan '
                    'again. To connect another account, add a new Zalo connection.',
                ),
            )
            return

    twin = _same_account(own, sess['home'], skip=conn_home(target) if target else '')
    if twin is not None:
        if target is None:
            # Already connected: a fresh scan of that account is a new sign-in of the same connection
            # (its session expired, or the phone logged it out), not a second connection. Turning it
            # away used to strand the owner, with a card that could not show a QR and a scan rejected
            # as "already connected".
            target = twin
        else:
            name = str(twin.get('label') or 'Zalo')
            sess.update(
                state='error',
                duplicate=True,
                error=localefmt.chu(
                    f'Nick Zalo vừa quét đã kết nối sẵn ở "{name}". '
                    'Hai kết nối cùng một nick sẽ giành nhau và bot lỡ tin, nên Naota không đổi gì. '
                    f'Muốn đăng nhập lại nick này thì bấm Kết nối lại trên thẻ "{name}".',
                    f'The Zalo account you scanned is already connected as "{name}". '
                    'Two connections of one account take the connection from each other and the '
                    'bots miss messages, so Naota changed nothing. '
                    f'To sign this account in again, press Reconnect on the "{name}" card.',
                ),
            )
            return
    if target is not None:
        _renew(sess, target, own)
        return

    label = (
        obj.get('displayName')
        or obj.get('display_name')
        or obj.get('name')
        or obj.get('ownId')
        or obj.get('own_id')
        or sess['label']
        or 'Zalo'
    )
    short_label = str(label)[:60]
    conn_id, problem = mcp_store.add_connection(
        'zalo', {'label': short_label, 'config': {'home_dir': sess['home']}}
    )
    if problem:
        sess.update(
            state='error',
            error=localefmt.chu(
                f'Đăng nhập được nhưng không lưu kết nối: {problem}',
                f'Signed in, but the connection could not be saved: {problem}',
            ),
        )
        return
    sess.update(state='done', label=short_label, conn_id=conn_id)
    _refresh_hub()


def _finish_once(sess, obj):
    """Run `_finish_ok` for a sign-in still in progress, at most once: both the stdout reader and
    the folder watcher may try."""
    with _lock:
        if sess.get('finishing') or sess.get('state') in _CLOSED_STATES:
            return
        sess.update(finishing=True)
        _finish_ok(sess, obj)


def _fail(sess, msg):
    with _lock:
        if sess.get('state') not in _CLOSED_STATES:
            sess['state'], sess['error'] = 'error', msg


def _stderr_tail(sess) -> str:
    collected = str(sess.get('stderr_tail') or '')
    return collected[-300:].strip()


def _drain_stderr(sess):
    """Keep reading the CLI's stderr: a full pipe would freeze it, and the last lines explain why
    a sign-in failed."""
    stream = sess['proc'].stderr
    try:
        for chunk in iter(stream.readline, ''):
            kept = str(sess.get('stderr_tail') or '') + chunk
            sess['stderr_tail'] = kept[-1000:]
    except Exception:  # noqa: BLE001 - the tail is only a hint, never worth a crash
        pass


def _show_qr(sess, picture, **extra):
    with _lock:
        if sess.get('state') in _OPEN_STATES:
            sess.update(state='qr', qr=picture, **extra)


def _watch_folder(sid):
    """Read what the CLI leaves in the session folder, for the times its JSON lines never reach Naota
    (the dialog sat on "starting" while qr.png was already there). A complete QR picture is shown at
    once, and an account the CLI has saved ends the sign-in."""
    first_seen = 0.0
    while True:
        time.sleep(_POLL_S)
        sess = _sessions.get(sid)
        if not sess or sess.get('state') not in _OPEN_STATES:
            return
        picture_path = _qr_path(sess['home'])
        try:
            modified = os.path.getmtime(picture_path)
        except OSError:
            modified = 0
        if modified and modified != sess.get('qr_mtime'):
            picture = _png_data_url(picture_path)
            if picture:
                _show_qr(sess, picture, qr_mtime=modified)
        saved = _registry(sess['home'])
        if not saved:
            continue
        if not first_seen:
            first_seen = time.time()
        if time.time() - first_seen < _SAVED_GRACE_S:
            continue
        own_id, display_name = next(iter(saved.items()))
        _finish_once(sess, {'ownId': own_id, 'displayName': display_name})
        # Nothing is left for the CLI to do: allow it a moment to exit, then stop it, which also
        # ends the reader thread.
        give_up_at = time.time() + 10
        while sess['proc'].poll() is None and time.time() < give_up_at:
            time.sleep(0.2)
        cancel(sid, keep=True)
        return


def _parse_line(raw):
    """A CLI stdout line as a dict, or None. npx progress or terminal codes may precede the JSON."""
    text = (raw or '').strip()
    brace = text.find('{')
    if brace < 0:
        return None
    try:
        parsed = json.loads(text[brace:])
    except json.JSONDecodeError:
        # Ordinary npx or log noise.
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_events(sess, proc):
    for raw in iter(proc.stdout.readline, ''):
        if sess.get('state') in _CLOSED_STATES:
            return
        event = _parse_line(raw)
        if event is None:
            continue
        kind = str(event.get('event') or '').lower()
        if kind == 'qr':
            picture = _qr_from_event(event, sess['home'])
            if picture:
                _show_qr(sess, picture)
            continue
        bare_success = not kind and (event.get('ownId') or event.get('own_id'))
        if kind in _SUCCESS_EVENTS or bare_success:
            _finish_once(sess, event)
            return
        if kind in _ERROR_EVENTS:
            reason = (
                event.get('message')
                or event.get('error')
                or localefmt.chu('Đăng nhập thất bại', 'Sign-in failed')
            )
            _fail(sess, str(reason))
            return


def _reader(sid):
    sess = _sessions.get(sid)
    if not sess:
        return
    proc = sess['proc']
    try:
        _read_events(sess, proc)
    except Exception as exc:
        _fail(sess, f'{type(exc).__name__}: {exc}')
    finally:
        try:
            exit_code = proc.wait(timeout=5)
        except Exception:
            # Still alive after its last line: kill the whole tree before the folder may be deleted.
            cancel(sid, keep=True)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            exit_code = None
        with _lock:
            # A clean exit after a QR was shown, with no success event caught, counts as success.
            clean_exit = exit_code == 0 and sess.get('qr')
            if clean_exit and sess.get('state') not in _CLOSED_STATES:
                _finish_once(sess, {})
            message = localefmt.chu('Đăng nhập chưa hoàn tất', 'Sign-in did not complete')
            if exit_code:
                message += f' (exit {exit_code})'
            tail = _stderr_tail(sess)
            if tail:
                message += f': {tail}'
            _fail(sess, message)
        if sess.get('drop_home') or sess.get('state') != 'done':
            # Failed, cancelled, expired and duplicate sign-ins leave a folder nobody will use (a
            # duplicate one even holds a working login of an account connected elsewhere); every
            # attempt used to leave one behind. A renewing sign-in copied its session out (`_renew`),
            # so its folder is spent as well.
            shutil.rmtree(sess['home'], ignore_errors=True)


def _watchdog(sid):
    time.sleep(_TIMEOUT)
    sess = _sessions.get(sid)
    state = sess.get('state') if sess else None
    if state not in _OPEN_STATES:
        return
    if state == 'qr':
        message = localefmt.chu(
            'Mã QR hết hạn, bấm thử lại', 'The QR code expired, press try again'
        )
    else:
        minutes = max(1, _TIMEOUT // 60)
        message = localefmt.chu(
            f'Sau {minutes} phút Zalo vẫn chưa gửi mã QR. '
            'Xem máy chạy Naota có vào được mạng không, rồi bấm thử lại.',
            f'Zalo sent no QR code within {minutes} minutes. '
            'Check that the machine running Naota is online, then press try again.',
        )
        tail = _stderr_tail(sess)
        if tail:
            message += f' ({tail})'
    _fail(sess, message)
    if sess.get('state') == 'error':
        cancel(sid, keep=True)


def _waiting_sign_in(label, conn_id):
    """sid of a sign-in still waiting for its scan, updated for the newest dialog; None if none."""
    with _lock:
        for sid, sess in list(_sessions.items()):
            if sess.get('state') not in _OPEN_STATES or sess['proc'].poll() is not None:
                continue
            fresh_label = (label or '').strip()
            if fresh_label:
                sess['label'] = fresh_label
            # Whatever dialog opened last decides what the scan is for.
            sess['target'] = conn_id
            return sid
    return None


def start(label=None, conn_id=None):
    """Begin a QR sign-in. Returns {ok, sid} or {ok: False, error}.

    `conn_id` names a saved Zalo connection to sign in again ("Reconnect" on its card); the scan then
    renews that connection's session instead of adding a new connection (`_finish_ok`).

    A sign-in still waiting for its scan is returned instead of starting another. Reopening the
    dialog, or the page after F5, used to launch one more CLI and one more session folder each time,
    every one showing a different QR code."""
    _sweep()
    conn_id = conn_id.strip() if conn_id else ''
    if conn_id and not _connection(conn_id):
        return {
            'ok': False,
            'error': localefmt.chu(
                'Không tìm thấy kết nối Zalo này', 'This Zalo connection was not found'
            ),
        }
    reused = _waiting_sign_in(label, conn_id)
    if reused is not None:
        return {'ok': True, 'sid': reused}
    command = _npx_argv()
    if not command:
        return {
            'ok': False,
            'error': localefmt.chu(
                'Cần cài Node.js 20+ (lệnh npx) trên máy chạy Naota - tải tại nodejs.org',
                'Node.js 20+ (the npx command) must be installed on the machine running Naota - '
                'download it at nodejs.org',
            ),
        }
    sid = uuid.uuid4().hex[:10]
    # The sid goes into the folder name so two accounts given the SAME nickname still get separate
    # homes: the CLI's active account is global per home, and a shared home lets the second account
    # overwrite the first.
    folder_name = f'zalo-{mcp_store._slugify(label or "zalo")}-{sid[:6]}'
    home = str(STATE_DIR / 'connector-home' / folder_name)
    os.makedirs(home, exist_ok=True)
    child_env = {**os.environ, 'HOME': home, 'USERPROFILE': home}
    # Windows: no console window flashes up for npx (the shared helper). Elsewhere: a process group
    # of its own, so `cancel` and the QR timeout reach npx AND the node CLI beneath it via
    # `winproc.kill_tree`. Previously only npx died and the CLI lived on with the fresh session
    # folder.
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding='utf-8',
            errors='replace',
            env=child_env,
            **(winproc.kwargs_no_window() or {'start_new_session': True}),
        )
    except OSError as exc:
        shutil.rmtree(home, ignore_errors=True)
        return {
            'ok': False,
            'error': localefmt.chu(f'Không chạy được npx: {exc}', f'Could not run npx: {exc}'),
        }
    sess = {
        'state': 'starting',
        'qr': '',
        'label': (label or '').strip(),
        'target': conn_id,
        'conn_id': '',
        'error': '',
        'proc': proc,
        'home': home,
        'ts': time.time(),
    }
    with _lock:
        _sessions[sid] = sess
    workers = ((_reader, sid), (_watch_folder, sid), (_watchdog, sid), (_drain_stderr, sess))
    for worker, argument in workers:
        threading.Thread(target=worker, args=(argument,), daemon=True).start()
    return {'ok': True, 'sid': sid}


def status(sid):
    sess = _sessions.get(sid)
    if sess is None:
        return {
            'state': 'error',
            'error': localefmt.chu(
                'Phiên đăng nhập không tồn tại (hết hạn?)',
                'The sign-in session does not exist (expired?)',
            ),
        }
    view = {'state': sess['state']}
    for field in ('qr', 'label', 'conn_id', 'error'):
        view[field] = sess.get(field, '')
    view['renewed'] = bool(sess.get('renewed'))
    return view


def cancel(sid, keep=False):
    sess = _sessions.get(sid)
    if not sess:
        return {'ok': True}
    if not keep:
        _fail(sess, localefmt.chu('Đã huỷ', 'Cancelled'))
    proc = sess['proc']
    try:
        if proc.poll() is None:
            # Kill the WHOLE tree, not just the launcher. On Windows npx runs under `cmd.exe /c`, so
            # kill() would only end the shell while the node grandchild lives on, still locking the
            # session folder; deleting the connection later would then fail without a word.
            if not winproc.kill_tree(proc.pid):
                proc.kill()
    except Exception:
        pass
    return {'ok': True}
