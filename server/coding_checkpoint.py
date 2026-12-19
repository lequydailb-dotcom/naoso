"""AUTOMATIC restore points for Coding sessions, and a safe Undo.

Why this exists
---------------
In a Coding session the API engines have a real terminal and edit files piece by piece. A model
breaking something is routine, and the manual restore point (`coding_store.tao_diem_hoi`) does not
cover it: that is a git tag a PERSON creates by hand, it only exists in a folder that is already a
repo with a commit, and going back uses `git reset --hard`, which also wipes whatever the user
changed by hand after the tag.

This module takes a restore point AUTOMATICALLY, right before the first change-making action of
every chat turn, and restores selectively. The design follows `tools/checkpoint_manager.py` of
Hermes Agent (github.com/NousResearch/hermes-agent, MIT):

- A separate "shadow" git store at `STATE_DIR/checkpoints/store`, used through its own GIT_DIR,
  GIT_WORK_TREE and GIT_INDEX_FILE. It NEVER touches the user's `.git`, index, stash or branches,
  and works in folders that are not repos at all.
- Each restore point is an orphan commit held by its own ref, so dropping an old one is just
  deleting the ref.
- A "safe" Undo only puts back files the model touched. Files the user edited AFTER the model last
  worked are left alone and listed. The two are told apart by a ledger of content hashes for the
  files the model wrote through tools, plus the time the model was last active in the session (a
  file changed after that belongs to the person).

Nothing here may ever break a chat turn: every public function swallows errors and returns a
sentence that can be shown.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import winproc
from config import STATE_DIR

GOC = STATE_DIR / 'checkpoints'
KHO = GOC / 'store'
SO = GOC / 'so.json'

GIU_MOC = 20  # restore points kept per working folder
KHO_TOI_DA_MB = 500
FILE_TOI_DA_MB = 10
FILE_TOI_DA_SO = 50_000
GIT_TIMEOUT = 30

_MB = 1_048_576
_IGNORED = (
    'node_modules/',
    '.venv/',
    'venv/',
    '__pycache__/',
    '*.pyc',
    '.mypy_cache/',
    '.pytest_cache/',
    '.ruff_cache/',
    '.tox/',
    '.next/',
    '.nuxt/',
    '.cache/',
    'dist/',
    'build/',
    'target/',
    '.worktrees/',
    '.DS_Store',
)
_SKIPPED_DIRS = {entry.rstrip('/') for entry in _IGNORED if entry.endswith('/')} | {'.git'}
_IDENTITY = {
    'GIT_AUTHOR_NAME': 'Naota',
    'GIT_AUTHOR_EMAIL': 'naota@localhost',
    'GIT_COMMITTER_NAME': 'Naota',
    'GIT_COMMITTER_EMAIL': 'naota@localhost',
    'GIT_TERMINAL_PROMPT': '0',
    'GIT_CONFIG_NOSYSTEM': '1',
    'LC_ALL': 'C',
}

_LOCK = threading.RLock()
# The current turn number of each session, and which turn already has a point for which folder.
_TURNS: Dict[str, int] = {}
_TAKEN: Dict[Tuple[str, str], int] = {}
# Content hashes of files the model wrote: {sid: {path: sha256}}.
_WRITTEN: Dict[str, Dict[str, str]] = {}
# When the model last did something that can change files in the session (write, edit, command).
_LAST_ACTIVE: Dict[str, float] = {}


class LoiMoc(Exception):
    pass


def _git_binary() -> str:
    found = shutil.which('git')
    if not found:
        raise LoiMoc('máy không có git')
    return found


def _git_env(ws: str, index: Path) -> Dict[str, str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    env['GIT_DIR'] = str(KHO)
    env['GIT_WORK_TREE'] = str(ws)
    env['GIT_INDEX_FILE'] = str(index)
    env.update(_IDENTITY)
    return env


def _git(
    args: List[str], ws: str, index: Path, inp: Optional[bytes] = None, bytes_out: bool = False
):
    """Run git against the shadow store with `ws` as the work tree; LoiMoc on failure."""
    command = [_git_binary(), '-c', 'core.autocrlf=false', '-c', 'core.quotepath=false', *args]
    done = subprocess.run(
        command,
        cwd=str(ws),
        env=_git_env(ws, index),
        input=inp,
        capture_output=True,
        timeout=GIT_TIMEOUT,
        creationflags=winproc.no_window(),
    )
    if done.returncode != 0:
        complaint = (done.stderr or b'').decode('utf-8', 'replace').strip()[:300]
        raise LoiMoc(complaint or f'git {args[0]} lỗi')
    if bytes_out:
        return done.stdout
    return done.stdout.decode('utf-8', 'replace')


def _workspace_key(ws: str) -> str:
    return hashlib.sha256(str(Path(ws).resolve()).encode('utf-8')).hexdigest()[:16]


def _index(ws: str, scratch: bool = False) -> Path:
    """The git index file for `ws`; `scratch` gives a one-off file the caller removes."""
    folder = GOC / 'index'
    folder.mkdir(parents=True, exist_ok=True)
    key = _workspace_key(ws)
    return folder / (f'{key}-{uuid.uuid4().hex[:6]}.tmp' if scratch else key)


def _ensure_store() -> None:
    if (KHO / 'HEAD').is_file():
        return
    KHO.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [_git_binary(), 'init', '--bare', '-q', str(KHO)],
        capture_output=True,
        timeout=GIT_TIMEOUT,
        creationflags=winproc.no_window(),
    )
    info = KHO / 'info'
    info.mkdir(exist_ok=True)
    (info / 'exclude').write_text('\n'.join(_IGNORED) + '\n', encoding='utf-8')


def _load_ledger() -> dict:
    try:
        return json.loads(SO.read_text(encoding='utf-8'))
    except Exception:
        return {}


def _save_ledger(ledger: dict) -> None:
    GOC.mkdir(parents=True, exist_ok=True)
    staging = SO.with_suffix('.tmp')
    staging.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(staging, SO)


def _store_mb() -> float:
    total = 0
    for folder, _subdirs, names in os.walk(KHO):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(folder, name))
            except OSError:
                pass
    return total / _MB


def _quet(ws: str) -> Tuple[bool, List[str], str]:
    """(may it be snapshotted, files too large to include, the reason when it may not)."""
    root = Path(ws).resolve()
    if str(root) in ('/', str(Path.home().resolve())) or len(root.parts) <= 1:
        return False, [], 'thư mục làm việc là gốc ổ đĩa hoặc thư mục home'
    oversized, seen = [], 0
    limit = FILE_TOI_DA_MB * _MB
    for folder, subdirs, names in os.walk(root):
        subdirs[:] = [name for name in subdirs if name not in _SKIPPED_DIRS]
        for name in names:
            seen += 1
            if seen > FILE_TOI_DA_SO:
                return False, [], f'thư mục có hơn {FILE_TOI_DA_SO:,} file'
            full = os.path.join(folder, name)
            try:
                if os.path.getsize(full) > limit:
                    oversized.append(os.path.relpath(full, root).replace('\\', '/'))
            except OSError:
                pass
    return True, oversized, ''


def _snapshot(ws: str, index: Path) -> str:
    """Record the current state of `ws` as a tree in the shadow store and return the tree id."""
    allowed, oversized, reason = _quet(ws)
    if not allowed:
        raise LoiMoc(reason)
    _git(['add', '-A', '--ignore-errors', '--', '.'], ws, index)
    if oversized:
        try:
            _git(['rm', '-q', '--cached', '--ignore-unmatch', '--', *oversized], ws, index)
        except LoiMoc:
            pass
    return _git(['write-tree'], ws, index).strip()


def _drop_ref(ref: str, ws: str, index: Path) -> None:
    _git(['update-ref', '-d', ref], ws, index)


# ---------------------------------------------------------------- turns and activity


def luot_moi(sid: str) -> None:
    """A new chat turn started in the session, so the next change gets a fresh restore point."""
    if not sid:
        return
    with _LOCK:
        _TURNS[sid] = _TURNS.get(sid, 0) + 1


def ghi_nhan_hoat_dong(sid: str, path: Optional[Path] = None) -> None:
    """The model just did something that can change files: note the time, and hash the file if known."""
    if not sid:
        return
    with _LOCK:
        _LAST_ACTIVE[sid] = time.time()
        if path is None:
            return
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            key = str(Path(path).resolve())
        except OSError:
            return
        _WRITTEN.setdefault(sid, {})[key] = digest


def tao_neu_can(sid: str, ws: str, ly_do: str = '') -> str:
    """Take a restore point for `ws` unless this turn already has one.

    Returns a warning sentence when it could not, "" when all is well. Never raises: a failed
    restore point is only a warning and must not block what the model is doing.
    """
    if not sid or not ws:
        return ''
    with _LOCK:
        turn = _TURNS.get(sid, 0)
        slot = (sid, str(Path(ws).resolve()))
        if _TAKEN.get(slot) == turn:
            return ''
        _TAKEN[slot] = turn
    try:
        tao(sid, ws, ly_do=ly_do, luot=turn)
    except Exception as err:
        return (
            f'(Không tạo được mốc khôi phục trước thao tác này: {err}. '
            'Hoàn tác sẽ không có mốc của lượt này.)'
        )
    return ''


def _trim(points: List[dict], ws: str, index: Path) -> List[dict]:
    """Keep the newest GIU_MOC points of `ws` in the session, deleting the refs of the rest."""
    mine = [point for point in points if point.get('ws') == ws]
    surplus = mine[:-GIU_MOC] if len(mine) > GIU_MOC else []
    for point in surplus:
        try:
            _drop_ref(point['ref'], ws, index)
        except LoiMoc:
            pass
    return [point for point in points if point not in surplus]


def tao(sid: str, ws: str, ly_do: str = '', luot: int = 0) -> dict:
    """Snapshot `ws` as a restore point of session `sid`. Raises LoiMoc when that fails."""
    ws = str(Path(ws).resolve())
    with _LOCK:
        _ensure_store()
        if _store_mb() > KHO_TOI_DA_MB:
            _prune(keep=5)
            if _store_mb() > KHO_TOI_DA_MB:
                raise LoiMoc(f'kho mốc đã quá {KHO_TOI_DA_MB} MB')
        index = _index(ws)
        tree = _snapshot(ws, index)
        message = f'naota {sid} {ly_do}'[:200]
        commit = _git(['commit-tree', tree, '-m', message], ws, index).strip()
        point_id = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
        ref = f'refs/naota/{_workspace_key(ws)}/{point_id}'
        _git(['update-ref', ref, commit], ws, index)
        point = {
            'id': point_id,
            'ws': ws,
            'ref': ref,
            'commit': commit,
            'luc': time.time(),
            'luot': luot,
            'ly_do': str(ly_do or '')[:120],
        }
        ledger = _load_ledger()
        points = [*(ledger.get(sid) or []), point]
        ledger[sid] = _trim(points, ws, index)
        _save_ledger(ledger)
        return point


def _prune(keep: int = 5) -> None:
    """Cut every session down to its newest `keep` points per folder, then let git reclaim space."""
    ledger = _load_ledger()
    for sid, points in list(ledger.items()):
        by_folder: Dict[str, list] = {}
        for point in points:
            by_folder.setdefault(point.get('ws', ''), []).append(point)
        kept = []
        for ws, group in by_folder.items():
            for point in group[:-keep]:
                try:
                    _drop_ref(point['ref'], ws, _index(ws))
                except Exception:
                    pass
            kept += group[-keep:]
        ledger[sid] = sorted(kept, key=lambda point: point.get('luc', 0))
    _save_ledger(ledger)
    git = shutil.which('git')
    if not git:
        return
    subprocess.run(
        [git, '--git-dir', str(KHO), 'gc', '--prune=now', '-q'],
        capture_output=True,
        timeout=120,
        creationflags=winproc.no_window(),
    )


def danh_sach(sid: str) -> List[dict]:
    """The session's restore points, newest first."""
    return list(reversed(_load_ledger().get(str(sid)) or []))


