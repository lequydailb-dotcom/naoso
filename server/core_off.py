"""Built-in Naota capabilities can be removed; what was removed is recorded under STATE_DIR.

Why a whole module for one JSON file
------------------------------------
The plan: once the store exists, Naota ships only its default core and the owner adds plugins, skills and
connectors by choice. Nothing is removed yet, but the mechanism has to be in place first, or the day of removal
turns into a rushed patch.

The mechanism rests on one rule: **"removed" is owner data, not a property of the source tree.** The code is
read-only inside Docker (``Dockerfile:81,112``) and overwritten by ``git pull`` on native installs (``update.sh``),
so STATE_DIR is the only place a choice survives an update. ``plugins_host`` already works this way for bundled
plugins: their on/off state lives in ``STATE_DIR/plugins.json``, never in the app's ``plugin.yaml``.

Removing is not deleting, on purpose
------------------------------------
For something that ships with the app, removing means it leaves the main list, every engine and every prompt,
while the file stays in the image. Deleting the real file fails with ``EACCES`` on Docker, and on a native install
the next ``git pull`` brings it back; a deleted thing that returns by itself is worse than one that is switched
off. In exchange, a removed capability comes back with a single click, which is what makes removing it safe.

Removing a core connector does NOT delete the connections built on it: a connection is the owner's data and the
connector is only its template. A connection whose template is gone becomes an orphan, and ``mcp_store`` must
refuse to build a dial spec for it rather than quietly run it with default permissions.
"""

from __future__ import annotations

import contextlib
import json
import sys
import threading

from config import STATE_DIR

STORE = STATE_DIR / 'core-off.json'

# The kinds of default capability that can be removed; each is also its key in the JSON file.
LOAI = ('connectors',)

_guard = threading.RLock()
# Keyed on (mtime_ns, size), not mtime alone: some file systems keep whole seconds only, and removing then
# reinstalling within one second is exactly what owners do most. plugins_host.invalidate has the same reasoning.
_cache: dict = {'sig': None, 'data': {}}


def _file_signature():
    try:
        info = STORE.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def _remember(sig, data: dict) -> dict:
    _cache.update(sig=sig, data=data)
    return _cache['data']


def _parse_store() -> dict:
    """Removed ids per kind from the file, sorted and de-duplicated. Raises when the file is not a JSON object."""
    loaded = json.loads(STORE.read_text(encoding='utf-8'))
    if not isinstance(loaded, dict):
        raise ValueError('gốc phải là object')
    tidy = {}
    for kind in LOAI:
        ids = {str(item) for item in (loaded.get(kind) or []) if str(item).strip()}
        tidy[kind] = sorted(ids)
    return tidy


def _doc() -> dict:
    with _guard:
        sig = _file_signature()
        if sig is None:
            return _remember(None, {})
        if _cache['sig'] == sig:
            return _cache['data']
        try:
            parsed = _parse_store()
        except Exception as exc:
            # A damaged file counts as NOTHING removed, never as everything removed: when in doubt the owner should
            # see every capability rather than an empty Naota.
            print(f'[core_off] lỗi đọc {STORE.name}: {exc}', file=sys.stderr)
            return _remember(sig, {})
        return _remember(sig, parsed)


def signature():
    """A value other caches fold into their own key.

    ``mcp_catalog.load()`` caches on the catalog file's mtime; without this value folded in, removing a connector
    would only take effect after someone edited the catalog file, which never happens.
    """
    with _guard:
        return _file_signature()


def da_go(loai: str) -> set:
    """The set of removed ids for one kind of capability."""
    return set(_doc().get(loai) or ())


def la_da_go(loai: str, cid: str) -> bool:
    return str(cid) in da_go(loai)


def _write_store(contents: dict) -> None:
    """Write through a temp file and a replace, like plugins_host._write_state: this file decides what the owner
    sees, so an interrupted write must never leave broken JSON behind."""
    try:
        STORE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STORE.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(contents, ensure_ascii=False, indent=1), encoding='utf-8')
        tmp.replace(STORE)
    except OSError as exc:
        print(f'[core_off] ghi {STORE.name}: {exc}', file=sys.stderr)
        raise


def dat(loai: str, cid: str, off: bool) -> bool:
    """Remove (off=True) or reinstall (off=False) one default capability and return the new state."""
    if loai not in LOAI:
        raise ValueError(f'loại không hợp lệ: {loai}')
    target = str(cid or '').strip()
    if not target:
        raise ValueError('thiếu id')
    with _guard:
        contents = {kind: list(ids) for kind, ids in _doc().items()}
        for kind in LOAI:
            contents.setdefault(kind, [])
        removed = set(contents[loai])
        if off:
            removed.add(target)
        else:
            removed.discard(target)
        contents[loai] = sorted(removed)
        _write_store(contents)
        # drop the cache so the next read goes back to the file
        _remember(None, {})
        with contextlib.suppress(Exception):
            import mcp_catalog

            # the catalog trusts its last check for a short while (mcp_catalog.CHECK_S)
            mcp_catalog.invalidate()
        return off
