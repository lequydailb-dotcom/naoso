"""Read-only agentic catalog inputs for a brain root owned by the host, read strictly.

This gathers one dependency of the ordinary main context; it is not a whole prompt. Plugin
visibility, SQL, protected memory/profile/kernel, channel and settings are handled elsewhere.
The raw bodies of agents, skills and workflows never enter this metadata projection, yet each
selected file keeps the hash of its full source, so editing a body nobody sees still breaks a pin.
Nothing here syncs, migrates, creates directories, calls plugins or runs the live prompt builder.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import pathlib
import re
import stat

import agent_tags
import evidence_store
import fastyaml
import improvement_cases
import improvement_store
import skill_router
import workflow_graph
import yaml
from improvement_trial_context import ContextSource, _check_path, _read, _root

MAX_CATALOG_FILES = 512
MAX_CATALOG_BYTES = 8 * 1024 * 1024
MAX_DIRECTORY_ENTRIES = 2048
_LOOP_FM = re.compile(r'^---\s*\n(.*?)\n---\s*\n?(.*)$', re.DOTALL)

_DEFAULT_GROUP = 'Chung'
_LOOP_MODES = ('suggest', 'auto', 'full')
_LOOP_GOALS = ('business', 'brain', 'product', 'custom')
# (base folder, whether it has a `.disabled` sibling of switched-off skills), in lookup order.
_SKILL_BASES = (('skills', True), ('.claude/skills', True), ('.agents', False))


def _insufficient(reason: str) -> ValueError:
    return ValueError('insufficient_source: ' + reason)


def _identity(stat_result):
    return improvement_store._hash(
        {
            'dev': stat_result.st_dev,
            'ino': stat_result.st_ino,
            'ctime_ns': stat_result.st_ctime_ns,
        }
    )


def _kind_of(info) -> str:
    if stat.S_ISDIR(info.st_mode):
        return 'directory'
    if stat.S_ISREG(info.st_mode):
        return 'file'
    return 'other'


def _list_members(path: pathlib.Path) -> list:
    children = sorted(path.iterdir())
    if len(children) > MAX_DIRECTORY_ENTRIES:
        raise _insufficient('catalog_directory_too_large')
    listing = []
    folded_names = set()
    for member in children:
        _check_path(member)
        member_stat = member.lstat()
        folded = member.name.casefold()
        if folded in folded_names:
            raise _insufficient('ambiguous_catalog_member')
        folded_names.add(folded)
        listing.append({'name': member.name, 'kind': _kind_of(member_stat)})
    return listing


def _absent(records, relative):
    records.append({'relative': relative, 'present': False, 'identity': None, 'entries': []})


def _directory(base, relative, records):
    """List one catalog folder, appending its record to `records`; None when the folder is absent."""
    target = base / relative
    _check_path(target)
    first_look = None
    with contextlib.suppress(FileNotFoundError):
        first_look = target.stat()
    if first_look is None:
        return _absent(records, relative)
    if not stat.S_ISDIR(first_look.st_mode):
        raise _insufficient('catalog_directory_not_directory')
    listing = _list_members(target)
    _check_path(target)
    second_look = target.stat()
    unchanged = _identity(first_look) == _identity(second_look) and (
        first_look.st_mtime_ns == second_look.st_mtime_ns
    )
    if not unchanged:
        raise _insufficient('catalog_changed')
    records.append(
        {
            'relative': relative,
            'present': True,
            'identity': _identity(first_look),
            'entries': listing,
        }
    )
    return listing


def _unique_pairs(items):
    collected = {}
    for key, member in items:
        if key in collected:
            raise ValueError('duplicate_json_member')
        collected[key] = member
    return collected


def _no_constants(_name):
    raise ValueError('nonfinite_json_value')


def _mapping(text):
    """A strict JSON object: duplicate members and NaN/Infinity are refused, not silently kept."""
    try:
        parsed = json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_no_constants)
        if not isinstance(parsed, dict):
            raise ValueError('mapping_required')
        return improvement_cases._frozen(parsed)
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise _insufficient('invalid_catalog_json') from exc


def _split(text, is_loop):
    """(header, body) of a note. Ordinary notes without frontmatter give (None, text)."""
    if is_loop:
        found = _LOOP_FM.match(text)
        if not found:
            raise ValueError('loop_frontmatter_required')
        return found.groups()
    pieces = fastyaml.split_frontmatter(text)
    if pieces is not None:
        return pieces
    if text.startswith('---'):
        raise ValueError('unfinished_frontmatter')
    return None, text


def _uses_aliases(header) -> bool:
    # Even a bounded source can blow up exponentially through YAML aliases while the metadata is
    # canonicalised, so aliases are refused before anything is loaded.
    return any(isinstance(token, yaml.tokens.AliasToken) for token in yaml.scan(header))


def _frontmatter(text, *, as_loop=False):
    try:
        header, body = _split(text, as_loop)
        if header is None:
            return {}, body
        if _uses_aliases(header):
            raise ValueError('yaml_alias_unsupported')
        loaded = fastyaml.safe_load(header)
        if loaded is None and not as_loop:
            # An empty header on an ordinary note means no metadata; a loop must have a mapping.
            loaded = {}
        if not isinstance(loaded, dict):
            raise ValueError('frontmatter_mapping_required')
        return improvement_cases._frozen(_yaml_values(loaded)), body
    except Exception as exc:
        # A parser message can quote the source, so callers only ever see this fixed reason.
        raise _insufficient('invalid_catalog_frontmatter') from exc


def _yaml_values(node):
    """Keep plain YAML dates as ISO strings in JSON, the way production metadata does."""
    if isinstance(node, (dt.date, dt.datetime)):
        return node.isoformat()
    if isinstance(node, list):
        return [_yaml_values(member) for member in node]
    if isinstance(node, dict):
        if not all(isinstance(key, str) for key in node):
            raise ValueError('unsupported_yaml_key')
        return {key: _yaml_values(member) for key, member in node.items()}
    return node


class _FileReader:
    """Reads catalog files within the size limits and keeps their records in reading order."""

    def __init__(self, root):
        self.root = root
        self.records = []
        self._identities = set()
        self._bytes = 0

    def _refuse_hard_links(self, candidate):
        links = 1
        with contextlib.suppress(FileNotFoundError):
            links = candidate.stat().st_nlink
        if links != 1:
            raise _insufficient('linked_catalog_file')

    def read(self, relative, *, optional=False):
        if len(self.records) >= MAX_CATALOG_FILES:
            raise _insufficient('catalog_too_large')
        candidate = self.root / relative
        _check_path(candidate)
        self._refuse_hard_links(candidate)
        source = ContextSource('catalog:' + relative, self.root, relative, not optional)
        metadata, text = _read(source)
        if metadata['present']:
            if metadata['identity'] in self._identities:
                raise _insufficient('duplicate_catalog_identity')
            self._identities.add(metadata['identity'])
            self._bytes += len(text.encode('utf-8'))
            if self._bytes > MAX_CATALOG_BYTES:
                raise _insufficient('catalog_too_large')
        record = {**metadata, 'projection': None}
        self.records.append(record)
        return text, record

    def note(self, relative, *, as_loop=False):
        """Read a markdown note and store its frontmatter as the file's projection."""
        text, record = self.read(relative)
        meta, body = _frontmatter(text, as_loop=as_loop)
        record['projection'] = meta
        return meta, body


