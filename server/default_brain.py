"""Which brain counts as the default one.

It used to be the folder `<BRAINS_DIR>/Brain Default`, hard-coded and so
impossible to delete: records saying "brain" (the dashboard's short name for the
default), chat turns whose brain folder had vanished, and the GitHub backup's
rule of always restoring the default brain all pointed there. The owner wanted
to delete it, but deleting the folder alone would not last: the next call made
it again and the backup brought it back. The default is therefore a CHOICE now.
The owner marks another brain as default in the brain picker, and the old one
becomes an ordinary brain that can be deleted.

The choice is kept in `.naota-default-brain.json` at the top of BRAINS_DIR, not
in settings.json, because:
- the GitHub backup syncs all of BRAINS_DIR (tombstones included), so every
  machine on the same repo agrees on the default. A per-machine setting would
  leave a machine still pointing at the old brain, which would keep restoring
  it and push it back to the others after deletion;
- the MCP hub, plugins and other processes that never import main can
  read the same file;
- the leading dot keeps it out of the brain list.

With no file, an unreadable file or an invalid name, the default stays
`Brain Default`, exactly as before this module. The chosen folder need not
exist: just as `Brain Default` used to be, it is recreated when missing
(main._default_brain_dir) rather than quietly falling back to the old folder
and resurrecting it.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

FALLBACK_FOLDER = 'Brain Default'
POINTER_FILE = '.naota-default-brain.json'

_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_MAX_NAME = 200

# `_default_brain_dir` runs on hot paths (each chat turn, each filter), so the
# pointer is parsed again only when its file changes. Maps the pointer path to
# ((mtime_ns, size), folder or None).
_memo_lock = threading.Lock()
_memo: dict = {}


def valid_folder(name) -> bool:
    """True for a name usable as the default brain: a single visible path
    segment with no surrounding spaces and no forbidden characters."""
    text = str(name or '')
    plain = bool(text) and not text.startswith('.') and text == text.strip()
    return plain and len(text) <= _MAX_NAME and _FORBIDDEN.search(text) is None


def pointer_path(brains_dir) -> Path:
    return Path(brains_dir).joinpath(POINTER_FILE)


def _parse_pointer(file: Path) -> Optional[str]:
    try:
        content = json.loads(file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if isinstance(content, dict) and valid_folder(content.get('folder')):
        return str(content['folder'])
    return None


def _read_pointer(file: Path) -> Optional[str]:
    try:
        info = file.stat()
    except OSError:
        return None
    slot = str(file)
    stamp = (info.st_mtime_ns, info.st_size)
    with _memo_lock:
        remembered = _memo.get(slot)
    if remembered and remembered[0] == stamp:
        return remembered[1]
    chosen = _parse_pointer(file)
    with _memo_lock:
        _memo[slot] = (stamp, chosen)
    return chosen


def folder(brains_dir) -> str:
    """Name of the default brain's folder inside `brains_dir`."""
    chosen = _read_pointer(pointer_path(brains_dir))
    return chosen if chosen else FALLBACK_FOLDER


def path(brains_dir) -> Path:
    """Folder of the default brain. Creates nothing (main._default_brain_dir does)."""
    return Path(brains_dir).joinpath(folder(brains_dir))


def brains_dir_from_env() -> Path:
    """BRAINS_DIR as main.py works it out, for modules that cannot import main."""
    repo_root = Path(__file__).resolve().parent.parent
    return Path(os.getenv('BRAINS_DIR', str(repo_root / 'brains')))


def set_folder(brains_dir, name: str) -> Tuple[bool, str]:
    """Make `<brains_dir>/<name>` the default brain.

    Returns (ok, reason), the reason being "invalid" or "missing" on failure.
    Picking `Brain Default` again still writes the file instead of deleting
    it: a new value reaches the other synced machines more clearly than a
    removal would.
    """
    chosen = str(name or '')
    if not valid_folder(chosen):
        return False, 'invalid'
    root = Path(brains_dir)
    if not root.joinpath(chosen).is_dir():
        return False, 'missing'
    target = pointer_path(root)
    record = {'folder': chosen, 'set_at': int(time.time()), 'v': 1}
    # The backup skips ".tmp" files, so a half-written pointer never syncs.
    staging = target.with_name(target.name + '.tmp')
    try:
        root.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        os.replace(str(staging), str(target))
    finally:
        try:
            staging.unlink()
        except OSError:
            pass
    with _memo_lock:
        _memo.pop(str(target), None)
    return True, ''
