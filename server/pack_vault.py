"""Agents, workflows and skills shipped inside a pack: written into the user's brain, reversibly.

Why these three need more care than connectors and plugins
----------------------------------------------------------
A pack's connectors and plugins live inside the pack folder, so removing the pack is one `rmtree`
and nobody loses anything. Agents, workflows and skills are copied into the user's BRAIN, and the
brain is where people edit things: they install a skill, tune it to their work, a new pack version
arrives, later they uninstall. Getting any of those steps wrong deletes the user's own work, the
worst thing an installer can do. So three rules hold here:

1. Installing never overwrites a file the pack did not put there itself.
2. Updating overwrites only a file still identical to what the pack wrote (hash comparison).
3. Uninstalling deletes only untouched files. An edited file is kept and reported, never removed.

Hashing reuses `system_sync` (`skill_hash` and `_norm_text`), which already solves "same content,
different line endings or trailing spaces" for the system skills. One hash function for one job;
two would drift apart.

The ledger is separate from system_sync's manifest because the lifecycles differ: system files
follow the app version, packs are installed and removed by the user. It lives at
`STATE_DIR/packs-state/<pack_id>.json`.

Which brain
-----------
Items land in the brain that is open when Install is pressed. Unlike connectors and plugins, an
agent or skill belongs to one brain, and people keep separate work and personal brains.

Since 16/11/2026 (a community report: installed in one brain, the second brain claimed "installed"
yet offered no way to install there) the ledger keeps one entry per brain the pack went into, each
with its own items and hashes. Installing from another brain adds an entry, an update refreshes
every brain still holding the pack, uninstall clears them all. Shape:
`{"brains": {root: {"items": {...}}}, "brain": first root, "items": first root's items}`. The two
flat keys copy the first brain so an older Naota, after a rollback, still reads that brain.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import NamedTuple

import localefmt
import system_sync
from config import STATE_DIR

HIEU_UNG_DIR = STATE_DIR / 'packs-state'

# Set by main to `_apply_auto_agent_model(path, keep=...)` so a pack's assistant gets a model this
# machine can run (main is never imported from here). It is called after the copy but BEFORE the
# hash is recorded: the ledger then still treats the file as the pack's own, so updates replace it
# and uninstall removes it. `keep` holds the model fields the file had before an update.
AGENT_MODEL_HOOK = None
_MODEL_FIELD_NAMES = ('model', 'model_provider', 'reasoning')


class _Kind(NamedTuple):
    folder: str  # relative to the brain root
    whole_folder: bool  # a skill is a folder (SKILL.md plus extras), the others one .md file
    suffix: str


_KINDS = {
    'agents': _Kind('agents', False, '.md'),
    'workflows': _Kind('workflows', False, '.md'),
    'skills': _Kind('skills', True, ''),
}

# Older brains keep agents and workflows under `Naota/`, and the app keeps reading there as long
# as the flat folder is missing (`main._brain_sub`). Creating `<brain>/agents` on such a brain would
# flip the app to the new, nearly empty folder and hide every existing agent from Partners.
_OLD_LOCATIONS = {'agents': 'Naota/agents', 'workflows': 'Naota/workflows'}

# How far to count (`-2`, `-3`, ...) looking for a free name before giving up.
_RENAME_ATTEMPTS = 50

# (Vietnamese, English) reasons shown when an item is left alone.
_WHY_EDITED = ('bạn đã sửa, giữ bản của bạn', 'you edited it, your version is kept')
_WHY_NAME_TAKEN = ('brain đã có mục cùng tên', 'the brain already has an item with that name')


# Small file helpers ----------------------------------------------------------------------------


def _read_text(path: Path, **options) -> str | None:
    """UTF-8 text of a file, or None when the OS refuses to read it."""
    try:
        return path.read_text(encoding='utf-8', **options)
    except OSError:
        return None


def _frontmatter_end(text: str) -> int:
    """Offset of the newline that closes a leading `---` block; -1 when the text has no block."""
    if text.startswith('---'):
        return text.find('\n---', 3)
    return -1


# Assistant model -------------------------------------------------------------------------------


def _frontmatter_model(agent_file: Path) -> dict:
    """The model, model_provider and reasoning set in an assistant file's frontmatter."""
    try:
        import fastyaml

        text = agent_file.read_text(encoding='utf-8')
        close = _frontmatter_end(text)
        front = fastyaml.safe_load(text[3:close]) if close > 0 else {}
    except Exception:  # noqa: BLE001 - nothing readable, nothing to carry over
        front = {}
    if not isinstance(front, dict):
        front = {}
    picked = {}
    for field in _MODEL_FIELD_NAMES:
        value = str(front.get(field) or '')
        if value.strip():
            picked[field] = value
    return picked


