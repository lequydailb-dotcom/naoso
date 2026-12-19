"""Delete a connection CLEANLY: everything it ever wrote to disk, in a fixed order, behind a guard.

WHY THIS IS ITS OWN MODULE. Before it existed, nobody could say what a connection might leave
behind. Each writer wrote on its own, and `/connect/delete` called four cleanup functions and
called it done. Measured on one server: 5 orphaned `connector-home/zalo-*` folders with not a
single Zalo connection left, and one of them still held a signed-in session credential. "Delete
connection" left behind exactly the thing the user pressed the button to get rid of.

Three concrete bugs fixed here:

1. **The child process lived 15 more minutes.** `/connect/delete` ran
   `mcp_store.delete_connection` FIRST and only then `mcp_hub.invalidate_cache`, and the latter
   goes through `list_connections()` to find sessions to close. The row was already gone, so its
   own session was never closed and stayed up until `mcp_client._IDLE_TTL` = 900 seconds.
   `/connect/relogin` right below did it correctly by calling `pool.invalidate(cid)`; only the
   delete path forgot.

2. **Nobody removed `connector-home/`.** Two places write there (`mcp_store.resolved` and
   `zalo_login.start`) and none removes anything. Worse, they name folders in TWO different
   shapes (`<connector_id>-<slug>` and `zalo-<slug>-<sid6>`), so deriving the path from id and
   slug misses precisely the folders a QR scan creates, which are the ones holding credentials.

3. **The capability registry only soft-deleted.** `capability_registry` sets `active=0`, and only
   when someone refreshes that very brain, so tool names of a deleted connection stayed in the
   FTS index forever.

ORDERING RULE: SILENCE FIRST, DELETE AFTER. The stdio process must be fully dead BEFORE its home
folder is removed. While alive it holds locks on files inside: on Windows the delete fails, on
POSIX it only HALF happens, and both fail silently. That is why
`mcp_client.SessionPool.close_now` exists next to the fire-and-forget `invalidate`.

SAFETY RULE: EVERY PATH GOES THROUGH `_ben_trong`. `config.home_dir` can be set by the USER
through `POST /connect/update`. Without a guard, "delete connection" would be an rmtree pointed
wherever anyone likes."""

from __future__ import annotations

import json
import shutil
import sys
import time
from contextlib import suppress
from pathlib import Path

import localefmt
from config import STATE_DIR

TRASH_DIR = STATE_DIR / 'purge-trash'
HOME_DIR = STATE_DIR / 'connector-home'
CRED_DIR = STATE_DIR / 'connector-cred'
FILES_DIR = STATE_DIR / 'connector-files'

# Days a stashed folder stays in the trash before it is removed for good.
TRASH_DAYS = 30

_DAY_S = 86400


def _warn(message: str) -> None:
    print(f'[purge] {message}', file=sys.stderr)


def _logged(label: str, job) -> None:
    """Run `job()`; a failure is reported on stderr and never stops the caller."""
    try:
        job()
    except Exception as exc:
        _warn(f'{label}: {exc}')


def _attempt(job, fallback):
    """`job()`, or `fallback` when it raises anything."""
    try:
        return job()
    except Exception:
        return fallback


def _store():
    import mcp_store

    return mcp_store


def _pool():
    from mcp_client import pool

    return pool


def _api_map():
    import api_map

    return api_map


def _load_connection(cid: str) -> dict | None:
    return _store().get_connection(cid)


def _not_found() -> dict:
    return {'ok': False, 'error': localefmt.chu('Không tìm thấy kết nối', 'Connection not found')}


def _resolved(path: Path, base: Path):
    """Both paths with every symlink followed, or None when either cannot be resolved."""
    with suppress(OSError):
        return path.resolve(), base.resolve()
    return None


def _ben_trong(path: Path, base: Path) -> bool:
    """Whether `path` really lies inside `base` once all symlinks are followed.

    Resolving BOTH sides is what matters: resolving only one lets a `connector-home/x` symlink
    that points outside slip through."""
    pair = _resolved(path, base)
    return pair is not None and (pair[0] == pair[1] or pair[1] in pair[0].parents)