def _find(sid: str, mid: str) -> dict:
    for point in _load_ledger().get(str(sid)) or []:
        if point.get('id') == mid:
            return point
    raise LoiMoc('không có mốc đó trong phiên này')


def _show(point: dict, rel: str) -> bytes:
    """The bytes of `rel` as stored in the restore point."""
    ws = point['ws']
    return _git(['show', f'{point["commit"]}:{rel}'], ws, _index(ws), bytes_out=True)


# ---------------------------------------------------------------- inspect and restore


def thay_doi(sid: str, mid: str) -> dict:
    """Files that differ between the restore point and now: [{"trang_thai": A|M|D, "file": ...}]."""
    point = _find(sid, mid)
    ws = point['ws']
    if not Path(ws).is_dir():
        raise LoiMoc('thư mục làm việc của mốc này không còn trên đĩa')
    with _LOCK:
        scratch = _index(ws, scratch=True)
        try:
            current = _snapshot(ws, scratch)
            listing = _git(
                ['diff-tree', '-r', '--no-renames', '--name-status', point['commit'], current],
                ws,
                scratch,
            )
        finally:
            try:
                scratch.unlink()
            except OSError:
                pass
    changes = []
    for line in listing.splitlines():
        if '\t' not in line:
            continue
        status, name = line.split('\t', 1)
        # Read from the point towards now: A = created after the point, D = deleted after it.
        changes.append({'trang_thai': status.strip()[:1], 'file': name})
    return {'moc': point, 'file': changes, 'tree_nay': current}


