"""Read-only snapshot of what an ordinary dashboard turn would show the main model.

Only one closed profile is supported: a Claude subscription chosen explicitly in
settings, a normal web SQL session, adaptive context that never assigns paths,
plugins that were already loaded, and no native ambient instructions, settings or
auto-memory the owner did not approve. Anything outside that profile is refused
before the capture claims to be complete.

The snapshot never holds candidate or fixture bodies, and this module never runs
the live prompt builder, decrypts settings, migrates, syncs or starts an engine.
Instead it checks that the loaded renderers are the exact code on disk and then
renders the same blocks itself from freshly read sources.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import sys
import threading
import types
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import improvement_trial_sql_context as SQL
from evidence_store import redact
from improvement_cases import output_path
from improvement_store import _hash
from improvement_trial_catalog import capture_catalog, _directory
from improvement_trial_context import ContextSource, _read, _root, _check_path
from improvement_trial_file_sources import _root as _owner_root, _authority, _acl_hash
from improvement_trial_plugins import PluginCapabilityProjection
from improvement_trial_selection import _read_stable, MAX_SETTINGS_BYTES
from improvement_trial_semantics import capture_semantics, validate_capture

MAX_DASHBOARD_FILES = 800
MAX_NATIVE_RULE_FILES = 100

_SERVER = Path(__file__).resolve().parent

# Bounded memo of compiled public sources, keyed by file name and checked by digest.
_COMPILED_CODE_CACHE = OrderedDict()
_COMPILE_GUARD = threading.RLock()
_COMPILE_CACHE_LIMIT = 32

_TARGET_FIELDS = frozenset(
    (
        'id',
        'generation',
        'kind',
        'canonical_ref',
        'identity',
        'source_hash',
        'protected_hash',
        'ownership',
    )
)
_TARGET_DIGEST_FIELDS = ('identity', 'source_hash', 'protected_hash')
_SKILL_REF = re.compile(r'skills/[a-z0-9][a-z0-9_-]{0,127}/SKILL\.md')
_SHA256_HEX = re.compile(r'[0-9a-f]{64}')
_SESSION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}')
_NATIVE_IMPORT = re.compile(r'(?m)(?:^|\s)@(?:[A-Za-z0-9_./~]|[A-Za-z]:)')

_REASONING_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
_LOCALE_FIELDS = ('ui_lang', 'reply_lang', 'tz')
_USAGE_FIELDS = frozenset(('in', 'out', 'turns', 'cost'))
_USAGE_COUNTERS = ('in', 'out', 'turns')

_VOLATILE_REF = 'dashboard:volatile'
_VOLATILE_LOCATOR = {'policy': 'frozen-clock-and-daily-usage-v1'}
_AUTHORITY_REF_PREFIX = 'dashboard:protected-authority:'

_RENDERER_ERROR = 'unsupported_dashboard_runtime_renderer'
_READER_ERROR = 'unsupported_dashboard_runtime_reader'

# Functions of the live app that must still be the code on disk. They are only
# compared, never called. None stands for the main module itself.
_VERIFIED_HOST_FUNCTIONS = (
    (
        None,
        (
            'build_system_prompt',
            '_project_block',
            '_session_block',
            '_liet_ke_tai_lieu',
            '_naota_core_block',
            '_gather_capabilities',
            '_naota_capability_summary',
            '_skill_router_block',
            '_dong_lan_chay_gan_nhat',
            '_brain_memory_dir',
            '_thu_muc_bo_nho',
            '_brain_root',
            '_brain_sub',
            '_agents_dir',
            '_workflows_dir',
            '_skills_dir',
            '_resonance_turn_enabled',
            '_khoi_coding',
            '_safe_serve_path',
            '_files_root',
            '_files_ceiling',
            '_naota_port',
        ),
    ),
    ('memory_control', ('profile_block', 'read_profile', '_profile_path', 'learning_enabled')),
    ('coding_store', ('_load', 'cwd_cua_phien', 'pinned_folder_prompt')),
    (
        'plugins_host',
        (
            'describe',
            'plugin_tools',
            '_load_all',
            '_iter_plugin_dirs',
            '_read_manifest',
            '_effective_enabled',
            '_theo_ngon_ngu',
        ),
    ),
    (
        'skill_router',
        (
            'list_skills',
            'list_enabled_meta',
            'cat_theo_ngan_sach',
            'xep_theo_uu_tien',
            'skills_base',
            'theo_ngon_ngu',
        ),
    ),
    ('cfgmod', ('read_settings',)),
    ('localefmt', ('ten_tz', 'now', '_cau_hinh')),
    ('context_compiler', ('dong_ho', '_nhan_mui_gio', '_bay_gio')),
    (
        'main_prompt_rendering',
        (
            'render_profile_block',
            'render_memory_block',
            'render_project_instructions',
            'render_agentic_paths',
            'render_capability_summary',
            'render_skill_router',
            'render_clock_language',
            'render_usage_block',
        ),
    ),
    (
        'main_attachment_rendering',
        ('render_attachment_lists', 'render_project_assets', 'render_session_assets'),
    ),
    ('channel_context', ('build_channel_block',)),
    ('lang_mod', ('khoi_ngon_ngu',)),
    ('lang_registry', ('get',)),
    ('system_sync', ('_mirror_signature', 'ensure_synced', 'mirror_skills')),
    ('usage_store', ('_rollup', 'summary', '_load', '_today')),
)

# Server sources whose bytes are pinned into every capture.
_PINNED_SERVER_FILES = (
    'main.py',
    'main_prompt_rendering.py',
    'main_attachment_rendering.py',
    'channel_context.py',
    'context_compiler.py',
    'memory_control.py',
    'lang.py',
    'lang_registry.py',
    'localefmt.py',
    'usage_store.py',
    'config.py',
    'coding_store.py',
    'improvement_claude.py',
    'claude_sdk_engine.py',
    'adaptive_context_runtime.py',
    'fast_path_runtime.py',
    'workflow_runs.py',
    'system_sync.py',
    'skill_router.py',
    'improvement_trial_dashboard.py',
    'improvement_recipe_sources.py',
    'improvement_trial_semantics.py',
    'improvement_trial_catalog.py',
    'improvement_trial_sql_context.py',
)

# Native Claude locations whose mere existence takes the brain out of profile.
_NATIVE_DISCOVERY_DIRS = ('skills', 'agents', 'plugins', 'commands', 'output-styles')
_NATIVE_USER_ENTRIES = (
    'CLAUDE.md',
    'rules',
    'settings.json',
    'settings.local.json',
    'remote-settings.json',
    'projects',
)
_NATIVE_ANCESTOR_ENTRIES = (
    'CLAUDE.md',
    'CLAUDE.local.md',
    '.claude/CLAUDE.md',
    '.claude/rules',
    '.claude/settings.json',
    '.claude/settings.local.json',
    '.mcp.json',
)
_NATIVE_BRAIN_ENTRIES = ('.claude/settings.json', '.claude/settings.local.json', '.mcp.json')
_MANAGED_POLICY_DIRS = {
    'win32': Path(r'C:\Program Files\ClaudeCode'),
    'linux': Path('/etc/claude-code'),
    'darwin': Path('/Library/Application Support/ClaudeCode'),
}

# Instruction files at the brain root that the owner may keep, read as protected.
_BRAIN_OWNER_FILES = (
    'CLAUDE.md',
    'CLAUDE.local.md',
    '.claude/CLAUDE.md',
    '.claude/CLAUDE.local.md',
)
_NATIVE_RULES_DIR = '.claude/rules'
_MAX_RULE_DEPTH = 20


def _utc_now():
    return datetime.now(timezone.utc)


def _stat_fingerprint(info):
    """Fields that say "same file object with the same permissions".

    ctime is deliberately left out: on POSIX it moves on any metadata write, so a
    semantic projection would break on edits that do not matter. Stable reads still
    compare their own full stamps, and the content itself is hashed elsewhere.
    """
    return {
        'device': info.st_dev,
        'inode': info.st_ino,
        'kind': stat.S_IFMT(info.st_mode),
        'birth': getattr(info, 'st_birthtime_ns', None),
        'mode': stat.S_IMODE(info.st_mode),
        'uid': getattr(info, 'st_uid', None),
        'gid': getattr(info, 'st_gid', None),
        'attributes': getattr(info, 'st_file_attributes', 0),
    }


def _protected_authority(root, relative):
    """File authority plus a recheck that every parent directory is unchanged.

    Each ancestor entry gets its incarnation replaced by the semantic fingerprint
    just observed, so a SQLite journal appearing next to the file does not count
    as a change, while a swapped directory or new ACL still does. The protected
    file keeps the exact incarnation guard from ``_authority``.
    """
    authority = _authority(root, relative)
    segments = relative.split('/')
    directory = root
    for depth, entry in enumerate(authority[:-1]):
        if depth:
            directory = directory / segments[depth - 1]
        seen = directory.lstat()
        wanted = dict(entry['incarnation'])
        if hasattr(seen, 'st_birthtime_ns'):
            wanted['birth'] = entry['incarnation']['birth']
        else:
            wanted['birth'] = None
        for field in ('mode', 'uid', 'gid', 'attributes'):
            wanted[field] = entry[field]
        current = _stat_fingerprint(seen)
        if current != wanted:
            raise ValueError('dashboard_protected_authority_changed')
        entry['incarnation'] = current
    return authority


def _source_entry(kind, ref, locator, projection, *, role='authority', identity=None):
    digest = _hash(projection)
    entry = dict(kind=kind, ref=ref, locator=locator, role=role, required=True, present=True)
    entry['identity'] = identity or _hash(locator)
    entry.update(hash=digest, projection=projection, projection_hash=digest)
    return entry


def _volatile_entry(volatile):
    return _source_entry(
        'runtime', _VOLATILE_REF, dict(_VOLATILE_LOCATOR), volatile, role='volatile'
    )


class _SourceLedger:
    """Ordered list of every observation, with one record per physical file."""

    def __init__(self):
        self.entries = []
        self.by_path = {}

    def add_semantic(self, kind, ref, locator, projection, **options):
        entry = _source_entry(kind, ref, locator, projection, **options)
        for existing in self.entries:
            if existing['ref'] == ref:
                if existing != entry:
                    raise ValueError('dashboard_source_changed')
                return
        self.entries.append(entry)

    def add_file(self, record, projection, role='authority'):
        key = str(Path(record['root']) / record['relative']).casefold()
        existing = self.by_path.get(key)
        if existing is not None:
            self._merge_file(existing, record, projection, role)
            return
        if len(self.by_path) >= MAX_DASHBOARD_FILES:
            raise ValueError('insufficient_source: dashboard_sources_too_large')
        present = record['present']
        entry = {
            'kind': 'file',
            'ref': 'dashboard-file:' + _hash(key),
            'locator': {'root': record['root'], 'relative': record['relative']},
            'role': role,
            'required': record['required'],
            'present': present,
            'identity': record['identity'],
            'hash': record['hash'],
            'projection': None,
            'projection_hash': None,
        }
        if present:
            entry['projection'] = projection
            entry['projection_hash'] = _hash(projection)
        self.by_path[key] = entry
        self.entries.append(entry)

    @staticmethod
    def _merge_file(existing, record, projection, role):
        seen_before = (existing['hash'], existing['identity'], existing['present'])
        if seen_before != (record['hash'], record['identity'], record['present']):
            raise ValueError('dashboard_source_changed')
        if existing['role'] == role and existing['projection'] == projection:
            return
        # A catalog may already list a file the owner also pinned in full. The
        # catalog metadata stays pinned in its own inventory, so the single file
        # record is simply promoted to the stronger protected role.
        if role != 'protected' or existing['role'] not in ('discovery', 'authority'):
            raise ValueError('unsupported_dashboard_source_overlap')
        existing.update(
            role=role,
            projection=projection,
            projection_hash=_hash(projection),
            required=record['required'] or existing['required'],
        )

    def read_text(self, root, relative, *, required=False, protected=False):
        path = root / relative
        _check_path(path)
        try:
            links = path.stat().st_nlink
        except FileNotFoundError:
            links = 1
        if links != 1:
            raise ValueError('insufficient_source: linked_dashboard_source')
        authority = None
        if protected and path.exists():
            authority = _protected_authority(root, relative)
        record, text = _read(ContextSource('dashboard:' + relative, root, relative, required))
        if authority is not None:
            if _protected_authority(root, relative) != authority:
                raise ValueError('dashboard_protected_authority_changed')
            self.add_semantic(
                'inventory',
                _AUTHORITY_REF_PREFIX + _hash(str(path)),
                {'root': str(root), 'relative': relative},
                authority,
            )
        if protected:
            self.add_file(record, text, 'protected')
        else:
            self.add_file(record, {'source_hash': record['hash']}, 'authority')
        return text

    def add_directories(self, prefix, records):
        for position, record in enumerate(records):
            locator = {
                'component': prefix,
                'index': position,
                'relative': record['relative'],
                'root': record.get('root', ''),
            }
            self.add_semantic('inventory', f'{prefix}:directory:{position}', locator, record)

    def add_code(self, filename):
        path = _SERVER / filename
        if path.stat().st_nlink != 1:
            raise ValueError('insufficient_source: linked_dashboard_source')
        digest, _ = _read_stable(path, 8 * MAX_SETTINGS_BYTES, digest=True)
        info = path.stat()
        node = {'dev': info.st_dev, 'ino': info.st_ino, 'ctime_ns': info.st_ctime_ns}
        record = {
            'root': str(_SERVER),
            'relative': filename,
            'required': True,
            'present': True,
            'identity': _hash(node),
            'hash': digest,
        }
        self.add_file(record, {'source_hash': digest})


def _unique_pairs(pairs):
    mapping = {}
    for key, value in pairs:
        if key in mapping:
            raise ValueError('duplicate_dashboard_key')
        mapping[key] = value
    return mapping


def _refuse_constant(_token):
    raise ValueError('nonfinite_dashboard_json')


def _parse_owner_json(raw):
    """Strict JSON object: no duplicate keys, no NaN or Infinity."""
    try:
        value = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_refuse_constant)
    except (TypeError, ValueError, RecursionError):
        value = None
    if type(value) is not dict:
        raise ValueError('insufficient_source: invalid_dashboard_json')
    return value


def _selection_supported(model):
    main = model.get('main')
    return (
        type(main) is dict
        and set(main) == {'provider', 'model'}
        and main.get('provider') == 'anthropic-cli'
        and type(main.get('model')) is str
        and bool(main['model'].strip())
    )


def _dashboard_settings_view(settings):
    """The non-secret part of settings.json that shapes a dashboard turn."""
    if type(settings) is not dict:
        raise ValueError('insufficient_source: dashboard_settings_missing')
    model = settings.get('model')
    locale = settings.get('locale')
    runtime = settings.get('context_runtime')
    if not all(type(part) is dict for part in (model, locale, runtime)):
        raise ValueError('insufficient_source: dashboard_settings_missing')
    if not _selection_supported(model):
        raise ValueError('unsupported_dashboard_selection')
    if (
        model.get('claude_auth') != 'subscription'
        or model.get('fast') is not False
        or model.get('reasoning') not in _REASONING_LEVELS
    ):
        raise ValueError('unsupported_dashboard_selection')
    for field in _LOCALE_FIELDS:
        if type(locale.get(field)) is not str or len(locale[field]) > 100:
            raise ValueError('insufficient_source: dashboard_locale_missing')
    choice = runtime.get('preset_choice')
    adaptive_ok = (
        runtime.get('mode') in ('off', 'observe', 'shadow')
        and type(choice) is dict
        and choice.get('source') == 'user'
    )
    if not adaptive_ok:
        raise ValueError('unsupported_dashboard_adaptive_context')
    # In these three modes neither FeaturePolicy nor Fast Path is ever assigned.
    main = model['main']
    return {
        'selection': {
            'provider': main['provider'],
            'model': main['model'],
            'auth_mode': model['claude_auth'],
            'reasoning': model['reasoning'],
            'fast': False,
        },
        'locale': {field: locale[field] for field in _LOCALE_FIELDS},
        'runtime': {
            'mode': runtime['mode'],
            'preset_choice': {'source': 'user', 'level': choice.get('level', '')},
        },
    }


def _clock_line(now, language, zone_name, registry):
    local = now.astimezone(ZoneInfo(zone_name))
    shift = int(local.utcoffset().total_seconds() // 60)
    sign = '+' if shift >= 0 else '-'
    hours, minutes = divmod(abs(shift), 60)
    zone_label = f'UTC{sign}{hours}'
    if minutes:
        zone_label += f':{minutes:02}'
    spec = registry.get(language)
    weekday = spec.weekdays[local.weekday()] if spec.weekdays else ''
    return spec.clock_template.format(
        hm=local.strftime('%H:%M'),
        weekday=weekday,
        date=local.strftime('%d/%m/%Y'),
        tz=f'{zone_name} ({zone_label})',
    )


def _all_code_objects(top):
    """Every code object reachable from ``top``, parents before children."""
    found = []
    pending = [top]
    while pending:
        current = pending.pop()
        found.append(current)
        children = [item for item in current.co_consts if isinstance(item, types.CodeType)]
        pending.extend(reversed(children))
    return found


def _code_objects_for(raw, filename):
    """Memoize compilation only. Callers must still read the source freshly."""
    digest = hashlib.sha256(raw).hexdigest()
    with _COMPILE_GUARD:
        cached = _COMPILED_CODE_CACHE.get(filename)
        if cached is None or cached[0] != digest:
            program = compile(raw, filename, 'exec', dont_inherit=True)
            cached = (digest, tuple(_all_code_objects(program)))
            _COMPILED_CODE_CACHE[filename] = cached
        _COMPILED_CODE_CACHE.move_to_end(filename)
        while len(_COMPILED_CODE_CACHE) > _COMPILE_CACHE_LIMIT:
            _COMPILED_CODE_CACHE.popitem(last=False)
        return cached[1]


def _plain_module_function(function, module, name):
    return (
        type(module) is types.ModuleType
        and sys.modules.get(module.__name__) is module
        and type(function) is types.FunctionType
        and function.__globals__ is module.__dict__
        and function.__name__ == name
        and not function.__closure__
        and function.__module__ == module.__name__
    )


def _verified_function(function, module, name, compiled, error):
    """Raise ``error`` unless ``function`` is compiled verbatim from its server file."""
    if not _plain_module_function(function, module, name):
        raise ValueError(error)
    # _read_stable checks the full ancestry of this canonical path before any
    # compile, so the path is not resolved again for every function (main.py
    # alone contributes many names).
    source = Path(module.__file__)
    if source != _SERVER / (module.__name__ + '.py'):
        raise ValueError(error)
    if Path(function.__code__.co_filename) != source:
        raise ValueError(error)
    if source not in compiled:
        raw, _ = _read_stable(source, 8 * MAX_SETTINGS_BYTES)
        try:
            compiled[source] = _code_objects_for(raw, function.__code__.co_filename)
        except (SyntaxError, ValueError, RecursionError):
            raise ValueError(error) from None
    if function.__code__ not in compiled[source]:
        raise ValueError(error)


def _protected_part(capture):
    return [
        record
        for record in capture['sources']
        if record['role'] == 'protected' or record['ref'].startswith(_AUTHORITY_REF_PREFIX)
    ]


def _valid_target(target, seen_ids):
    return bool(
        type(target) is dict
        and set(target) == _TARGET_FIELDS
        and target['kind'] == 'skill'
        and target['ownership'] in ('user_protected', 'user_managed')
        and type(target['canonical_ref']) is str
        and _SKILL_REF.fullmatch(target['canonical_ref'])
        and type(target['id']) is str
        and target['id']
        and target['id'] not in seen_ids
        and type(target['generation']) is int
        and target['generation'] >= 1
        and all(
            type(target[field]) is str and _SHA256_HEX.fullmatch(target[field])
            for field in _TARGET_DIGEST_FIELDS
        )
        and target['source_hash'] == target['protected_hash']
    )


def _usage_counts_ok(counts):
    if set(counts) != _USAGE_FIELDS:
        return False
    for field in _USAGE_COUNTERS:
        if type(counts[field]) is not int or counts[field] < 0:
            return False
    cost = counts['cost']
    return type(cost) in (int, float) and math.isfinite(cost) and cost >= 0


def _native_probe_paths(user_root, root):
    """Paths, in fixed order, that a native Claude run could pick up on its own."""
    paths = [user_root / name for name in (*_NATIVE_USER_ENTRIES, *_NATIVE_DISCOVERY_DIRS)]
    for ancestor in root.parents:
        paths += [ancestor / entry for entry in _NATIVE_ANCESTOR_ENTRIES]
        paths += [ancestor / '.claude' / name for name in _NATIVE_DISCOVERY_DIRS]
    paths += [root / entry for entry in _NATIVE_BRAIN_ENTRIES]
    # The brain's own .claude/skills goes through the canonical and mirror
    # catalog; no other native discovery folder has a checked projector here.
    paths += [root / '.claude' / name for name in _NATIVE_DISCOVERY_DIRS if name != 'skills']
    return paths


def _latest_workflow_line(latest, plugin_view, host, zone_name):
    if not latest:
        return ''
    import workflow_runs

    english = plugin_view['locale']['resolved'] != host.lang_registry.MAC_DINH
    labels = workflow_runs.NHAN_TRANG_THAI_EN if english else workflow_runs.NHAN_TRANG_THAI
    started = datetime.fromtimestamp(latest['started_at'], ZoneInfo(zone_name))
    when = started.strftime('%H:%M %d/%m')
    return (
        f'Lần chạy quy trình gần nhất: {latest["name"]} lúc {when} '
        f'({labels[latest["status"]]}). '
        'Chi tiết hay các lần khác: tool naota_workflow (op=runs, op=show).'
    )


class DashboardContextCapture:
    def __init__(
        self, *, host, sql, plugins, project_root: Path, state_root: Path, native_user_root: Path
    ):
        concrete = (
            type(host) is types.ModuleType
            and sys.modules.get('main') is host
            and Path(host.__file__).resolve() == _SERVER / 'main.py'
            and type(sql) is SQL.SQLiteContextProjection
            and type(plugins) is PluginCapabilityProjection
            and plugins.host is host.plugins_host
            and plugins.packs is sys.modules.get('packs')
        )
        if not concrete:
            raise TypeError('concrete_dashboard_dependencies_required')
        self.host = host
        self.sql = sql
        self.plugins = plugins
        self.project_root = project_root
        self.state_root = state_root
        self.native_user_root = native_user_root

    def __call__(self, owner, surface, targets):
        return self._capture(owner, surface, targets)

    @staticmethod
    def _volatile_records(frozen, surface):
        same_surface = frozen['surface'] == surface
        if not same_surface or frozen['baseline_context']['coverage'] != 'complete':
            raise ValueError('dashboard_capture_changed')
        return [record for record in frozen['sources'] if record['ref'] == _VOLATILE_REF]

    def revalidate(self, owner, surface, targets, *, frozen_capture):
        frozen = validate_capture(frozen_capture)
        found = self._volatile_records(frozen, surface)
        if len(found) != 1:
            raise ValueError('invalid_dashboard_volatile_snapshot')
        record = found[0]
        if record['kind'] != 'runtime' or record['role'] != 'volatile':
            raise ValueError('invalid_dashboard_volatile_snapshot')
        fresh = self._capture(owner, surface, targets, volatile=record['projection'])
        if fresh != frozen:
            raise ValueError('dashboard_context_changed')
        return fresh

    def recipe_capture(self, owner, surface, targets, *, frozen_capture):
        """Current discovery, replayed with the frozen clock, usage and owner rules."""
        frozen = validate_capture(frozen_capture)
        found = self._volatile_records(frozen, surface)
        if len(found) != 1:
            raise ValueError('invalid_dashboard_volatile_snapshot')
        volatile = found[0]['projection']
        well_formed = (
            type(volatile) is dict
            and set(volatile) == {'clock_utc', 'usage_total'}
            and volatile['usage_total'] is not None
            and found[0] == _volatile_entry(volatile)
        )
        if not well_formed:
            raise ValueError('invalid_dashboard_volatile_snapshot')
        fresh = self._capture(owner, surface, targets, volatile=volatile)
        if _protected_part(fresh) != _protected_part(frozen):
            raise ValueError('dashboard_protected_context_changed')
        return fresh

    def _check_surface(self, surface):
        supported = (
            type(surface) is dict
            and set(surface) == {'kind', 'session_id', 'language'}
            and surface['kind'] == 'dashboard'
            and type(surface['session_id']) is str
            and _SESSION_ID.fullmatch(surface['session_id'])
            and type(surface['language']) is str
            and surface['language'] in self.host.lang_registry.LANGS
        )
        if not supported:
            raise ValueError('unsupported_dashboard_surface')

    def _check_layout(self):
        for folder in (self.project_root, self.state_root):
            if _root(folder) != folder:
                raise ValueError('dashboard_root_changed')
        host = self.host
        ordinary = (
            host.CLAUDE_MD_PATH == self.project_root / 'CLAUDE.md'
            and host.cfgmod.SETTINGS_PATH == self.state_root / 'settings.json'
            and host.cfgmod.STATE_DIR == self.state_root
            and host.coding_store.STORE_PATH == self.state_root / 'coding.json'
            and host.usage_store._PATH == self.state_root / 'usage.json'
            and self.sql.workflow_db is not None
        )
        if not ordinary:
            raise ValueError('unsupported_dashboard_host_layout')

    @staticmethod
    def _starting_volatile(volatile):
        if volatile is not None:
            if type(volatile) is not dict or set(volatile) != {'clock_utc', 'usage_total'}:
                raise ValueError('invalid_dashboard_volatile_snapshot')
            # Round-trip through JSON: a deep copy that also refuses NaN.
            return json.loads(json.dumps(volatile, allow_nan=False))
        now = _utc_now()
        if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('invalid_dashboard_clock')
        return {'clock_utc': now.astimezone(timezone.utc).isoformat(), 'usage_total': None}

    def _capture(self, owner, surface, targets, volatile=None):
        try:
            root = _owner_root(owner)
            self._check_surface(surface)
            self._check_layout()
            volatile = self._starting_volatile(volatile)
            # Scan twice with the same frozen volatile values; any drift between
            # the two passes means a source moved while we were reading it.
            first = self._scan(owner, root, surface, targets, volatile)
            settled = next(
                record['projection']
                for record in first['sources']
                if record['ref'] == _VOLATILE_REF
            )
            if self._scan(owner, root, surface, targets, settled) != first:
                raise ValueError('dashboard_sources_changed_during_capture')
            if _owner_root(owner) != root:
                raise ValueError('dashboard_root_changed')
            return first
        except SQL._ScopeError:
            raise
        except (OSError, RuntimeError, UnicodeError, ZoneInfoNotFoundError) as error:
            raise ValueError('insufficient_source: dashboard_source_unavailable') from error

    def _stored_sql(self, owner, surface):
        # Look up the stored session row through the bounded SELECT-only reader,
        # then let the full SQL capture recheck owner, channel and project.
        source = self.sql.existing_sources.get(self.sql.session_db)
        if type(source) is not SQL.ExistingSQLiteSource:
            raise ValueError('sql_context_lifetime_required')
        query = 'SELECT ' + ','.join(SQL._SESSION_FIELDS)
        query += ' FROM main.sessions WHERE id=? LIMIT 2'
        with source.lock, SQL._existing_reader(source) as reader:
            row = SQL._one(reader, query, (surface['session_id'],))
            project = row['project_id'] or ''
        return self.sql.capture(owner, surface['session_id'], project)

    def _settings_source(self, ledger):
        path = self.state_root / 'settings.json'
        raw, _ = _read_stable(path, MAX_SETTINGS_BYTES)
        view = _dashboard_settings_view(_parse_owner_json(raw.decode('utf-8')))
        # While its stat key still matches, the app's config cache is what a live
        # turn would use, so it must project to the very same view.
        cache = self.host.cfgmod._SETTINGS_CACHE
        info = path.stat()
        cache_live = cache.get('sig') == (info.st_mtime_ns, info.st_size)
        if cache_live and cache.get('cfg') is not None:
            if _dashboard_settings_view(_parse_owner_json(cache['cfg'])) != view:
                raise ValueError('dashboard_runtime_config_stale')
        identity = _hash({'file': _stat_fingerprint(info), 'acl_hash': _acl_hash(path)})
        ledger.add_semantic(
            'inventory',
            'dashboard:settings',
            {'source': str(path), 'fields': 'dashboard-nonsecret-v1'},
            view,
            identity=identity,
        )
        return view

    def _verify_runtime(self, ledger, language):
        """Prove the loaded renderers and settings readers are the on-disk code.

        This is a closed list for one app path, not a general way to vouch for
        arbitrary Python. Nothing on the list is called here.
        """
        host, compiled = self.host, {}
        resolved = [
            (host if attribute is None else getattr(host, attribute), names)
            for attribute, names in _VERIFIED_HOST_FUNCTIONS
        ]
        for module, names in resolved:
            for name in names:
                found = getattr(module, name, None)
                _verified_function(found, module, name, compiled, _RENDERER_ERROR)
        _verified_function(host.get_store, host.sessions, 'get_store', compiled, _RENDERER_ERROR)
        wired = (
            host.lang_mod.lang_registry is host.lang_registry
            and host.main_attachment_rendering.os is os
            and host.channel_context.json is json
        )
        if not wired:
            raise ValueError(_RENDERER_ERROR)
        runtime = host._CONTEXT_RUNTIME
        if (
            type(runtime) is not host.context_runtime.ObserveRuntime
            or type(host._FAST_PATH) is not host.fast_path_runtime.FastPathCanary
        ):
            raise ValueError(_READER_ERROR)
        fast_path = host._FAST_PATH
        cfg = host.cfgmod
        _verified_function(runtime._settings_reader, cfg, 'read_settings', compiled, _READER_ERROR)
        _verified_function(fast_path.settings_reader, cfg, 'read_settings', compiled, _READER_ERROR)
        if fast_path.runtime is not runtime:
            raise ValueError(_READER_ERROR)
        adaptive = host._ADAPTIVE_CONTEXT
        if adaptive is not None:
            if type(adaptive) is not host.adaptive_context_runtime.AdaptiveContextCanary:
                raise ValueError(_READER_ERROR)
            if adaptive.runtime is not runtime:
                raise ValueError(_READER_ERROR)
            _verified_function(
                adaptive.settings_reader, cfg, 'read_settings', compiled, _READER_ERROR
            )
        import improvement_claude

        _verified_function(
            improvement_claude._managed_policy,
            improvement_claude,
            '_managed_policy',
            compiled,
            _RENDERER_ERROR,
        )
        spec = host.lang_registry.get(language)
        router = host.skill_router
        ledger.add_semantic(
            'inventory',
            'dashboard:rendering-runtime',
            {'profile': 'verified-dashboard-renderers-v1'},
            {
                'language': {
                    field: getattr(spec, field)
                    for field in ('code', 'clock_template', 'weekdays', 'lang_directive', 'nudge')
                },
                'memory_cap': host.MEMORY_INDEX_MAX,
                'project_instructions_max': host.sessions.PROJECT_INSTRUCTIONS_MAX,
                'project_files_max': host.PROJECT_FILES_LIET_KE,
                'project_file_max': host.PROJECT_GHIM_FILE_MAX,
                'project_total_max': host.PROJECT_GHIM_TONG_MAX,
                'attachment_suffixes': sorted(host.PROJECT_GHIM_DUOI),
                'skill_description_max': router.SKILL_DESC_MAX,
                'skill_list_max': router.SKILL_LIST_MAX,
                'skill_char_budget': router.SKILL_LIST_CHAR_BUDGET,
            },
        )

    def _check_native_absence(self, root, ledger):
        """Refuse when any native Claude instruction, setting or discovery path exists.

        Nothing inside those paths is read (no global instructions, auth or other
        transcripts). Existence alone is out of profile, even if some cache marks
        it disabled, because capture cannot run that loader or open private files.
        """
        user_root = Path.home() / '.claude'
        if (
            os.environ.get('CLAUDE_CONFIG_DIR')
            or not user_root.is_absolute()
            or user_root != self.native_user_root
        ):
            raise ValueError('unsupported_native_ambient_root')
        _check_path(user_root)
        if sys.platform not in _MANAGED_POLICY_DIRS:
            raise ValueError('unsupported_native_ambient_policy')
        probes = _native_probe_paths(user_root, root)
        probes.append(_MANAGED_POLICY_DIRS[sys.platform] / 'CLAUDE.md')
        kernel = self.project_root / 'CLAUDE.md'
        absent = []
        for path in probes:
            if path == kernel:
                continue
            _check_path(path)
            try:
                path.lstat()
            except FileNotFoundError:
                absent.append({'path': str(path), 'present': False})
            else:
                raise ValueError('unsupported_native_ambient_context')
        import improvement_claude

        policy = improvement_claude._managed_policy()
        if policy != 'absent':
            raise ValueError('unsupported_native_ambient_policy')
        ledger.add_semantic(
            'inventory',
            'dashboard:native-ambient',
            {'profile': 'native-owner-absence-v1'},
            {'user_root': str(user_root), 'probes': absent, 'managed_policy': policy},
        )

    def _record_sync_state(self, root, ledger, serving):
        sync = self.host.system_sync
        key = str(root)
        warmed = (
            type(sync._SYNCED_ROOTS) is set
            and key in sync._SYNCED_ROOTS
            and type(sync._MIRROR_SIG) is dict
            and type(sync._MIRROR_RETRY) is dict
            and not sync._MIRROR_RETRY.get(key)
            and sync._MIRROR_SIG.get(key) == sync._mirror_signature(root / 'skills')
        )
        if not warmed:
            raise ValueError('unsupported_dashboard_unwarmed_sync')
        ledger.add_semantic(
            'inventory',
            'dashboard:system-sync',
            {'root': key, 'component': 'prewarmed-system-sync'},
            {
                'synced': True,
                'mirror_signature': sync._MIRROR_SIG.get(key),
                'serving_ceiling': serving,
            },
        )

    def _check_session_selection(self, session, selection):
        pinned = session['pinned_provider']
        if pinned:
            if pinned != selection['provider']:
                raise ValueError('unsupported_dashboard_pinned_model')
            if (session['pinned_model'] or '') != selection['model']:
                raise ValueError('unsupported_dashboard_pinned_model')
        limits = self.host._PIN_LIMITED
        if type(limits) is not dict:
            raise ValueError('unsupported_dashboard_selection_runtime')
        for value in limits.values():
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError('unsupported_dashboard_selection_runtime')
        # A provider fallback depends on time and is not one of the frozen values.
        if pinned and limits.get(pinned, 0):
            raise ValueError('unsupported_dashboard_pinned_model')
        matching = [
            provider
            for provider in self.host.PROVIDER_DEFS
            if provider.get('id') == selection['provider']
        ]
        if len(matching) != 1 or matching[0].get('kind') != 'cli':
            raise ValueError('unsupported_dashboard_selection_runtime')

    def _record_coding_binding(self, ledger, session_id):
        path = self.state_root / 'coding.json'
        _check_path(path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        text = None
        if info is not None:
            text = _read_stable(path, MAX_SETTINGS_BYTES)[0].decode('utf-8')
        if text is not None:
            registry = _parse_owner_json(text)
            if (
                set(registry) != {'version', 'thu_muc', 'phien'}
                or registry.get('version') != 2
                or type(registry.get('thu_muc')) is not list
                or type(registry.get('phien')) is not dict
            ):
                raise ValueError('unsupported_dashboard_coding_registry')
            if session_id in registry['phien']:
                raise ValueError('unsupported_dashboard_coding_binding')
            # Only the absence of this session's binding matters; other brains'
            # bindings are not kept.
        identity = None
        if info is not None:
            identity = _hash({'file': _stat_fingerprint(info), 'acl_hash': _acl_hash(path)})
        ledger.add_semantic(
            'inventory',
            'dashboard:coding-binding',
            {'source': str(path), 'session_id': session_id},
            {
                'registry_present': text is not None,
                'version': None if text is None else 2,
                'selected_session_binding': None,
            },
            identity=identity,
        )

    @staticmethod
    def _record_catalog(root, ledger, catalog):
        for item in catalog['files']:
            ledger.add_file(item, item['projection'] or {}, 'discovery')
        ledger.add_directories('dashboard-catalog', catalog['directories'])
        ledger.add_semantic(
            'inventory',
            'dashboard:catalog',
            {'root': str(root), 'component': 'agentic-catalog'},
            {field: catalog[field] for field in ('layout', 'capabilities', 'router')},
        )

    def _record_plugins(self, root, ledger, session, ui_lang):
        view = self.plugins.capture(
            root, observed_session=session, settings_ui={'ui_lang': ui_lang}
        )
        for record in view['sources']:
            ledger.add_file(record, {'source_hash': record['hash']})
        ledger.add_directories('dashboard-plugins', view['directories'])
        fields = ('layout', 'plugins', 'visible_tools', 'runtime', 'locale')
        ledger.add_semantic(
            'inventory',
            'dashboard:plugins',
            {'root': str(root), 'component': 'plugins'},
            {field: view[field] for field in fields},
        )
        return view

    @staticmethod
    def _check_targets(root, ledger, catalog, targets):
        """Validate the skills under trial; return their casefolded paths."""
        if not isinstance(targets, list) or not 1 <= len(targets) <= 20:
            raise ValueError('unsupported_dashboard_targets')
        folded_paths, seen_ids = set(), set()
        for target in targets:
            if not _valid_target(target, seen_ids):
                raise ValueError('unsupported_dashboard_targets')
            seen_ids.add(target['id'])
            relative = output_path(target['canonical_ref'])
            folded = relative.casefold()
            if folded in folded_paths:
                raise ValueError('unsupported_dashboard_targets')
            folded_paths.add(folded)
            listed = None
            for item in catalog['files']:
                if item['relative'].casefold() == folded:
                    listed = item
                    break
            if listed is None or not listed['present'] or listed['hash'] != target['source_hash']:
                raise ValueError('dashboard_target_changed')
            info = (root / relative).stat()
            node = hashlib.sha256(f':{info.st_dev}:{info.st_ino}'.encode()).hexdigest()
            if node != target['identity']:
                raise ValueError('dashboard_target_changed')
            if not (listed['projection'] or {}).get('description'):
                raise ValueError('dashboard_target_changed')
        ledger.add_semantic(
            'inventory',
            'dashboard:targets',
            {'root': str(root), 'component': 'mutable-target-metadata'},
            targets,
        )
        return folded_paths

    @staticmethod
    def _memory_folder(root, ledger):
        # Find how the memory folder is actually spelled by listing the brain
        # root. Nothing is renamed, and facts or conversations are not listed.
        listing = []
        _directory(root, '.', listing)
        kept = [entry for entry in listing[0]['entries'] if entry['name'].casefold() == 'memory']
        listing[0]['entries'] = kept
        folders = [entry['name'] for entry in kept if entry['kind'] == 'directory']
        if len(folders) > 1:
            raise ValueError('unsupported_dashboard_memory_layout')
        folder = folders[0] if folders else 'memory'
        if folder not in ('memory', 'Memory'):
            raise ValueError('unsupported_dashboard_memory_layout')
        ledger.add_directories('dashboard-brain-root', listing)
        return folder

    def _attachment_block(self, root, ledger, sql, scope, target_paths):
        host = self.host
        files = sql[scope + '_files']
        links = sql[scope + '_links']
        bodies = []
        for item in files:
            relative = output_path(item['path'])
            if relative.casefold() in target_paths:
                raise ValueError('dashboard_target_context_overlap')
            inlined = item['pinned'] and Path(relative).suffix.lower() in host.PROJECT_GHIM_DUOI
            if not inlined:
                bodies.append(None)
                continue
            # Serving requires a real file inside this brain; keep its ACL and
            # lineage so later permission checks see the same authority.
            before = _authority(root, relative)
            body = ledger.read_text(root, relative, required=True, protected=True)
            if _authority(root, relative) != before:
                raise ValueError('dashboard_attachment_authority_changed')
            ledger.add_semantic(
                'inventory',
                'dashboard:attachment-authority:' + _hash(relative),
                {'root': str(root), 'relative': relative},
                before,
            )
            bodies.append(body)
        rendering = host.main_attachment_rendering
        lines, sections = rendering.render_attachment_lists(
            files,
            links,
            bodies,
            list_max=host.PROJECT_FILES_LIET_KE,
            allowed_suffixes=host.PROJECT_GHIM_DUOI,
            file_max=host.PROJECT_GHIM_FILE_MAX,
            total_max=host.PROJECT_GHIM_TONG_MAX,
            preserve_full_protected=True,
        )
        if scope == 'project':
            return rendering.render_project_assets(lines, sections)
        return rendering.render_session_assets(lines, sections)

    def _usage_today(self, now, zone_name):
        path = self.state_root / 'usage.json'
        _check_path(path)
        try:
            path.lstat()
        except FileNotFoundError:
            usage = {'days': {}, 'total': {}}
        else:
            raw, _ = _read_stable(path, MAX_SETTINGS_BYTES)
            usage = _parse_owner_json(raw.decode('utf-8'))
        days = usage.get('days')
        if type(days) is not dict:
            raise ValueError('insufficient_source: invalid_dashboard_usage')
        day = now.astimezone(ZoneInfo(zone_name)).strftime('%Y-%m-%d')
        bucket = days.get(day, {})
        if type(bucket) is not dict:
            raise ValueError('insufficient_source: invalid_dashboard_usage')
        if not all(type(counts) is dict for counts in bucket.values()):
            raise ValueError('insufficient_source: invalid_dashboard_usage')
        for model_key, counts in bucket.items():
            if type(model_key) is not str or not _usage_counts_ok(counts):
                raise ValueError('insufficient_source: invalid_dashboard_usage')
        return self.host.usage_store._rollup(bucket)['total']

    def _collect_rule_files(self, root, ledger, folder, listed, collected):
        for entry in _directory(root, folder, listed) or []:
            name = folder + '/' + entry['name']
            if entry['kind'] == 'directory':
                too_many = len(listed) > MAX_NATIVE_RULE_FILES
                if too_many or len(Path(name).parts) > _MAX_RULE_DEPTH:
                    raise ValueError('insufficient_source: native_rules_too_large')
                self._collect_rule_files(root, ledger, name, listed, collected)
            elif entry['kind'] == 'file' and entry['name'].endswith('.md'):
                if len(collected) >= MAX_NATIVE_RULE_FILES:
                    raise ValueError('insufficient_source: native_rules_too_large')
                body = ledger.read_text(root, name, required=True, protected=True)
                collected.append((name, body))

    def _native_owner_block(self, root, ledger):
        """Brain-native owner rules: extra protected text beside kernel and memory.

        ``@`` imports would need a resolver that does not exist yet, so any rule
        file that uses one is refused.
        """
        collected = []
        for relative in _BRAIN_OWNER_FILES:
            body = ledger.read_text(root, relative, protected=True)
            if body is not None:
                collected.append((relative, body))
        listed = []
        self._collect_rule_files(root, ledger, _NATIVE_RULES_DIR, listed, collected)
        ledger.add_directories('dashboard-native-rules', listed)
        block = ''
        for relative, body in collected:
            if _NATIVE_IMPORT.search(body):
                raise ValueError('unsupported_native_import')
            block += f'\n\n# === NATIVE OWNER INSTRUCTIONS: {relative} ===\n' + body
        return block

    def _scan(self, owner, root, surface, targets, volatile):
        host, ledger = self.host, _SourceLedger()
        rendering = host.main_prompt_rendering
        language = surface['language']
        session_id = surface['session_id']

        view = self._settings_source(ledger)
        locale, selection = view['locale'], view['selection']
        self._verify_runtime(ledger, language)
        if locale['reply_lang'] not in ('auto', language):
            raise ValueError('unsupported_dashboard_language')
        zone_name = locale['tz']
        ZoneInfo(zone_name)
        if not zone_name:
            raise ValueError('insufficient_source: dashboard_timezone_missing')
        serving = os.environ.get('NAOTA_FILES_ROOT', '').strip().lower()
        if serving not in ('brain', 'vault'):
            raise ValueError('unsupported_dashboard_serving_ceiling')
        self._record_sync_state(root, ledger, serving)

        sql = self._stored_sql(owner, surface)
        session = sql['session']
        self._check_session_selection(session, selection)
        ledger.add_semantic(
            'sql',
            'dashboard:sql',
            {'sessions': str(self.sql.session_db), 'workflow': str(self.sql.workflow_db)},
            sql,
        )
        project = sql['project']
        if project is not None:
            ledger.add_semantic(
                'sql',
                'dashboard:project-instructions',
                {
                    'database': str(self.sql.session_db),
                    'table': 'projects',
                    'id': project['id'],
                    'field': 'instructions',
                },
                project['instructions'] or '',
                role='protected',
            )
        self._check_native_absence(root, ledger)
        self._record_coding_binding(ledger, session_id)

        catalog = capture_catalog(root, language=language)
        self._record_catalog(root, ledger, catalog)
        plugin_view = self._record_plugins(root, ledger, session, locale['ui_lang'])
        target_paths = self._check_targets(root, ledger, catalog, targets)

        kernel = ledger.read_text(self.project_root, 'CLAUDE.md', required=True, protected=True)
        profile = ledger.read_text(self.state_root, 'user_profile.md', protected=True) or ''
        memory_folder = self._memory_folder(root, ledger)
        memory = ledger.read_text(root, memory_folder + '/MEMORY.md', required=True, protected=True)
        learning_text = ledger.read_text(root, memory_folder + '/learning.json')
        learning = {} if learning_text is None else _parse_owner_json(learning_text)
        if 'enabled' in learning and type(learning['enabled']) is not bool:
            raise ValueError('insufficient_source: invalid_dashboard_learning_state')

        # Rebuild the prompt in the same order as an ordinary dashboard turn.
        prompt = kernel
        prompt += rendering.render_profile_block(profile, preserve_full_protected=True)
        prompt += rendering.render_memory_block(
            memory, memory_cap=host.MEMORY_INDEX_MAX, preserve_full_protected=True
        )
        if learning.get('enabled') is False:
            prompt += host.memory_control.LEARNING_OFF_NOTE
        if project:
            prompt += rendering.render_project_instructions(
                project['name'],
                project['instructions'] or '',
                instructions_max=host.sessions.PROJECT_INSTRUCTIONS_MAX,
                preserve_full_protected=True,
            )
        prompt += self._attachment_block(root, ledger, sql, 'project', target_paths)
        prompt += self._attachment_block(root, ledger, sql, 'session', target_paths)

        layout = catalog['layout']
        if not (root / layout['agents']).is_dir() or not (root / layout['workflows']).is_dir():
            raise ValueError('unsupported_dashboard_unwarmed_sync')
        prompt += rendering.render_agentic_paths(
            str(root),
            root / layout['agents'],
            root / layout['workflows'],
            root / 'Naota/loops',
            root / layout['skills'],
        )
        capabilities = dict(catalog['capabilities'])
        capabilities['plugins'] = plugin_view['plugins']
        latest_line = _latest_workflow_line(sql['latest_workflow'], plugin_view, host, zone_name)
        prompt += rendering.render_capability_summary(capabilities, latest_line)
        router = catalog['router']
        prompt += rendering.render_skill_router(
            router['visible'],
            skills_dir=root / 'skills',
            hidden_count=router['hidden_count'],
            description_max=host.skill_router.SKILL_DESC_MAX,
        )

        now = datetime.fromisoformat(volatile['clock_utc'])
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('invalid_dashboard_clock')
        total = volatile['usage_total']
        if total is None:
            total = self._usage_today(now, zone_name)
        if type(total) is not dict or not _usage_counts_ok(total):
            raise ValueError('insufficient_source: invalid_dashboard_usage')
        ledger.add_semantic(
            'runtime',
            _VOLATILE_REF,
            dict(_VOLATILE_LOCATOR),
            {'clock_utc': volatile['clock_utc'], 'usage_total': total},
            role='volatile',
        )
        follows_user = locale['reply_lang'] == 'auto'
        decision = host.lang_mod.LangDecision(
            language, 'ui' if follows_user else 'setting', 1.0, True, theo_nguoi_dung=follows_user
        )
        prompt += rendering.render_clock_language(
            _clock_line(now, language, zone_name, host.lang_registry),
            host.lang_mod.khoi_ngon_ngu(decision),
        )
        prompt += rendering.render_usage_block(total)

        port_text = os.environ.get('NAOTA_PORT', '7777')
        if not port_text.isdecimal() or not 1 <= int(port_text) <= 65535:
            raise ValueError('unsupported_dashboard_port')
        port = int(port_text)
        telegram = host._TG_BOT is not None
        if telegram:
            # A bot object that defines its own truthiness could flip the check
            # the live channel block makes, so it is out of profile.
            for klass in type(host._TG_BOT).__mro__:
                own = vars(klass)
                if '__bool__' in own or '__len__' in own:
                    raise ValueError('unsupported_dashboard_telegram_state')
        prompt += host.channel_context.build_channel_block(
            'dashboard',
            {'session_id': session_id},
            telegram_running=telegram,
            port=port,
            brain_root=str(root),
        )
        ledger.add_semantic(
            'inventory',
            'dashboard:host',
            {'profile': 'ordinary-dashboard-v1'},
            {
                'port': port,
                'telegram_running': telegram,
                'selection': selection,
                'language': language,
                'memory_layout': memory_folder,
                'target_refs': sorted(target_paths),
                'root_identity': _hash(_stat_fingerprint(root.stat())),
            },
        )
        for filename in _PINNED_SERVER_FILES:
            if str(_SERVER / filename).casefold() not in ledger.by_path:
                ledger.add_code(filename)
        prompt += self._native_owner_block(root, ledger)

        # A target body must never already sit inside the shared context.
        for target in targets:
            raw, _ = _read_stable(root / target['canonical_ref'], MAX_SETTINGS_BYTES)
            if hashlib.sha256(raw).hexdigest() != target['source_hash']:
                raise ValueError('dashboard_target_changed')
            body = raw.decode('utf-8', errors='strict')
            if body and body in prompt:
                raise ValueError('dashboard_target_context_overlap')
        if redact(prompt) != prompt:
            raise ValueError('insufficient_source: credential_bearing_dashboard_context')
        return capture_semantics(
            surface=surface, sources=ledger.entries, content=prompt, complete_plan=True
        )
