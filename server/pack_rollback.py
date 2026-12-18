"""Go back to the version of a Store pack that ran before its last update.

An update used to delete the old folder the moment the new one was in place, so a new release
that broke something (a tool that stopped answering, a channel that went quiet) left the owner
with no way back except waiting for the author. Now `pack_install.cai` hands the old folder and
its ledger row to `keep`, and the Store card offers "Back to <version>".

One kept copy per pack, in `packs-previous/<id>/` beside `packs-previous/<id>.json` (the ledger
row it ran with). Going back SWAPS the two: the version that was running becomes the kept one, so
the same button then reads "Back to <newer version>" and undoes the rollback.

Checked before a swap, so a rollback never leaves a half-working pack:
  - the kept folder still loads as a pack (manifest, id, spec) and still fits THIS Naota version
    (`compat.app`): after a Naota update an old pack may no longer fit;
  - its code is the code the owner consented to (the `code_digest` of its row), so a file changed
    on disk while it sat aside is refused instead of run.
The on/off switch stays where the owner has it now: going back never turns a pack on by itself.

Uninstalling a pack drops its kept copy too (`forget`). The pack's own data (`plugin-data/`) is
shared by both versions and is never touched here.
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

import localefmt
import packs
from config import STATE_DIR

PREVIOUS_DIR = STATE_DIR / 'packs-previous'
# Ledger fields that describe one version; the rest (enabled, disabled_reason...) stay as they are.
VERSION_FIELDS = (
    'version',
    'tier',
    'installed_at',
    'sha256',
    'source',
    'code_digest',
    'connectors',
    'plugins',
)


def _folder(pid: str) -> Path:
    return PREVIOUS_DIR / pid


def _row_file(pid: str) -> Path:
    return PREVIOUS_DIR / f'{pid}.json'


def _safe_id(pid: str) -> bool:
    return bool(packs._ID_RE.match(str(pid or '')))


def _read_row(pid: str) -> Optional[dict]:
    try:
        row = json.loads(_row_file(pid).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) else None


def _write_row(pid: str, row: dict) -> None:
    PREVIOUS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _row_file(pid).with_suffix('.json.tmp')
    tmp.write_text(json.dumps(row, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(_row_file(pid))


def _remove_tree(path: Path) -> None:
    if path.is_dir() and PREVIOUS_DIR.resolve() in path.resolve().parents:
        trash = PREVIOUS_DIR / f'.trash-{path.name}-{int(time.time() * 1000)}'
        try:
            path.replace(trash)
        except OSError:
            trash = path
        shutil.rmtree(trash, ignore_errors=True)


def keep(pid: str, old_folder: Path, old_row: Optional[dict], new_sha: str = '') -> bool:
    """Set the folder an update just replaced aside as the pack's previous version.

    Returns False (and the caller deletes the folder as before) when there is nothing worth
    keeping: no ledger row (a pack dropped in by hand never went through consent), or the very same
    zip installed again."""
    if not _safe_id(pid) or not isinstance(old_row, dict) or not old_folder.is_dir():
        return False
    if new_sha and str(old_row.get('sha256') or '') == new_sha:
        return False
    try:
        PREVIOUS_DIR.mkdir(parents=True, exist_ok=True)
        _remove_tree(_folder(pid))
        old_folder.replace(_folder(pid))
        _write_row(pid, {k: old_row.get(k) for k in VERSION_FIELDS if k in old_row})
    except OSError as e:
        print(f'[packs] keeping the previous version of {pid}: {e}', file=sys.stderr)
        return False
    return True


def previous_of(pid: str) -> Optional[dict]:
    """{"version", "installed_at"} of the kept version of `pid`, or None."""
    if not _safe_id(pid) or not _folder(pid).is_dir():
        return None
    row = _read_row(pid)
    if row is None:
        return None
    return {'version': str(row.get('version') or ''), 'installed_at': row.get('installed_at')}


def all_previous() -> dict:
    """{pack id: previous_of(id)} for every pack with a kept version (the Store page reads it)."""
    out = {}
    if not PREVIOUS_DIR.is_dir():
        return out
    for path in PREVIOUS_DIR.glob('*.json'):
        info = previous_of(path.stem)
        if info:
            out[path.stem] = info
    return out


def forget(pid: str) -> None:
    """Drop the kept version of `pid` (the pack was uninstalled)."""
    if not _safe_id(pid):
        return
    _remove_tree(_folder(pid))
    try:
        _row_file(pid).unlink()
    except OSError:
        pass


def _fail(code: str, vi: str, en: str) -> dict:
    return {'ok': False, 'code': code, 'error': localefmt.chu(vi, en)}


def _check_kept(pid: str, row: dict) -> Optional[dict]:
    """None when the kept folder can run here, else the refusal to show."""
    import pack_install

    loaded = packs._nap_mot(_folder(pid), set())
    if not loaded.get('ok'):
        return _fail(
            'not_loadable',
            f'Bản cũ không dùng được với bản Naota này: {loaded.get("error") or "lỗi không rõ"}',
            f'The previous version does not work with this Naota: {loaded.get("error") or "unknown"}',
        )
    if str(row.get('code_digest') or '') != pack_install._digest_ma(_folder(pid)):
        return _fail(
            'changed',
            'Mã của bản cũ đã bị đổi trên máy từ lúc cất, Naota không chạy nó. Cài lại từ Chợ ứng dụng.',
            'The code of the previous version changed on disk since it was kept, so Naota will not '
            'run it. Install the pack again from the Store.',
        )
    return None


def restore(pid: str) -> dict:
    """Swap the running version of `pid` with its kept one. Returns {"ok", "version", "previous"}."""
    import pack_install

    pid = str(pid or '').strip()
    ledger = pack_install.doc_so()
    current_row = ledger.get(pid)
    kept_row = _read_row(pid) if _safe_id(pid) else None
    live = packs.PACKS_DIR / pid
    if not isinstance(current_row, dict) or not live.is_dir():
        return _fail('not_installed', 'Gói này chưa được cài', 'This pack is not installed')
    if kept_row is None or not _folder(pid).is_dir():
        return _fail(
            'no_previous',
            'Gói này không có bản trước để quay lại',
            'No previous version to go back to',
        )
    refused = _check_kept(pid, kept_row)
    if refused:
        return refused

    # Stop the running code before its folder moves (as an uninstall does).
    try:
        import plugins_host

        for slug in current_row.get('plugins') or []:
            plugins_host.unload(slug)
    except Exception as e:  # noqa: BLE001 - a plugin that will not stop does not block the swap
        print(f'[packs] stopping {pid} before going back: {e}', file=sys.stderr)

    parked = PREVIOUS_DIR / f'.swap-{pid}-{int(time.time() * 1000)}'
    try:
        live.replace(parked)
        try:
            _folder(pid).replace(live)
        except OSError:
            parked.replace(live)  # put the running version back: nothing changed
            raise
        parked.replace(_folder(pid))
    except OSError as e:
        return _fail(
            'move_failed',
            f'Không đổi được thư mục gói: {e}',
            f'Could not swap the pack folders: {e}',
        )

    swapped_row = dict(current_row)
    for key in VERSION_FIELDS:
        swapped_row.pop(key, None)
    swapped_row.update({k: kept_row[k] for k in VERSION_FIELDS if k in kept_row})
    swapped_row['restored_at'] = time.time()
    ledger[pid] = swapped_row
    _write_row(pid, {k: current_row.get(k) for k in VERSION_FIELDS if k in current_row})
    pack_install._ghi_so(ledger)
    try:
        import plugins_host

        plugins_host.invalidate()
    except Exception:  # noqa: BLE001
        pass
    packs.invalidate()
    return {
        'ok': True,
        'id': pid,
        'version': str(swapped_row.get('version') or ''),
        'previous': previous_of(pid),
    }


def undo_failed_update(pid: str) -> bool:
    """Right after an update whose new version does not load: put the kept version back.

    The ledger still holds the old row at that point (the update writes it last), so only the
    folders swap back. Returns True when the old version is running again."""
    live = packs.PACKS_DIR / pid
    if not _safe_id(pid) or not _folder(pid).is_dir() or not live.is_dir():
        return False
    broken = PREVIOUS_DIR / f'.broken-{pid}-{int(time.time() * 1000)}'
    try:
        live.replace(broken)
        _folder(pid).replace(live)
    except OSError as e:
        print(f'[packs] putting {pid} back after a failed update: {e}', file=sys.stderr)
        if broken.is_dir() and not live.exists():
            broken.replace(live)
        return False
    shutil.rmtree(broken, ignore_errors=True)
    try:
        _row_file(pid).unlink()
    except OSError:
        pass
    packs.invalidate()
    return True