def _is_note(entry) -> bool:
    return entry['kind'] == 'file' and pathlib.Path(entry['name']).match('*.md')


def _agent_card(slug, meta):
    return {
        'slug': slug,
        'name': meta.get('name', slug),
        'role': meta.get('role', ''),
        'model': meta.get('model', ''),
        'tags': agent_tags.tags_of(meta),
        'skills': meta.get('skills', []) or [],
    }


def _workflow_card(slug, meta):
    step_list = meta.get('steps', []) or []
    if not isinstance(step_list, list):
        raise _insufficient('invalid_catalog_workflow')
    group = meta.get('group')
    return {
        'slug': slug,
        'name': meta.get('name', slug),
        'status': workflow_graph.workflow_status(meta),
        'description': meta.get('description', ''),
        'group': _DEFAULT_GROUP if group is None else (str(group).strip() or _DEFAULT_GROUP),
        'agents': [step.get('agent') for step in step_list if isinstance(step, dict)],
        'n_steps': len(step_list),
    }


def _agents_and_workflows(root, reader, directories, caps, layout):
    for kind in ('agents', 'workflows'):
        flat = _directory(root, kind, directories)
        old = _directory(root, 'Naota/' + kind, directories)
        folder, members = kind, flat
        if flat is None:
            # The old Naota/<kind> folder counts only while the flat one does not exist.
            folder = kind if old is None else 'Naota/' + kind
            members = old or []
        layout[kind] = folder
        build = _agent_card if kind == 'agents' else _workflow_card
        for note_entry in filter(_is_note, members):
            meta, _body = reader.note(folder + '/' + note_entry['name'])
            caps[kind].append(build(pathlib.Path(note_entry['name']).stem, meta))


