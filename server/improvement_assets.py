"""Read-only snapshots of a canonical skill or agent file.

Who may edit a source is decided from the brain on disk and the pack install ledger, never from
anything a model wrote."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

import system_sync
from fastyaml import safe_load, split_frontmatter
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable, check_ancestry
from improvement_store import SourceSnapshot

_SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{0,127}')
# Windows device names: a file called like this cannot be opened as a normal path.
_DEVICES = {
    'con',
    'prn',
    'aux',
    'nul',
    *(f'{port}{n}' for port in ('com', 'lpt') for n in range(1, 10)),
}
_FRONTMATTER_LIMIT = 16384
_UNLOCKED = (False, None, '', 0, 'false', 'off', 'no')
_STAMP_FIELDS = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns')
_LEDGER_FAILURES = (OSError, ValueError, TypeError)
_CAPTURE_FAILURES = (AssetUnavailable, OSError, UnicodeError, RuntimeError)
_OPEN_FLAGS = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)


class SourceError(ValueError):
    """The source cannot be captured without breaking the canonical ownership rules."""


def _fingerprint(info) -> tuple:
    return tuple(getattr(info, field) for field in _STAMP_FIELDS)


def _brain_entry(ledger: dict, root: Path):
    """The ledger entry of `root`, or None when the pack is not installed in this brain."""
    # A pack can be installed in several brains (since 16/11/2026): `brains` maps each brain root
    # to its items. The older single-brain shape (`brain` + `items`) is still understood.
    by_brain = ledger.get('brains')
    if by_brain is None:
        by_brain = {str(ledger.get('brain') or ''): {'items': ledger.get('items', {})}}
    if not isinstance(by_brain, dict):
        raise SourceError('ownership_unavailable')
    for brain, value in by_brain.items():
        well_formed = isinstance(value, dict) and isinstance(value.get('items', {}), dict)
        if brain and not well_formed:
            raise SourceError('ownership_unavailable')
        if brain and Path(str(brain)).resolve() == root:
            return value
    return None


def _ledger_claims(registry: Path, root: Path, kind: str, slug: str, path: Path) -> bool:
    """Whether this one ledger file installed `path`; any doubt is ownership_unavailable."""
    try:
        ledger = json.loads(registry.read_text(encoding='utf-8'))
        if not (isinstance(ledger, dict) and isinstance(ledger.get('items', {}), dict)):
            raise SourceError('ownership_unavailable')
        entry = _brain_entry(ledger, root)
        item = None if entry is None else entry.get('items', {}).get(f'{kind}s/{slug}')
        claimed = item is not None
        expected = path.parent if kind == 'skill' else path
        if claimed and (
            not isinstance(item, dict) or Path(str(item.get('duong') or '')).resolve() != expected
        ):
            raise SourceError('ownership_unavailable')
    except _LEDGER_FAILURES as error:
        raise SourceError('ownership_unavailable') from error
    return claimed


def _registry_claims(registry: Path, root: Path, kind: str, slug: str, path: Path) -> bool:
    check_ancestry(registry)
    size = registry.stat().st_size
    if size > 2 * MAX_ASSET_BYTES:
        raise SourceError('ownership_unavailable')
    return _ledger_claims(registry, root, kind, slug, path)


def _owned_by_pack(root: Path, kind: str, slug: str, path: Path, state: Path) -> bool:
    """True when an installed pack ships this source (it then belongs to the pack, not the user)."""
    if state.exists():
        check_ancestry(state)
        ledgers = state.glob('*.json')
        return any(_registry_claims(entry, root, kind, slug, path) for entry in ledgers)
    return False


def _valid_target(kind, slug) -> bool:
    if kind not in ('skill', 'agent') or not isinstance(slug, str):
        return False
    return bool(_SLUG.fullmatch(slug)) and slug not in _DEVICES


def _brain_root(root) -> Path:
    absolute = Path(root).absolute()
    check_ancestry(absolute)
    resolved = absolute.resolve(strict=True)
    if not resolved.is_dir():
        raise SourceError('brain_unavailable')
    return resolved


def _relative_path(brain: Path, kind: str, slug: str) -> str:
    """Where the canonical file of this target lives inside the brain."""
    if kind != 'skill':
        return f'agents/{slug}.md'
    if (brain / 'skills' / '.disabled' / slug).exists():
        raise SourceError('source_disabled')
    if system_sync.is_system_skill(slug):
        raise SourceError('system_source_protected')
    return f'skills/{slug}/SKILL.md'


def _read_unchanged(source: Path):
    """(bytes, stat before reading) of `path`, refusing a file that moved or changed meanwhile."""
    first = source.stat()
    if first.st_size > MAX_ASSET_BYTES:
        raise SourceError('source_too_large')
    with os.fdopen(os.open(source, _OPEN_FLAGS), 'rb') as handle:
        at_open = os.fstat(handle.fileno())
        data = handle.read(MAX_ASSET_BYTES + 1)
        at_close = os.fstat(handle.fileno())
    check_ancestry(source)
    last = source.stat()
    # On Windows a path stat reports creation time as ctime while fstat may report the metadata
    # change time, so ctime is only compared within the same API.
    same_file = (
        _fingerprint(first) == _fingerprint(at_open) == _fingerprint(at_close) == _fingerprint(last)
    )
    steady_ctime = (
        first.st_ctime_ns == last.st_ctime_ns and at_open.st_ctime_ns == at_close.st_ctime_ns
    )
    if len(data) > MAX_ASSET_BYTES or not (same_file and steady_ctime):
        raise SourceError('source_changed_during_capture')
    return data, first


def _refuse_locked(text: str) -> None:
    """Reject oversized or malformed frontmatter, and a source whose owner set `learn_lock`."""
    parts = split_frontmatter(text)
    if parts is None:
        return
    header = parts[0]
    if len(header.encode('utf-8')) > _FRONTMATTER_LIMIT:
        raise SourceError('source_frontmatter_too_large')
    try:
        metadata = safe_load(header)
    except Exception as bad_yaml:
        raise SourceError('invalid_source_frontmatter') from bad_yaml
    if not isinstance(metadata, (dict, type(None))):
        raise SourceError('invalid_source_frontmatter')
    if (metadata or {}).get('learn_lock', False) not in _UNLOCKED:
        raise SourceError('source_learning_locked')


def _default_ledgers() -> Path:
    import config  # read late, so a state folder set after import is honoured

    return config.STATE_DIR / 'packs-state'


def _capture(root, kind, slug, pack_state_dir, agent_identity):
    brain = _brain_root(root)
    relative = _relative_path(brain, kind, slug)
    canonical = brain / relative
    check_ancestry(canonical)
    if not (canonical.is_file() and canonical.resolve(strict=True).is_relative_to(brain)):
        raise SourceError('canonical_source_unavailable')
    ledgers = _default_ledgers() if pack_state_dir is None else pack_state_dir
    if _owned_by_pack(brain, kind, slug, canonical, Path(ledgers)):
        raise SourceError('pack_source_protected')
    content, info = _read_unchanged(canonical)
    _refuse_locked(content.decode('utf-8', errors='strict'))
    digest = sha256(content).hexdigest()
    is_agent = kind == 'agent'
    agent_key = str(agent_identity() or '') if is_agent and agent_identity else ''
    if is_agent and not agent_key:
        raise SourceError('host_agent_identity_required')
    # A recreated file (new inode) is a new target, so the identity pins device and inode.
    pin = f'{agent_key}:{info.st_dev}:{info.st_ino}'.encode('utf-8')
    identity = sha256(pin).hexdigest()
    snapshot = SourceSnapshot(
        kind, relative, digest, digest, True, 'user_protected', identity, agent_key
    )
    return snapshot, content


def capture_source(
    root: Path,
    kind: str,
    slug: str,
    *,
    pack_state_dir: Path | None = None,
    agent_identity: Callable[[], str] | None = None,
) -> tuple[SourceSnapshot, bytes]:
    """A snapshot plus the exact bytes of one user-owned skill or agent; SourceError otherwise."""
    if not _valid_target(kind, slug):
        raise SourceError('invalid_target')
    # SourceError is a ValueError but none of these, so the precise reasons pass through untouched.
    try:
        return _capture(root, kind, slug, pack_state_dir, agent_identity)
    except _CAPTURE_FAILURES as error:
        raise SourceError('canonical_source_unavailable') from error