def _assign_agent_model(agent_file: Path, previous_fields: dict) -> None:
    if AGENT_MODEL_HOOK is not None:
        try:
            AGENT_MODEL_HOOK(agent_file, previous_fields)
        except Exception as exc:  # noqa: BLE001 - installed anyway, at worst on the default model
            name = type(exc).__name__
            print(f'[pack agent model] {agent_file.name}: {name}: {exc}', file=sys.stderr)


# Where items go --------------------------------------------------------------------------------


def _kind_folder(root: Path, kind: str) -> Path:
    flat = root / _KINDS[kind].folder
    legacy = _OLD_LOCATIONS.get(kind)
    if legacy and not flat.is_dir() and (root / legacy).is_dir():
        return root / legacy
    return flat


def _destination(root: Path, kind: str, slug: str) -> Path:
    return _kind_folder(root, kind) / (slug + _KINDS[kind].suffix)


def _parked(path: Path) -> Path:
    """Where the app moves a skill the user switched off: `skills/.disabled/<slug>`."""
    return path.parent / '.disabled' / path.name


def _spots(path: Path, kind) -> tuple:
    """Places an item can be found: its own path, plus the parked spot for a skill."""
    if kind == 'skills':
        return (path, _parked(path))
    return (path,)


def _current_location(entry: dict) -> Path | None:
    """Current location of an item the pack placed, or None once the user deleted it.

    A switched-off skill is parked in `skills/.disabled/` and still belongs to the pack. Overlooking
    that once made the Store call such a pack "not installed" and left the skill behind on uninstall.
    """
    recorded = Path(entry.get('duong') or '')
    # An empty path turns into '.', which always exists: treat it as "nothing recorded".
    places = () if str(recorded) == '.' else _spots(recorded, entry.get('loai'))
    return next((spot for spot in places if spot.exists()), None)


def _occupied(path: Path, kind: str) -> bool:
    return any(spot.exists() for spot in _spots(path, kind))


def _next_free_slug(root: Path, kind: str, slug: str) -> str:
    """First `<slug>-N` not used in this brain, or "" after too many tries."""
    candidates = (f'{slug}-{number}' for number in range(2, _RENAME_ATTEMPTS + 2))
    free = (name for name in candidates if not _occupied(_destination(root, kind, name), kind))
    return next(free, '')


def _rewrite_slug_line(md: Path, old: str, new: str) -> None:
    """After a rename, make the frontmatter `slug:` of a copied file match its new name.

    Only the frontmatter is touched, and only a line holding exactly the old value; the body is
    the author's text and stays as is.
    """
    text = _read_text(md)
    close = -1 if text is None else _frontmatter_end(text)
    header_lines = text[:close].split('\n') if close >= 0 else []
    old_forms = {f'slug: {old}', f"slug: '{old}'", f'slug: "{old}"'}
    hit = next((n for n, line in enumerate(header_lines) if line.strip() in old_forms), None)
    if hit is not None:
        header_lines[hit] = f'slug: {new}'
        md.write_text('\n'.join(header_lines) + text[close:], encoding='utf-8')


def _tree_digest(folder: Path) -> str:
    digest = hashlib.sha256()
    for member in (path for path in sorted(folder.rglob('*')) if path.is_file()):
        digest.update(str(member.relative_to(folder)).replace('\\', '/').encode('utf-8'))
        text = _read_text(member, errors='replace')
        if text is not None:
            digest.update(system_sync._norm_text(text).encode('utf-8'))
    return digest.hexdigest()


def _hash(item: Path) -> str:
    """Normalized hash of a file, or of every file under a folder ("" when neither exists).

    Normalizing via `system_sync._norm_text` stops a mere line-ending change (a Windows editor
    re-saving the file) from looking like a user edit.
    """
    if item.is_dir():
        return _tree_digest(item)
    text = _read_text(item, errors='replace') if item.is_file() else None
    return '' if text is None else system_sync.skill_hash(text)


# Ledger ----------------------------------------------------------------------------------------


def _so_path(pack_id: str) -> Path:
    return HIEU_UNG_DIR.joinpath(pack_id + '.json')