def _skill_file(root, directory, inner):
    # Production asks the real filesystem for a literal SKILL.md. A case-insensitive volume may
    # answer for skill.md, so the record keeps the filename the listing actually returned.
    expected = root / directory / 'SKILL.md'
    _check_path(expected)
    if not expected.is_file():
        return None
    for item in inner:
        if item['kind'] == 'file' and item['name'].casefold() == 'skill.md':
            return item
    return None


def _skill_card(slug, meta, body, language, enabled):
    summary = body.strip()
    first_line = summary.split('\n')[0][: skill_router.SKILL_SUMMARY_MAX] if summary else ''
    described = skill_router.theo_ngon_ngu(meta, 'description', language)
    return {
        'slug': slug,
        'name': skill_router.theo_ngon_ngu(meta, 'name', language) or slug,
        'description': described or first_line,
        'group': meta.get('group') or _DEFAULT_GROUP,
        'enabled': enabled,
    }


def _is_skill_folder(entry) -> bool:
    return entry['kind'] == 'directory' and entry['name'] != '.disabled'


def _skills(root, reader, directories, caps, language):
    taken = set()
    for base, has_disabled in _SKILL_BASES:
        base_members = _directory(root, base, directories) or []
        folders = [(base, True)]
        if has_disabled:
            folders.append((base + '/.disabled', False))
        for folder, enabled in folders:
            listing = base_members if enabled else _directory(root, folder, directories) or []
            for skill_dir in filter(_is_skill_folder, listing):
                slug = skill_dir['name']
                directory = folder + '/' + slug
                contents = _directory(root, directory, directories) or []
                found = _skill_file(root, directory, contents)
                if found is not None:
                    meta, body = reader.note(directory + '/' + found['name'])
                    # The first folder holding a slug wins; a later copy is read but not listed.
                    if slug not in taken:
                        taken.add(slug)
                        caps['skills'].append(_skill_card(slug, meta, body, language, enabled))


def _paused_loops(reader):
    raw, record = reader.read('Naota/loop-state.json', optional=True)
    if raw is None:
        return {}
    # Only the pause flag matters for discovery; run summaries and earlier outputs stay private.
    paused = {
        slug: bool(state.get('auto_paused_reason'))
        for slug, state in _mapping(raw).items()
        if isinstance(state, dict)
    }
    record['projection'] = paused
    return paused


def _interval(meta) -> int:
    minutes = 60
    with contextlib.suppress(ValueError, TypeError):
        minutes = max(5, int(meta.get('interval_min', 60)))
    return minutes