def _an_toan_de_xoa(path: Path, base: Path) -> bool:
    """Last guard before any rmtree: inside `base`, and NOT `base` itself."""
    if not path or not _ben_trong(path, base):
        return False
    pair = _resolved(path, base)
    return pair is not None and pair[0] != pair[1]


def _thu_muc_home(connection: dict) -> list[Path]:
    """Every isolated home folder that may belong to this connection.

    `config.home_dir` comes FIRST because it is the path really used at run time
    (`mcp_store.resolved` treats it as the source of truth). A PREFIX scan follows, because
    `zalo_login` names folders `zalo-<slug>-<sid6>` rather than `<connector_id>-<slug>`: deriving
    the name from the formula alone misses exactly the folders holding credentials."""
    found: list[Path] = []
    declared = ((connection.get('config') or {}).get('home_dir') or '').strip()
    if declared and _an_toan_de_xoa(Path(declared), HOME_DIR):
        found.append(Path(declared))
    elif declared:
        # The user pointed the home outside the area NAOSO manages. Leave it alone, but SAY so
        # rather than skipping quietly, or they would believe it was deleted.
        _warn(f'bo qua home ngoai vung: {declared}')
    connector = connection.get('connector_id') or ''
    slug = connection.get('slug') or ''
    scan = connector and slug and HOME_DIR.is_dir()
    for candidate in HOME_DIR.glob(f'{connector}-{slug}*') if scan else ():
        fresh = candidate not in found
        if fresh and candidate.is_dir() and _an_toan_de_xoa(candidate, HOME_DIR):
            found.append(candidate)
    return found


def _cred_dir(connection: dict) -> Path | None:
    connector = connection.get('connector_id') or ''
    suffix = connection.get('slug') or connection.get('id') or ''
    folder = CRED_DIR / f'{connector}-{suffix}' if connector else None
    usable = folder is not None and folder.is_dir() and _an_toan_de_xoa(folder, CRED_DIR)
    return folder if usable else None


def _secret_files(cid: str) -> list[Path]:
    present = bool(cid) and FILES_DIR.is_dir()
    matches = FILES_DIR.glob(f'{cid}-*') if present else ()
    return [item for item in matches if _an_toan_de_xoa(item, FILES_DIR)]


def _size_of(path: Path) -> int:
    """Bytes taken by a file or a whole folder tree; 0 on any error."""
    total = 0
    with suppress(OSError):
        files = [path] if path.is_file() else [item for item in path.rglob('*') if item.is_file()]
        total = sum(item.stat().st_size for item in files)
    return total


def _item(kind: str, vi: str, en: str, n: int, **extra) -> dict:
    return {'kind': kind, 'label': localefmt.chu(vi, en), 'n': n, **extra}