def diff_file(sid: str, mid: str, rel: str, tran: int = 60_000) -> str:
    """A unified diff of one file from the restore point to now, cut at `tran` characters."""
    point = _find(sid, mid)
    ws = point['ws']
    target = (Path(ws) / rel).resolve()
    if Path(ws).resolve() not in target.parents:
        raise LoiMoc('đường dẫn nằm ngoài thư mục làm việc')
    try:
        before = _show(point, rel).decode('utf-8', 'replace')
    except LoiMoc:
        before = ''
    try:
        after = target.read_text(encoding='utf-8', errors='replace') if target.is_file() else ''
    except OSError:
        after = ''
    lines = difflib.unified_diff(
        before.splitlines(True),
        after.splitlines(True),
        fromfile=f'mốc/{rel}',
        tofile=f'hiện tại/{rel}',
        n=3,
    )
    text = ''.join(lines)
    if len(text) <= tran:
        return text
    return text[:tran] + f'\n… [diff dài {len(text):,} ký tự, đã cắt]'


def _model_owns(sid: str, path: Path) -> bool:
    """Whether the model was the last to touch this file (so a safe Undo may put it back)."""
    with _LOCK:
        recorded = (_WRITTEN.get(sid) or {}).get(str(path.resolve()))
        last_active = _LAST_ACTIVE.get(sid, 0.0)
    if recorded is not None and path.is_file():
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() == recorded:
                return True
        except OSError:
            return False
    if not path.exists():
        return True
    try:
        # Not changed after the model was last active (2 seconds of slack for mtime resolution).
        return path.stat().st_mtime <= last_active + 2.0
    except OSError:
        return False