def _loop_card(slug, meta, paused):
    goal = str(meta.get('goal', 'custom') or 'custom').strip().lower()
    mode = str(meta.get('mode', 'full') or '').strip().lower()
    return {
        'slug': slug,
        'name': str(meta.get('name') or slug),
        'enabled': bool(meta.get('enabled', False)),
        'mode': mode if mode in _LOOP_MODES else 'full',
        'interval_min': _interval(meta),
        'goal': goal if goal in _LOOP_GOALS else 'custom',
        'paused': paused.get(slug, False),
    }


def _loops(root, reader, directories, caps):
    paused = _paused_loops(reader)
    loop_files = _directory(root, 'Naota/loops', directories) or []
    for note_entry in filter(_is_note, loop_files):
        meta, _body = reader.note('Naota/loops/' + note_entry['name'], as_loop=True)
        caps['loops'].append(_loop_card(pathlib.Path(note_entry['name']).stem, meta, paused))


def _usage_entry(usage):
    try:
        count = int(usage.get('use_count') or 0)
        last_used = float(usage.get('last_used_at') or 0)
    except (ValueError, TypeError, OverflowError) as exc:
        raise _insufficient('invalid_catalog_priority') from exc
    if not math.isfinite(last_used):
        raise _insufficient('invalid_catalog_priority')
    return {'pinned': bool(usage.get('pinned')), 'use_count': count, 'last_used_at': last_used}


def _priorities(reader):
    raw, record = reader.read('Naota/skill-usage.json', optional=True)
    if raw is None:
        return {}
    ranks = {
        slug: _usage_entry(usage)
        for slug, usage in _mapping(raw).items()
        if isinstance(usage, dict)
    }
    record['projection'] = ranks
    return ranks


def _router_order(skills, ranks):
    def sort_key(card):
        rank = ranks.get(card['slug'], {})
        pinned_first = 0 if rank.get('pinned') else 1
        return (
            pinned_first,
            -rank.get('use_count', 0),
            -rank.get('last_used_at', 0),
            card['slug'],
        )

    return sorted((card for card in skills if card['enabled']), key=sort_key)


def _scan(root, language):
    directories = []
    reader = _FileReader(root)
    caps = {'agents': [], 'skills': [], 'workflows': [], 'loops': []}
    layout = {'skills': 'skills'}
    _agents_and_workflows(root, reader, directories, caps, layout)
    _skills(root, reader, directories, caps, language)
    _loops(root, reader, directories, caps)
    ranks = _priorities(reader)
    # The router lists every enabled skill (main_prompt_rendering.render_skill_router). Nothing is cut
    # here: the renderer applies its own character budget, identically for the trial and the chat.
    routed = _router_order(caps['skills'], ranks)
    snapshot = improvement_cases._frozen(
        {
            'version': 1,
            'root': str(root),
            'root_identity': _identity(root.stat()),
            'language': language,
            'layout': layout,
            'directories': directories,
            'files': reader.records,
            'capabilities': caps,
            'router': {'visible': routed, 'hidden_count': 0},
        }
    )
    if evidence_store.redact(snapshot) != snapshot:
        raise _insufficient('credential_bearing_catalog')
    return snapshot


def capture_catalog(root: pathlib.Path, *, language='vi') -> dict:
    """Read the exact current membership twice; this part is never promoted to complete context."""
    if not isinstance(language, str) or not re.fullmatch('[a-z]{2}', language):
        raise ValueError('invalid_catalog_language')
    try:
        resolved = _root(root)
        if resolved != root:
            raise _insufficient('catalog_root_changed')
        snapshot = _scan(resolved, language)
        if _scan(resolved, language) != snapshot:
            raise _insufficient('catalog_changed')
        return snapshot
    except (OSError, RuntimeError) as exc:
        raise _insufficient('catalog_unavailable') from exc