def _plan_items(cid: str, connection: dict) -> list[dict]:
    from mcp_hub import audit_tail
    from mcp_store import holds_last_key

    home_dirs = _thu_muc_home(connection)
    cred_dir = _cred_dir(connection)
    secret_files = _secret_files(cid)
    items = [_item('connection', 'Kết nối và khoá đã lưu', 'Connection and saved keys', 1)]
    # The last stored copy of a Google key: Google never shows it again, so say so right here.
    if _attempt(lambda: holds_last_key(cid), False):
        items.append(
            _item(
                'last_key',
                'Key Google cuối cùng còn lưu trong NAOSO',
                'The last copy of this Google key in NAOSO',
                1,
                note=localefmt.chu(
                    'Google chỉ cho xem key này một lần. Muốn giữ thì đấu dịch vụ Google khác '
                    'bằng key này trước.',
                    'Google shows this key only once. To keep it, connect another Google '
                    'service with it first.',
                ),
            )
        )
    operations = _attempt(lambda: _api_map().operation_count(cid), None)
    if operations is not None:
        items.append(_item('api_map', 'Bản đồ API đã lưu', 'Saved API map', operations))
    secrets = connection.get('secrets')
    if secrets:
        items.append(
            _item(
                'secrets',
                'Khoá hoặc mật khẩu đã mã hoá',
                'Encrypted keys or passwords',
                len(secrets or {}),
            )
        )
    if home_dirs:
        items.append(
            _item(
                'home',
                'Phiên đăng nhập riêng của kết nối',
                "The connection's own sign-in session",
                len(home_dirs),
                bytes=sum(map(_size_of, home_dirs)),
                paths=[str(folder) for folder in home_dirs],
            )
        )
    if cred_dir:
        items.append(
            _item(
                'cred',
                'Kho token connector tự giữ',
                'Token store kept by the connector',
                1,
                bytes=_size_of(cred_dir),
                paths=[str(cred_dir)],
            )
        )
    if secret_files:
        items.append(
            _item(
                'files',
                'Tệp bí mật đã ghi ra đĩa',
                'Secret files written to disk',
                len(secret_files),
                bytes=sum(map(_size_of, secret_files)),
            )
        )
    log_lines = _attempt(lambda: len(audit_tail(limit=100000, conn_id=cid)), 0)
    if log_lines:
        items.append(
            _item(
                'audit',
                'Dòng nhật ký gọi tool',
                'Tool call log lines',
                log_lines,
                note=localefmt.chu(
                    'Mặc định GIỮ LẠI, chỉ xoá tên hiển thị.',
                    'KEPT by default, only the display name is removed.',
                ),
            )
        )
    return items


def plan_connection(cid: str) -> dict:
    """List EXACTLY what `purge_connection` would delete, deleting nothing.

    The confirm dialog in the UI is drawn from this very result, so the warning can never drift
    from what really happens; written apart, the two are sure to diverge within months."""
    from mcp_catalog import get as catalog_entry

    connection = _load_connection(cid)
    if not connection:
        return _not_found()
    entry = catalog_entry(connection.get('connector_id')) or {}
    items = _plan_items(cid, connection)
    summary = {
        'ok': True,
        'id': cid,
        'label': connection.get('label') or cid,
        'connector_id': connection.get('connector_id'),
        'connector_name': entry.get('name') or connection.get('connector_id'),
        # The warning lives in the CATALOG, not hard-coded in JS: it is a property of the
        # connector (a lost QR session is truly lost), so it travels with the connector.
        'warning': entry.get('purge_warning') or '',
        'busy': _pool().dang_ban_theo_key(cid),
        'items': items,
    }
    return summary


def _stash(cid: str, connection: dict, targets: list[Path], report: dict) -> bool:
    """Move `targets` into a fresh trash folder with a manifest of where each came from.

    False when the move failed part way; whatever is still in place is then deleted outright."""
    bin_dir = TRASH_DIR / f'conn-{cid}__{int(time.time())}'
    moves = []
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
        for source in targets:
            dest = bin_dir / source.name
            shutil.move(str(source), str(dest))
            moves.append({'from': str(source), 'to': str(dest)})
            report['moved'].append(str(source))
        manifest = {
            'conn_id': cid,
            'label': connection.get('label'),
            'connector_id': connection.get('connector_id'),
            'ts': time.time(),
            'paths': moves,
        }
        text = json.dumps(manifest, ensure_ascii=False, indent=1)
        (bin_dir / 'manifest.json').write_text(text, encoding='utf-8')
    except OSError as exc:
        _warn(f'chuyen vao thung rac that bai, xoa thang: {exc}')
        return False
    return True


def _remove_now(targets: list[Path], report: dict) -> None:
    for folder in filter(Path.exists, targets):
        try:
            shutil.rmtree(folder, ignore_errors=True)
            report['removed'].append(str(folder))
        except OSError as exc:
            _warn(f'rmtree {folder}: {exc}')


def _delete_api_map(cid: str) -> bool:
    """Delete the connection's saved API map (api_map.py): no secret, but the connection's data."""
    return _api_map().delete(cid)