def _put_back(point: dict, change: dict, target: Path) -> None:
    if change['trang_thai'] == 'A':
        if target.is_file():
            target.unlink()
        return
    data = _show(point, change['file'])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def khoi_phuc(sid: str, mid: str, an_toan: bool = True, chi_file: str = '') -> dict:
    """Bring the working folder back to restore point `mid`.

    an_toan=True: only files the model touched go back; files the user edited by hand afterwards
    stay as they are. chi_file: restore exactly that one file (always done, since the user picked
    it on purpose). The current state is snapshotted first, so the Undo itself can be undone.
    """
    point = _find(sid, mid)
    ws = point['ws']
    changes = thay_doi(sid, mid)
    try:
        before_undo = tao(sid, ws, ly_do='trước khi hoàn tác')
    except LoiMoc:
        before_undo = None
    restored, kept = [], []
    root = Path(ws).resolve()
    for change in changes['file']:
        rel = change['file']
        if chi_file and rel != chi_file:
            continue
        target = (root / rel).resolve()
        if root not in target.parents:
            continue
        if an_toan and not chi_file and not _model_owns(sid, target):
            kept.append(rel)
            continue
        try:
            _put_back(point, change, target)
        except (LoiMoc, OSError) as err:
            kept.append(f'{rel} (lỗi: {err})')
            continue
        restored.append(rel)
    with _LOCK:
        written = _WRITTEN.get(sid) or {}
        for rel in restored:
            written.pop(str((root / rel).resolve()), None)
    return {
        'ok': True,
        'da_tra': restored,
        'giu_nguyen': kept,
        'moc_truoc_khi_hoan_tac': (before_undo or {}).get('id', ''),
    }


def don_phien(sid: str) -> None:
    """The session was deleted: drop all of its restore points."""
    with _LOCK:
        ledger = _load_ledger()
        for point in ledger.pop(str(sid), []) or []:
            ws = point.get('ws') or str(GOC)
            try:
                _drop_ref(point['ref'], ws, _index(ws))
            except Exception:
                pass
        _save_ledger(ledger)
        _WRITTEN.pop(sid, None)
        _LAST_ACTIVE.pop(sid, None)
        _TURNS.pop(sid, None)
