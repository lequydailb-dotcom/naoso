"""Vault tree preferences: folders pinned to the top and folders unfolded on load (asked 2026-11-11).

A user moving from a local Naota to a VPS wanted both in the Vault panel ("I pin the wiki folder and
keep it open"). Locally they had hacked the dashboard; a VPS gives no such option, hence a setting.

settings.json keeps one entry per brain under "vault_tree", for example
`{"vault_tree": {"<brain root>": {"pinned": ["03 - Wiki"], "open": ["03 - Wiki", "projects/shop"]}}}`.

- It lives on the server, as the brain order does (brain_order.py), so phone and laptop agree.
- Paths are POSIX and relative to the BRAIN ROOT, not to the browse ceiling: the ceiling moves with
  how the server is reached (a whole drive on localhost, just the brain on a public bind), the
  brain root never does.
- Reading skips folders that do not exist, but they stay stored until the next save, so a folder
  briefly missing (say during a git sync) reappears by itself.
- Renaming or deleting a folder through Naota (/files/rename, /files/delete) carries its entries
  along via `moved`: pinned "Wiki" renamed to "03 - Wiki" stays pinned, nested entries included."""

from itertools import islice
from pathlib import Path

SETTINGS_KEY = 'vault_tree'
FIELDS = ('pinned', 'open')
MAX_ITEMS: int = 50
MAX_PATH: int = 1024

_BAD_SEGMENTS = frozenset(('', '.', '..'))


def _normalized(candidate: object) -> str | None:
    """One folder path in canonical form, or None when it is unusable."""
    text = candidate if isinstance(candidate, str) else ''
    posix = text.strip().replace('\\', '/').strip('/')
    usable = (
        bool(posix)
        and len(posix) <= MAX_PATH
        and '\0' not in posix
        and not any(part.strip() in _BAD_SEGMENTS for part in posix.split('/'))
    )
    return posix if usable else None


def clean_paths(raw: object) -> list[str]:
    """Distinct folder paths relative to the brain: POSIX slashes, no empty, "." or ".." part.

    At most MAX_ITEMS survive, in first-seen order."""
    items = raw if isinstance(raw, (list, tuple)) else ()
    distinct = dict.fromkeys(filter(None, map(_normalized, items)))
    return list(islice(distinct, MAX_ITEMS))


def clean(raw: object) -> dict[str, list[str]]:
    """Sanitized {"pinned": [...], "open": [...]} from whatever a client or a hand edit supplied."""
    source = raw if isinstance(raw, dict) else {}
    return {field: clean_paths(source.get(field)) for field in FIELDS}


def brain_key(brain_root: str | Path) -> str:
    """Store key of a brain: its resolved root, so "brain" and the default brain's full path match."""
    try:
        resolved = Path(brain_root).resolve()
    except OSError:
        return str(brain_root)
    return str(resolved)


def _saved(settings: dict | None, key: str) -> dict[str, list[str]]:
    """Sanitized stored preferences of the brain stored under `key`."""
    per_brain = (settings or {}).get(SETTINGS_KEY)
    if not isinstance(per_brain, dict):
        per_brain = {}
    return clean(per_brain.get(key))


def read(settings: dict | None, brain_root: str | Path) -> dict[str, list[str]]:
    """Stored preferences of one brain, minus folders that are not on disk right now."""
    key = brain_key(brain_root)
    root = Path(key)
    prefs = _saved(settings, key)
    return {
        field: [folder for folder in prefs[field] if _folder_exists_within(root, folder)]
        for field in FIELDS
    }


def patch(brain_root: str | Path, raw: object) -> dict:
    """Patch for config.update_settings that stores `raw` as this brain's preferences."""
    key = brain_key(brain_root)
    return {SETTINGS_KEY: {key: clean(raw)}}


def _follow(folders: list[str], source: str, dest: str | None) -> tuple[list[str], bool]:
    """Apply a move of `source` to `dest` (None or "" = deleted) on one list of folders."""
    nested = source + '/'
    result: list[str] = []
    hit = False
    for folder in folders:
        if folder == source or folder.startswith(nested):
            hit = True
            if dest:
                result.append(dest + folder[len(source) :])
        else:
            result.append(folder)
    return result, hit


def moved(settings: dict | None, brain_root: str | Path, old, new=None) -> dict | None:
    """Settings patch after folder `old` was renamed to `new` or removed (`new` None).

    Both arguments are absolute paths and entries under `old` move with it. Returns None when no
    stored entry is affected."""
    key = brain_key(brain_root)
    root = Path(key)
    source_rel = _relative_posix(root, old)
    if not source_rel:
        return None
    dest_rel = None if new is None else _relative_posix(root, new)
    prefs = _saved(settings, key)
    results = {field: _follow(prefs[field], source_rel, dest_rel) for field in FIELDS}
    if not any(hit for _, hit in results.values()):
        return None
    return patch(brain_root, {field: folders for field, (folders, _) in results.items()})


def _relative_posix(root: Path, target: str | Path | None) -> str:
    """POSIX form of `target` relative to `root`; "" for the root itself or anything outside it."""
    try:
        relative = str(Path(target).relative_to(root))
    except (ValueError, TypeError):
        return ''
    return relative.replace('\\', '/') if relative != '.' else ''


def _folder_exists_within(root: Path, rel: str) -> bool:
    """Is `root/rel` an existing directory strictly below `root` once links are resolved?"""
    try:
        resolved = (root / rel).resolve()
    except OSError:
        return False
    return root in resolved.parents and resolved.is_dir()