def _drop_rest(cid: str, purge_audit: bool, report: dict) -> None:
    """Steps 3 and 4: remove everything else, then refresh the hub.

    Each removal runs on its own, since one failure must not block the rest: stopping half way
    leaves the very half-done state this module exists to end."""
    import mcp_hub
    from capability_registry import get_registry
    from connect_health import forget as forget_health
    from oauth_mcp import forget as forget_oauth

    steps = [
        ('oauth', lambda: forget_oauth(cid)),
        ('health', lambda: forget_health(cid)),
        ('rate', lambda: mcp_hub.forget_rate(cid)),
        ('registry', lambda: get_registry().drop_connection(cid)),
        # delete_connection handles connector-files/<cid>-* and the cred folder itself; it runs
        # only AFTER the stash in step 2.
        ('store', lambda: _store().delete_connection(cid)),
        # Once the connection is gone, an import still reading the API description checks the
        # connection exists before writing (api_map.import_for_connection), so no map can come
        # back after this step.
        ('api_map', lambda: _delete_api_map(cid)),
    ]
    for name, step in steps:
        try:
            step()
        except Exception as exc:
            _warn(f'{name}: {type(exc).__name__}: {exc}')
            report.setdefault('errors', []).append(f'{name}: {exc}')
        else:
            report['removed'].append(name)

    # The call log is KEPT by default with only its label dropped; see `mcp_hub.audit_scrub`.
    def scrub_log():
        scrubbed = mcp_hub.audit_scrub(cid, drop=bool(purge_audit))
        bucket = report['removed'] if purge_audit else report['kept']
        bucket.append(f'audit:{scrubbed}')

    _logged('audit', scrub_log)
    # 4. REFRESH. With the row gone, the next tool discovery rebuilds the route table.
    _logged('invalidate', mcp_hub.invalidate_cache)


async def purge_connection(cid: str, *, mode: str = 'trash', purge_audit: bool = False) -> dict:
    """Delete the connection and every trace of it, in the fixed order of the module docstring.

    `mode="trash"` moves credential folders into `purge-trash/` (removed for good after 30 days)
    instead of deleting at once: rescanning a Zalo QR means picking up the phone, so a misclick
    should not cost that. `mode="hard"` deletes straight away."""
    connection = _load_connection(cid)
    if not connection:
        return _not_found()

    # 1. SILENCE. Really wait instead of fire-and-forget: step 2 is about to move folders this
    #    process holds locks on. A tool call still running means STOP, since closing the stdio
    #    session kills the whole process tree, which might be placing a real order.
    sessions = _pool()
    if sessions.dang_ban_theo_key(cid):
        refusal = localefmt.chu(
            'Kết nối đang chạy dở một việc. Chờ nó xong rồi xoá.',
            'The connection is in the middle of a job. Wait for it to finish, then delete.',
        )
        return {'ok': False, 'busy': True, 'error': refusal}
    closed = await sessions.close_now(cid)

    report: dict = {
        'ok': True,
        'id': cid,
        'label': connection.get('label') or cid,
        'closed_session': closed,
        'moved': [],
        'removed': [],
        'kept': [],
    }

    # 2. SNAPSHOT (trash mode only): move credential folders to the trash with a note of their
    #    original place, so they can still be restored.
    candidates = [*_thu_muc_home(connection), _cred_dir(connection)]
    targets = [folder for folder in candidates if folder and folder.exists()]
    stashed = mode == 'trash' and (not targets or _stash(cid, connection, targets, report))
    if not stashed:
        _remove_now(targets, report)

    # 3 and 4. REMOVE whatever is left, then REFRESH.
    _drop_rest(cid, purge_audit, report)
    return report


def _drop_api_map(cid: str) -> bool:
    """The connection's saved API map (api_map.py). It holds no secret, but it is the connection's own data."""
    import api_map
    return api_map.delete(cid)


def gc_trash(days: int = TRASH_DAYS) -> int:
    """Remove for good what has been in the trash longer than `days` days; returns how many."""
    cutoff = time.time() - days * _DAY_S
    removed = 0
    for folder in list(TRASH_DIR.iterdir()) if TRASH_DIR.is_dir() else ():
        with suppress(OSError):
            expired = folder.is_dir() and folder.stat().st_mtime < cutoff
            if expired and _an_toan_de_xoa(folder, TRASH_DIR):
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
    return removed