def doc_so(pack_id: str) -> dict:
    """The pack's ledger: everything it wrote outside its own folder."""
    try:
        ledger = json.loads(_so_path(pack_id).read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001 - missing or broken ledger reads as empty
        ledger = None
    return ledger if isinstance(ledger, dict) else {}


def _ghi_so(pack_id: str, d: dict) -> None:
    target = _so_path(pack_id)
    staging = target.with_suffix('.json.tmp')
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf-8')
        staging.replace(target)
    except OSError as exc:
        print(f'[pack_vault] ghi sổ {pack_id}: {exc}', file=sys.stderr)


def _delete_ledger(pack_id: str) -> None:
    ledger_file = _so_path(pack_id)
    with contextlib.suppress(OSError):
        ledger_file.unlink()


def _entry_items(entry) -> dict | None:
    """The `items` dict of one per-brain entry, or None when the entry is malformed."""
    if not isinstance(entry, dict):
        return None
    items = entry.get('items') or {}
    return dict(items) if isinstance(items, dict) else None


def brains_of_ledger(so: dict) -> dict:
    """{brain root: items} from a ledger in the old single-brain shape or the newer multi-brain one."""
    ledger = so if isinstance(so, dict) else {}
    per_brain = ledger.get('brains')
    if isinstance(per_brain, dict):
        mapping = {}
        for root, entry in per_brain.items():
            items = _entry_items(entry) if root else None
            if items is not None:
                mapping[str(root)] = items
        return mapping
    single = _entry_items(ledger) if ledger.get('brain') else None
    return {} if single is None else {str(ledger['brain']): single}


def _is_same_brain(first, second) -> bool:
    try:
        return Path(first).resolve() == Path(second).resolve()
    except OSError:
        return str(first) == str(second)


def _ledger_key(by_brain: dict, root) -> str:
    """The ledger key naming brain `root`, or "" if the pack recorded nothing there."""
    return next((key for key in by_brain if _is_same_brain(key, root)), '')


def _save_by_brain(pack_id: str, by_brain: dict) -> None:
    """Persist {root: items}. Brains left without items drop out; no brains at all deletes the file."""
    kept = {root: items for root, items in by_brain.items() if items}
    if kept:
        first_root = next(iter(kept))
        record = {'brains': {}, 'brain': first_root, 'items': kept[first_root]}
        for root, items in kept.items():
            record['brains'][root] = {'items': items}
        _ghi_so(pack_id, record)
    else:
        _delete_ledger(pack_id)


def _load_by_brain(pack_id: str) -> dict:
    return brains_of_ledger(doc_so(pack_id))


def brains(pack_id: str) -> list[str]:
    """Brain roots holding this pack's items, in the order they were installed."""
    return list(_load_by_brain(pack_id))


def doc_so_brain(pack_id: str, root: Path) -> dict:
    """The items this pack recorded for THIS brain only.

    Every brain has its own entry. A brain without one gets a fresh install: borrowing another
    brain's entries would compare against, and then write to, files in a brain not even open.
    """
    by_brain = _load_by_brain(pack_id)
    return by_brain.get(_ledger_key(by_brain, root), {})


# What a pack ships -----------------------------------------------------------------------------


def _shipped_items(pack_dir: Path, kind: str) -> list:
    """[(slug, source path)] of the items of one kind inside the pack folder."""
    spec = _KINDS[kind]
    source_dir = pack_dir / spec.folder
    entries = []
    if source_dir.is_dir():
        with contextlib.suppress(OSError):
            entries = sorted(source_dir.iterdir())
    if spec.whole_folder:
        return [(e.name, e) for e in entries if e.is_dir() and (e / 'SKILL.md').is_file()]
    return [(e.stem, e) for e in entries if e.is_file() and e.suffix.lower() == '.md']


def liet_ke(thu_muc_goi: Path) -> dict[str, list[str]]:
    """Slugs per kind that the pack carries, for the confirmation screen before install."""
    listing = {}
    for kind in _KINDS:
        listing[kind] = [slug for slug, _source in _shipped_items(thu_muc_goi, kind)]
    return listing


def _plan_bucket(previous, current, where: Path, kind: str) -> str:
    if previous:
        if current is None:
            return 'them'
        return 'cap_nhat' if _hash(current) == previous.get('hash') else 'giu_nguyen'
    return 'xung_dot' if _occupied(where, kind) else 'them'


def ke_hoach_cai(thu_muc_goi: Path, brain_root: str) -> dict:
    """Dry run: what installing into this brain would touch. Writes nothing.

    `xung_dot` lists items the brain already has that this pack did not place. Those are never
    overwritten; `cai` installs the pack's copy under a new name (`<slug>-2`) instead.
    """
    brain = Path(brain_root)
    recorded = doc_so_brain(thu_muc_goi.name, brain)
    plan = {'them': [], 'cap_nhat': [], 'xung_dot': [], 'giu_nguyen': []}
    for kind in _KINDS:
        for slug, _src in _shipped_items(thu_muc_goi, kind):
            previous = recorded.get(f'{kind}/{slug}')
            current = _current_location(previous) if previous else None
            where = current or _destination(brain, kind, slug)
            bucket = _plan_bucket(previous, current, where, kind)
            plan[bucket].append({'loai': kind, 'slug': slug, 'duong': str(where)})
    return plan


# Installing ------------------------------------------------------------------------------------


def _copy_item(source: Path, target: Path, kind: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if _KINDS[kind].whole_folder:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(source, target)
    else:
        shutil.copy2(source, target)


def _ledger_row(target: Path, digest: str, kind: str, slug: str) -> dict:
    return {'duong': str(target), 'hash': digest, 'loai': kind, 'slug': slug}


def _skip_row(key: str, reason: tuple) -> dict:
    return {'khoa': key, 'vi_sao': localefmt.chu(*reason)}


def _known_item_target(root: Path, kind: str, slug: str, previous: dict, current) -> tuple:
    """(bucket, name, target) for an untouched or deleted item already on the ledger.

    An empty name means the old name is taken now and a fresh one must be found.
    """
    name = previous.get('slug') or slug
    if current is not None:
        # Untouched: refresh it in place (a switched-off skill stays switched off).
        return 'cap_nhat', name, current
    # The user deleted it: restore under its last name, unless that name is now taken.
    target = _destination(root, kind, name)
    return 'them', '' if _occupied(target, kind) else name, target


def _reclaim_identical(target, source, kind, slug, key, placed, report) -> bool:
    """Adopt a same-named item whose content matches what the pack ships. True when adopted."""
    existing = target if target.exists() else _parked(target)
    same_hash = _hash(existing)
    if same_hash != _hash(source):
        return False
    placed[key] = _ledger_row(target, same_hash, kind, slug)
    report['cap_nhat'].append({'khoa': key, 'duong': str(existing)})
    return True


def _install_item(root, kind, slug, source, previous, placed, report):
    """Install one shipped item, recording it in `placed` and `report`. May raise OSError."""
    key = f'{kind}/{slug}'
    current = _current_location(previous) if previous else None
    if current is not None and _hash(current) != previous.get('hash'):
        # The user changed it: keep theirs, but it stays the pack's on record for uninstall.
        report['bo_qua'].append(_skip_row(key, _WHY_EDITED))
        placed[key] = previous
        return
    if previous:
        bucket, name, target = _known_item_target(root, kind, slug, previous, current)
    else:
        bucket, name, target = 'them', slug, _destination(root, kind, slug)
        if _occupied(target, kind):
            if _reclaim_identical(target, source, kind, slug, key, placed, report):
                return
            name = ''

    if not name:
        name = _next_free_slug(root, kind, slug)
        if not name:
            report['bo_qua'].append(_skip_row(key, _WHY_NAME_TAKEN))
            return
        bucket, target = 'doi_ten', _destination(root, kind, name)

    agent = kind == 'agents'
    refreshing_agent_file = agent and bucket == 'cap_nhat' and target.is_file()
    keep = _frontmatter_model(target) if refreshing_agent_file else {}
    _copy_item(source, target, kind)
    if name != slug and not _KINDS[kind].whole_folder:
        _rewrite_slug_line(target, slug, name)
    if agent:
        _assign_agent_model(target, keep)
    placed[key] = _ledger_row(target, _hash(target), kind, name)
    entry = {'khoa': key, 'duong': str(target)}
    if bucket == 'doi_ten':
        entry.update(slug=name, goc=slug, loai=kind)
    report[bucket].append(entry)


def cai(pack_id: str, thu_muc_goi: Path, brain_root: str) -> dict:
    """Copy the pack's items into the brain and report on each one.

    Nothing the pack did not place is ever overwritten. For the pack's own earlier copies, an
    update overwrites only untouched files; edited ones keep the user's version, the same policy
    `system_sync` uses for system skills.

    Name clash with an item the pack does not own on record: typically the user edited the pack's
    agent, uninstalled (the edited copy stays, by design) and installed again. That used to be
    skipped silently, so the agent never returned while the Store said "installed". Now an
    identical copy is adopted back, and a different one stays the user's while the pack's copy goes
    in under a free name (`naota-vu-2`), listed in `doi_ten`.
    """
    brain = Path(brain_root)
    recorded = doc_so_brain(pack_id, brain)
    placed = {}
    report = {'them': [], 'cap_nhat': [], 'bo_qua': [], 'doi_ten': [], 'loi': []}
    for kind in _KINDS:
        for slug, source in _shipped_items(thu_muc_goi, kind):
            try:
                _install_item(
                    brain, kind, slug, source, recorded.get(f'{kind}/{slug}'), placed, report
                )
            except OSError as exc:
                report['loi'].append(f'{kind}/{slug}: {exc}')

    # Only this brain's entry is replaced; the pack may live in other brains too.
    by_brain = _load_by_brain(pack_id)
    by_brain[_ledger_key(by_brain, brain) or str(brain)] = placed
    _save_by_brain(pack_id, by_brain)
    return report


def _count_present(items: dict) -> int:
    return sum(_current_location(m) is not None for m in items.values())


def cai_moi_brain(pack_id: str, thu_muc_goi: Path, brain_root: str) -> dict:
    """Install into the open brain, then bring every other brain holding this pack up to date.

    The report is the open brain's (what the install screen shows) plus `brains_khac`, the names
    of other brains that were refreshed: an update clicked in one brain must not strand the others
    on the old version. A brain whose folder vanished, or whose copies were all deleted by the
    user, is dropped from the ledger rather than written to again.
    """
    report = cai(pack_id, thu_muc_goi, brain_root)
    report['brains_khac'] = []
    by_brain = _load_by_brain(pack_id)
    others = [root for root in by_brain if not _is_same_brain(root, brain_root)]
    for other in others:
        alive = Path(other).is_dir() and _count_present(by_brain.get(other) or {}) > 0
        if alive:
            refreshed = cai(pack_id, thu_muc_goi, other)
            report['loi'].extend(refreshed.get('loi') or [])
            report['brains_khac'].append(Path(other).name)
        else:
            by_brain.pop(other, None)
            _save_by_brain(pack_id, by_brain)
        by_brain = _load_by_brain(pack_id)
    return report


# Status ----------------------------------------------------------------------------------------


def con_lai(pack_id: str, brain_root: str = '') -> dict[str, int]:
    """Items placed versus items still present, across all brains or just `brain_root`.

    The Store relies on it: a pack made only of agents/workflows/skills whose items were all
    deleted in the app is no longer "installed" and should offer Install, not Uninstall.
    """
    by_brain = _load_by_brain(pack_id)
    groups = list(by_brain.values())
    if brain_root:
        wanted = _ledger_key(by_brain, brain_root)
        groups = [by_brain[wanted]] if wanted else []
    tally = {'placed': 0, 'present': 0}
    for items in groups:
        tally['placed'] += len(items)
        tally['present'] += _count_present(items)
    return tally


def brain_of(pack_id: str, open_root: str = '') -> dict:
    """Which brains hold this pack's items.

    The pack as a whole (connectors, plugins, the Installed badge) is machine-wide while its
    assistants and skills are per brain. Keys: `brain`/`name` the first brain still holding items,
    `present` the count across brains, `here` the count in `open_root`, `other` True when the items
    are only in OTHER brains (the Store then offers "Install in this brain"), `names` all holders.
    """
    by_brain = _load_by_brain(pack_id)
    counts = {root: _count_present(items) for root, items in by_brain.items()}
    holders = [root for root, count in counts.items() if count]
    total = sum(counts.values())
    in_open = counts.get(_ledger_key(by_brain, open_root), 0) if open_root else 0
    chosen = holders[0] if holders else ''
    if open_root and not in_open:
        chosen = next((r for r in holders if not _is_same_brain(r, open_root)), chosen)
    return {
        'brain': chosen,
        'name': Path(chosen).name if chosen else '',
        'present': total,
        'here': in_open,
        'other': bool(open_root and total and not in_open),
        'names': [Path(root).name for root in holders],
    }


def _ledger_items_for(ledger_file: Path, brain: Path) -> dict | None:
    by_brain = brains_of_ledger(json.loads(ledger_file.read_text(encoding='utf-8')))
    return next((items for root, items in by_brain.items() if Path(root).resolve() == brain), None)


def _untouched_agent_slugs(items: dict):
    """Slugs of agent files in `items` whose content still matches the recorded hash."""
    for record in items.values():
        is_agent = isinstance(record, dict) and record.get('loai') == 'agents'
        path = _current_location(record) if is_agent else None
        expected = record.get('hash') if path is not None else None
        if expected and path.is_file() and _hash(path) == expected:
            yield path.stem


def agent_packs(brain_root: str) -> dict[str, str]:
    """{agent slug: pack id} for agent files a pack placed in this brain that nobody changed since.

    The Auto registry uses it to tell "the pack restored its own agent" apart from "a file turned
    up under an old name" (owner report 2026-11-11). Only an untouched file counts: one the user
    edited or wrote over the pack's is theirs and says nothing about origin. Never raises.
    """
    found = {}
    try:
        brain = Path(brain_root).resolve()
        ledger_files = sorted(HIEU_UNG_DIR.glob('*.json')) if HIEU_UNG_DIR.is_dir() else []
    except OSError:
        return found
    for ledger_file in ledger_files:
        try:
            items = _ledger_items_for(ledger_file, brain) or {}
            for agent_slug in _untouched_agent_slugs(items):
                found.setdefault(agent_slug, ledger_file.stem)
        except (OSError, ValueError):
            pass
    return found


# Uninstalling ----------------------------------------------------------------------------------


def ke_hoach_go(pack_id: str) -> dict:
    """Uninstall preview: which items would be removed and which kept because the user edited them.

    Covers every brain the pack went into; each row names its `brain`, and `brains` lists roots
    that still hold something so the confirmation can name them.
    """
    by_brain = _load_by_brain(pack_id)
    sides = {'xoa': [], 'giu': []}
    holders = []
    for holder, entries in by_brain.items():
        located = [(key, m, _current_location(m)) for key, m in entries.items()]
        located = [triple for triple in located if triple[2] is not None]
        if located:
            holders.append(holder)
        for key, m, path in located:
            untouched = _hash(path) == m.get('hash')
            sides['xoa' if untouched else 'giu'].append(
                {
                    'khoa': key,
                    'slug': m.get('slug'),
                    'loai': m.get('loai'),
                    'duong': str(path),
                    'brain': holder,
                }
            )
    lead = holders[0] if holders else next(iter(by_brain), '')
    return {'brain': lead, 'brains': holders, 'xoa': sides['xoa'], 'giu': sides['giu']}


def _is_skill_slug(slug: str) -> bool:
    try:
        import skill_router

        return bool(skill_router.valid_slug(slug))
    except Exception:  # noqa: BLE001 - no router, no deletion
        return False


def _remove_skill_mirror(brain_root: str, slug: str) -> None:
    """Delete the `.claude/skills/<slug>` copy that Claude Code loads by itself.

    `system_sync.mirror_skills` only adds; whoever removes a skill also removes its mirror (the
    /skills/delete route does). Otherwise an uninstalled pack skill kept loading in every Claude
    Code turn inside that brain.
    """
    if brain_root and _is_skill_slug(slug):
        mirror_root = Path(brain_root) / '.claude' / 'skills'
        for folder in (mirror_root / slug, mirror_root / '.disabled' / slug):
            with contextlib.suppress(OSError):
                if folder.is_dir() and mirror_root.resolve() in folder.resolve().parents:
                    shutil.rmtree(folder, ignore_errors=True)


def _remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    elif path.is_file():
        path.unlink()


def go(pack_id: str) -> dict:
    """Remove what the pack placed in brains, but ONLY untouched items.

    Edited items stay and come back in `giu_lai` so the UI can say so. Wiping someone's edits
    because they removed a pack is a terrible trade: the pack reinstalls in seconds, while what
    they wrote is gone for good.
    """
    plan = ke_hoach_go(pack_id)
    report = {'da_xoa': [], 'giu_lai': [row['khoa'] for row in plan['giu']], 'loi': []}
    fallback_brain = plan.get('brain', '')
    for row in plan['xoa']:
        path = Path(row['duong'])
        try:
            _remove_path(path)
            if row.get('loai') == 'skills':
                _remove_skill_mirror(row.get('brain') or fallback_brain, path.name)
        except OSError as exc:
            report['loi'].append(f'{row["khoa"]}: {exc}')
        else:
            report['da_xoa'].append(row['khoa'])
    _delete_ledger(pack_id)
    return report
