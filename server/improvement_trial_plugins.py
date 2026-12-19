"""Plugin capability inputs, read only, for an ordinary owner on the dashboard.

What is observed is the host's real, already warmed cache. Nothing here loads a plugin, calls a
visibility or registration hook, reads settings or writes canonical state. Installed packs are
refused outright until their whole catalog and trust dependencies have a verified read-only
projector. The result is an input to a prompt, not a complete prompt."""

from __future__ import annotations

import contextvars
import hashlib
import inspect
import json
import math
import os
import re
import stat
import sys
import threading
import types
from contextlib import suppress
from pathlib import Path

import yaml

from improvement_store import _hash
from improvement_trial_context import ContextSource, _check_path, _read, _root

MAX_PLUGIN_FILES = 512
MAX_PLUGIN_BYTES = 8 * 1024 * 1024
MAX_PLUGIN_ENTRIES = 2048
MAX_PLUGIN_RUNTIME_BYTES = 1024 * 1024
_SLUG_FORM = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}\Z')
_TOOL_FORM = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')
_HOST_LOCKS = (type(threading.Lock()), type(threading.RLock()))
_SESSION_KEYS = frozenset(
    (
        'id',
        'brain',
        'channel',
        'engine',
        'model',
        'project_id',
        'pinned_provider',
        'pinned_model',
        'archived',
    )
)
# Tool names the host keeps for itself; a plugin tool with one of these names is never shown.
_HOST_TOOL_NAMES = frozenset(
    (
        'naota_connections',
        'naota_read_file',
        'naota_list_dir',
        'naota_write_file',
        'naota_use_skill',
        'naota_edit_file',
        'naota_search_files',
        'naota_run_command',
        'naota_terminal',
        'naota_process',
        'naota_web_search',
        'naota_web_fetch',
    )
)
_GOAL_FILE = (
    Path(__file__).resolve().parent.parent / 'system' / 'plugins' / 'naota-goal' / 'plugin.py'
)
# The audited, data-only source of the goal plugin. An edited source with a matching cache is still
# no licence to read an arbitrary predicate as the ordinary owner's answer.
# Pinned again after the diff was audited: the plugin now opens its store with `RS.shared()`
# rather than `RS.GoalStore()` (one store per file); the branches of `_visible` and their results
# did not change.
_GOAL_SOURCE_HASH = '39625ed24112fb9963195c7323b99d6ddaa742711e808eb2f92cc4300e58d951'
_WATCHED_SERVER_FILES = (
    'plugins_host.py',
    'packs.py',
    'localefmt.py',
    'lang_registry.py',
    'turn_context.py',
)
_MANIFEST_NAMES = ('plugin.yaml', 'plugin.yml', 'plugin.py', '__init__.py')
_ENTRY_FILES = ('plugin.py', '__init__.py')
_SOURCE_SUFFIXES = ('.py', '.yaml', '.yml', '.json')
_TRUE_WORDS = ('1', 'true', 'yes', 'on')
_FALSE_WORDS = ('0', 'false', 'no', 'off')
_MODES = ('readonly', 'safe', 'full')
_CALLBACK_KEYS = ('handler', 'check_fn', 'visible_fn')
_RUNTIME_FAULT = 'unsupported_plugin_runtime'
# Errors reading the sources that mean they are not available right now.
_UNAVAILABLE = (OSError, RuntimeError)
_PLAIN_TYPES = (str, bool, int)


def _refuse(code: str):
    raise ValueError(code)


def _short(code: str):
    """The 'insufficient_source: ...' refusal."""
    raise ValueError('insufficient_source: ' + code)


def _freeze(item, room: int):
    """Copy item; `room` is how many more levels of nesting are allowed below it."""
    if room < 0:
        _refuse(_RUNTIME_FAULT)
    kind = type(item)
    if item is None or kind in _PLAIN_TYPES or (kind is float and math.isfinite(item)):
        return item
    if kind in (list, tuple):
        return [_freeze(child, room - 1) for child in item]
    if kind is dict and all(type(name) is str for name in item):
        return {name: _freeze(child, room - 1) for name, child in item.items()}
    return _refuse(_RUNTIME_FAULT)


def _snapshot(value):
    """A size-limited JSON copy that never calls an object's own serialization."""
    copied = _freeze(value, 40)
    encoded = json.dumps(copied, ensure_ascii=False, allow_nan=False).encode('utf-8')
    if len(encoded) > MAX_PLUGIN_RUNTIME_BYTES:
        _short('plugin_projection_too_large')
    return copied


def _unique_pairs(pairs) -> dict:
    collected = {}
    for name, member in pairs:
        if name in collected:
            _refuse('duplicate_plugin_member')
        collected[name] = member
    return collected


class _StrictYamlLoader(yaml.SafeLoader):
    """SafeLoader whose mappings refuse a repeated key."""


def _strict_mapping(loader, node):
    built = [
        (loader.construct_object(key, deep=True), loader.construct_object(member, deep=True))
        for key, member in node.value
    ]
    return _unique_pairs(built)


_StrictYamlLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _strict_mapping)


def _no_constants(_word):
    _refuse('nonfinite')


def _parse_yaml(text):
    tokens = yaml.scan(text, Loader=yaml.SafeLoader)
    if any(isinstance(token, yaml.tokens.AliasToken) for token in tokens):
        _refuse('plugin_yaml_alias_unsupported')
    loaded = yaml.load(text, Loader=_StrictYamlLoader)
    return {} if loaded is None else loaded


def _parse_json(text):
    return json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_no_constants)


# What a malformed state file or manifest can raise while it is parsed.
_BAD_METADATA = (TypeError, ValueError, yaml.YAMLError, RecursionError)


def _parse_mapping(text, *, as_yaml=False):
    try:
        parsed = _parse_yaml(text) if as_yaml else _parse_json(text)
        if type(parsed) is not dict:
            _refuse('mapping_required')
        return _snapshot(parsed)
    except _BAD_METADATA as error:
        raise ValueError('insufficient_source: invalid_plugin_metadata') from error


def _stat_or_none(path):
    with suppress(FileNotFoundError):
        return path.stat()
    return None


def _version(info):
    return _stat_identity(info), info.st_mtime_ns


def _stat_identity(info):
    return _hash({'dev': info.st_dev, 'ino': info.st_ino, 'ctime_ns': info.st_ctime_ns})


def _member_kind(info) -> str:
    if stat.S_ISDIR(info.st_mode):
        return 'directory'
    if stat.S_ISREG(info.st_mode):
        return 'file'
    return _short('unsupported_plugin_member')


class _Observation:
    """Every file and folder one scan looked at, in the order it looked."""

    def __init__(self):
        self.records = []
        self.listings = []
        self.texts = {}
        self.size = 0

    def _list_members(self, folder) -> list:
        children = sorted(folder.iterdir())
        if len(children) > MAX_PLUGIN_ENTRIES:
            _short('plugin_directory_too_large')
        listed, folded = [], set()
        for child in children:
            _check_path(child)
            child_stat = child.lstat()
            lowered = child.name.casefold()
            if lowered in folded:
                _short('ambiguous_plugin_member')
            folded.add(lowered)
            listed.append({'name': child.name, 'kind': _member_kind(child_stat)})
        return listed

    def directory(self, root, relative):
        too_deep = len(Path(relative).parts) > 32
        if len(self.listings) >= MAX_PLUGIN_ENTRIES or too_deep:
            _short('plugin_directory_too_large')
        folder = root / relative
        _check_path(folder)
        note = {'root': str(root), 'relative': relative}
        opened = _stat_or_none(folder)
        if opened is None:
            self.listings.append({**note, 'present': False, 'identity': None, 'entries': []})
            return None
        if not stat.S_ISDIR(opened.st_mode):
            _short('plugin_not_directory')
        listed = self._list_members(folder)
        closed = folder.stat()
        _check_path(folder)
        if _version(opened) != _version(closed):
            _short('plugin_sources_changed')
        self.listings.append(
            {**note, 'present': True, 'identity': _stat_identity(opened), 'entries': listed}
        )
        return listed

    def take(self, root, relative, *, required=False):
        """The text of one source file (None when absent), read once per scan."""
        location = str(root / relative)
        if location in self.texts:
            return self.texts[location]
        if len(self.records) >= MAX_PLUGIN_FILES:
            _short('plugin_sources_too_large')
        target = root / relative
        _check_path(target)
        found = _stat_or_none(target)
        if found is not None and found.st_nlink != 1:
            _short('linked_plugin_source')
        record, content = _read(ContextSource('plugin:' + location, root, relative, required))
        if content is not None:
            self.size += len(content.encode('utf-8'))
        if self.size > MAX_PLUGIN_BYTES:
            _short('plugin_sources_too_large')
        self.records.append(record)
        self.texts[location] = content
        return content

    def walk(self, root, relative):
        for member in self.directory(root, relative) or []:
            name = member['name']
            nested = (Path(relative) / name).as_posix()
            if member['kind'] != 'directory':
                if name.endswith(_SOURCE_SUFFIXES):
                    self.take(root, nested, required=True)
            elif name != '__pycache__':
                # Python's bytecode cache is no source dependency, so it is never read.
                self.walk(root, nested)


def _all_code_objects(top):
    """Every code object compiled into `top`, nested functions and classes included."""
    pending = [top]
    while pending:
        current = pending.pop()
        yield current
        inner = [part for part in current.co_consts if isinstance(part, types.CodeType)]
        pending.extend(reversed(inner))


def _is_module(value) -> bool:
    return type(value) is types.ModuleType


def _env_word(name: str) -> str:
    return str(os.getenv(name, '') or '').strip().lower()


def _is_real_host(module, name: str) -> bool:
    if not _is_module(module) or sys.modules.get(name) is not module:
        return False
    return Path(module.__file__).resolve() == Path(__file__).parent / (name + '.py')


def _session_shape_ok(session, root) -> bool:
    if type(session) is not dict or set(session) != _SESSION_KEYS:
        return False
    if session['brain'] != str(root) or session['channel'] != 'web':
        return False
    archived = session['archived']
    if type(archived) is not int or archived != 0:
        return False
    return isinstance(session['id'], str) and bool(session['id'])


def _ui_shape_ok(settings_ui) -> bool:
    if type(settings_ui) is not dict or set(settings_ui) != {'ui_lang'}:
        return False
    chosen = settings_ui['ui_lang']
    return type(chosen) is str and len(chosen) <= 50


def _binding_ok(binding, turn, session) -> bool:
    current = binding.turn
    if type(binding) is not turn._Binding or binding.alive is not True or type(current) is not dict:
        return False
    if current.get('kenh') != 'dashboard' or current.get('la_chu') is not True:
        return False
    if current.get('agent') is not None or current.get('session_id') != session['id']:
        return False
    return not (current.get('job') or current.get('team_gate'))


def _check_state(state) -> None:
    if set(state) - {'enabled', 'disabled', 'removed'}:
        _refuse('unsupported_plugin_state')
    for slugs in state.values():
        well_formed = type(slugs) is list and all(
            type(slug) is str and _SLUG_FORM.fullmatch(slug) for slug in slugs
        )
        if not well_formed:
            _short('invalid_plugin_state')


def _check_manifest_types(manifest) -> None:
    for key in ('name', 'description', 'author', 'min_mode'):
        if type(manifest.get(key, '')) is not str:
            _refuse('unsupported_plugin_manifest')
    for key in ('tools', 'hooks'):
        names = manifest.get(key) or []
        if type(names) is not list or not all(type(name) is str for name in names):
            _refuse('unsupported_plugin_manifest')


def _wanted(slug, source, manifest, state) -> bool:
    if slug in state.get('removed', []):
        return False
    wanted = bool(manifest.get('enabled', False))
    if source == 'bundled':
        if slug in state.get('disabled', []):
            wanted = False
        elif slug in state.get('enabled', []):
            wanted = True
    return wanted


def _runtime_matches_manifest(plugin, host, manifest, source, pdir, root) -> bool:
    context = plugin.ctx
    if plugin.source != source or type(context) is not host.PluginContext:
        return False
    if context.dir != pdir or context.vault_root != str(root):
        return False
    if plugin.name != (manifest.get('name') or plugin.slug):
        return False
    if plugin.description != str(manifest.get('description') or '').strip():
        return False
    return plugin.tools is context._tools and type(plugin.tools) is list


def _module_inside(module, pdir):
    """The file of a module loaded from inside pdir, else None."""
    if not _is_module(module):
        return None
    location = module.__dict__.get('__file__')
    if not isinstance(location, str):
        return None
    file = Path(location)
    if file.is_absolute() and file.is_relative_to(pdir):
        return file
    return None


def _own_functions(module_name, namespace):
    """Functions a module defines itself, methods of its own classes included, in order."""
    for item in list(namespace.values()):
        if isinstance(item, types.FunctionType):
            if item.__module__ == module_name:
                yield item
        elif isinstance(item, type) and item.__module__ == module_name:
            for attribute in vars(item).values():
                wrapped = isinstance(attribute, (staticmethod, classmethod))
                target = attribute.__func__ if wrapped else attribute
                if isinstance(target, types.FunctionType):
                    yield target


class _Scan:
    """One pass over every source the plugin answer depends on."""

    def __init__(self, projection, root, session, settings_ui):
        self.host = projection.host
        self.packs = projection.packs
        self.root = root
        self.session = session
        self.settings_ui = settings_ui
        self.seen = _Observation()
        self.compiled = {}
        self.visible = set()

    def check_turn(self) -> None:
        turn = sys.modules.get('turn_context')
        has_var = _is_module(turn) and isinstance(turn._CURRENT, contextvars.ContextVar)
        if not has_var:
            _refuse('unsupported_plugin_surface')
        bound = turn._CURRENT.get()
        if bound is not None and not _binding_ok(bound, turn, self.session):
            _refuse('unsupported_plugin_surface')

    def locations(self) -> None:
        self.bundled = Path(self.host.BUNDLED_DIR)
        self.global_dir = Path(self.host.GLOBAL_DIR)
        self.state_path = Path(self.host._STATE_PATH)
        self.pack_dir = Path(self.packs.PACKS_DIR)
        self.ledger_path = Path(self.packs.LEDGER)
        parents = (self.bundled, self.global_dir, self.state_path, self.pack_dir, self.ledger_path)
        for parent in (place.parent for place in parents):
            if _root(parent) != parent:
                _short('plugin_root_changed')

    def read_state(self) -> None:
        self.state_raw = self.seen.take(self.state_path.parent, self.state_path.name)
        self.state = {} if self.state_raw is None else _parse_mapping(self.state_raw)
        _check_state(self.state)

    def check_packs(self) -> None:
        ledger_path = self.ledger_path
        ledger_raw = self.seen.take(ledger_path.parent, ledger_path.name)
        members = self.seen.directory(self.pack_dir.parent, self.pack_dir.name)
        # Accepting packs exactly also depends on the core connector catalog, the core-off state,
        # compatibility and the code-consent ledger. It is never approximated.
        has_pack = any(
            member['kind'] == 'directory' and not member['name'].startswith(('.', '_'))
            for member in members or []
        )
        cached = self.packs._cache
        if (
            has_pack
            or cached.get('packs')
            or cached.get('connectors')
            or (ledger_raw and _parse_mapping(ledger_raw))
        ):
            _refuse('unsupported_pack_context')
        self.pack_off = str(os.getenv('NAOTA_DISABLE_PACKS', '')).strip().lower() in _TRUE_WORDS
        self.pack_signature = self._pack_signature(members, ledger_raw)

    def _pack_signature(self, members, ledger_text):
        if self.pack_off:
            return 'off'
        if members is None:
            return None
        folder = self.pack_dir.stat()
        parts = [(folder.st_mtime_ns, folder.st_size)]
        if ledger_text is not None:
            ledger = self.ledger_path.stat()
            parts.append(('_so', ledger.st_mtime_ns, ledger.st_size))
        return tuple(parts)

    def user_switch(self) -> None:
        self.user_env = [
            _env_word(name) for name in ('NAOTA_ENABLE_USER_PLUGINS', 'NAOTA_ENABLE_VAULT_PLUGINS')
        ]
        effective = next((word for word in self.user_env if word), '')
        self.user_enabled = effective not in _FALSE_WORDS

    def plugin_folders(self) -> None:
        seen = self.seen
        flat = seen.directory(self.root, 'plugins')
        nested = seen.directory(self.root, 'Naota/plugins')
        self.layout = 'Naota/plugins' if flat is None and nested is not None else 'plugins'
        # Both shared folders are listed before any plugin tree is walked.
        bundled_members = seen.directory(self.bundled.parent, self.bundled.name)
        user_members = seen.directory(self.global_dir.parent, self.global_dir.name)
        vault_members = flat if self.layout == 'plugins' else nested
        sources = (
            ('bundled', self.bundled, bundled_members),
            ('user', self.global_dir, user_members),
            ('vault', self.root / self.layout, vault_members),
        )
        self.dirs = {}
        for source, base, members in sources:
            for member in members or []:
                if member['kind'] == 'directory':
                    pdir = base / member['name']
                    seen.walk(base.parent, (Path(base.name) / member['name']).as_posix())
                    if any((pdir / entry).is_file() for entry in _ENTRY_FILES):
                        self.dirs[pdir.name] = (source, pdir)
        state_mtime = self.state_path.stat().st_mtime if self.state_raw is not None else 0
        self.signature = [self.user_enabled, state_mtime, self.pack_signature]

    def locale(self) -> None:
        registry = sys.modules.get('lang_registry')
        if not _is_module(registry):
            _refuse('unsupported_plugin_locale')
        asked = self.host.localefmt._UI_YEU_CAU.get()
        if type(asked) is not str:
            _refuse('unsupported_plugin_locale')
        self.registry = registry
        self.request_language = asked
        self.language = asked or self._settings_language() or registry.MAC_DINH
        if self.language not in registry.LANGS:
            _refuse('unsupported_plugin_locale')

    def _settings_language(self) -> str:
        written = self.settings_ui['ui_lang']
        code = written.strip().lower().replace('_', '-').split('-')[0]
        return code if code in self.registry.LANGS else ''

    def runtime_cache(self) -> None:
        cache = self.host._cache.get(f'{self.root}|True')
        if type(cache) is not dict:
            _short('plugin_runtime_unavailable')
        loader_errors = _snapshot(cache.get('errors') or {})
        if type(loader_errors) is not dict or loader_errors:
            # Loader errors may carry arbitrary exception text or private runtime details.
            _refuse('unsupported_plugin_runtime_errors')
        self.cache = cache

    def _localized(self, manifest, key, fallback):
        if self.language != self.registry.MAC_DINH:
            for code in (self.language, self.registry.DU_PHONG_GIAO_DIEN):
                translated = manifest.get(key + '_' + code)
                if isinstance(translated, str) and translated.strip():
                    return translated.strip()
        return fallback

    def _manifest_of(self, slug, source, pdir):
        for name in _MANIFEST_NAMES:
            candidate = pdir / name
            self.seen.take(pdir, name)
            if candidate.is_file():
                facts = candidate.stat()
                self.signature.append((source, slug, name, facts.st_mtime, facts.st_size))
        manifest_file = pdir / 'plugin.yaml'
        if not manifest_file.is_file():
            manifest_file = pdir / 'plugin.yml'
        text = self.seen.texts.get(str(manifest_file))
        manifest = {} if text is None else _parse_mapping(text, as_yaml=True)
        # The production manifest and state caches can be stale even with equal mtime and size.
        hit = self.host._MANIFEST_CACHE.get(str(manifest_file))
        if hit is not None and (hit.get('manifest') != manifest or hit.get('err')):
            _short('plugin_runtime_stale')
        _check_manifest_types(manifest)
        return manifest

    def describe(self) -> None:
        self.manifests = {}
        self.descriptions = []
        for slug, (source, pdir) in self.dirs.items():
            if not _SLUG_FORM.fullmatch(slug):
                _refuse('unsupported_plugin_slug')
            manifest = self._manifest_of(slug, source, pdir)
            want = _wanted(slug, source, manifest, self.state)
            loaded = want and (self.user_enabled or source == 'bundled')
            self.manifests[slug] = (manifest, source, pdir, loaded)
            mode = manifest.get('min_mode', 'readonly')
            self.descriptions.append(
                {
                    'slug': slug,
                    'name': self._localized(manifest, 'name', manifest.get('name') or slug),
                    'source': source,
                    'description': self._localized(
                        manifest, 'description', manifest.get('description', '')
                    ),
                    'enabled': want,
                    'loaded': loaded,
                    'gated': bool(source in ('user', 'vault') and want and not self.user_enabled),
                    'min_mode': mode if mode in _MODES else 'readonly',
                    'tools': manifest.get('tools') or [],
                    'hooks': manifest.get('hooks') or [],
                    'error': '',
                }
            )

    def check_runtime(self) -> None:
        host = self.host
        if self.cache.get('sig') != tuple(self.signature):
            _short('plugin_runtime_stale')
        remembered = host._STATE_CACHE
        if remembered.get('data') is not None and remembered['data'] != self.state:
            _short('plugin_runtime_stale')
        if set(host._RESERVED_TOOLS) != _HOST_TOOL_NAMES:
            _refuse('unsupported_plugin_reserved_tools')
        plugins = self.cache.get('plugins')
        expected = [slug for slug, entry in self.manifests.items() if entry[3]]
        matches = (
            type(plugins) is list
            and all(type(plugin) is host.LoadedPlugin for plugin in plugins)
            and [plugin.slug for plugin in plugins] == expected
        )
        if not matches:
            _short('plugin_runtime_stale')
        self.loaded_plugins = plugins

    def _callable_record(self, func, pdir) -> dict:
        if not isinstance(func, types.FunctionType):
            _refuse('unsupported_plugin_callable')
        origin = Path(func.__code__.co_filename)
        if not (origin.is_absolute() and origin.is_relative_to(pdir)):
            _refuse('unsupported_plugin_external_callable')
        source = self.seen.take(pdir, origin.relative_to(pdir).as_posix(), required=True)
        if origin not in self.compiled:
            whole = compile(source, str(origin), 'exec', dont_inherit=True)
            self.compiled[origin] = list(_all_code_objects(whole))
        if func.__code__ not in self.compiled[origin]:
            _short('plugin_runtime_code_mismatch')
        captured = [cell.cell_contents for cell in func.__closure__ or ()]
        # A closure over mutable host or runtime state needs a projector of its own.
        if captured:
            _refuse('unsupported_plugin_closure')
        fingerprint = {
            'source_hash': hashlib.sha256(source.encode('utf-8')).hexdigest(),
            'qualname': func.__code__.co_qualname,
            'firstlineno': func.__code__.co_firstlineno,
        }
        return {
            'path': str(origin),
            'qualname': func.__qualname__,
            'code_hash': _hash(fingerprint),
            'defaults': _snapshot(func.__defaults__),
            'kwdefaults': _snapshot(func.__kwdefaults__),
        }

    def _modules_of(self, pdir) -> list:
        found = []
        for module_name, loaded in list(sys.modules.items()):
            file = _module_inside(loaded, pdir)
            if file is not None:
                own = _own_functions(module_name, loaded.__dict__)
                functions = [self._callable_record(func, pdir) for func in own]
                found.append({'name': module_name, 'path': str(file), 'functions': functions})
        return found

    def _goal_visibility_ok(self, plugin, source, pdir, callback) -> bool:
        if source != 'bundled' or plugin.slug != 'naota-goal' or pdir / 'plugin.py' != _GOAL_FILE:
            return False
        audited = self.seen.take(pdir, 'plugin.py', required=True)
        if hashlib.sha256(audited.encode('utf-8')).hexdigest() != _GOAL_SOURCE_HASH:
            return False
        if callback.__name__ != '_visible':
            return False
        module = sys.modules.get(callback.__module__)
        return _is_module(module) and callback.__globals__ is module.__dict__

    def _tool_record(self, tool, plugin, source, pdir) -> dict:
        well_named = (
            type(tool) is dict
            and type(tool.get('name')) is str
            and _TOOL_FORM.fullmatch(tool['name'])
        )
        if not well_named:
            _refuse('unsupported_plugin_tool')
        metadata = _snapshot({k: v for k, v in tool.items() if k not in _CALLBACK_KEYS})
        handler = self._callable_record(tool.get('handler'), pdir)
        checker = None
        if tool.get('check_fn') is not None:
            checker = self._callable_record(tool['check_fn'], pdir)
        callback = tool.get('visible_fn')
        visibility_record = None
        # Production skips duplicate and reserved tools BEFORE asking about visibility.
        hidden = tool['name'] in _HOST_TOOL_NAMES or tool['name'] in self.visible
        if callback is not None and not hidden:
            visibility_record = self._callable_record(callback, pdir)
            if not self._goal_visibility_ok(plugin, source, pdir, callback):
                _refuse('unsupported_plugin_visibility')
            # For an ordinary owner with no agent the verified source answers false, and neither
            # GoalStore, agent_gate nor this callback may be called to learn it.
            hidden = True
        if not hidden:
            self.visible.add(tool['name'])
        return {
            'metadata': metadata,
            'handler': handler,
            'check': checker,
            'visibility': visibility_record,
            'visible': not hidden,
        }

    def runtime_rows(self) -> list:
        rows = []
        for plugin in self.loaded_plugins:
            manifest, source, pdir, _loaded = self.manifests[plugin.slug]
            if not _runtime_matches_manifest(plugin, self.host, manifest, source, pdir, self.root):
                _short('plugin_runtime_source_mismatch')
            modules = self._modules_of(pdir)
            tools = [self._tool_record(tool, plugin, source, pdir) for tool in plugin.tools]
            rows.append(
                {
                    'slug': plugin.slug,
                    'source': source,
                    'directory': str(pdir),
                    'tools': tools,
                    'modules': modules,
                }
            )
        return rows

    def shown_plugins(self) -> list:
        shown = []
        for row in self.descriptions:
            keep = True
            if row['loaded'] and row['tools']:
                row['tools'] = [name for name in row['tools'] if name in self.visible]
                # A loaded plugin whose every tool is hidden is not listed at all.
                keep = bool(row['tools'])
            if keep:
                shown.append(row)
        return shown

    def result(self) -> dict:
        self.check_turn()
        for filename in _WATCHED_SERVER_FILES:
            self.seen.take(Path(__file__).resolve().parent, filename, required=True)
        self.locations()
        self.read_state()
        self.check_packs()
        self.user_switch()
        self.plugin_folders()
        self.locale()
        self.runtime_cache()
        self.describe()
        self.check_runtime()
        runtime = self.runtime_rows()
        answer = {
            'version': 1,
            'root': str(self.root),
            'layout': self.layout,
            'plugins': self.shown_plugins(),
            'visible_tools': sorted(self.visible),
            'runtime': {
                'cache_signature': self.signature,
                'plugins': runtime,
                'user_environment': self.user_env,
                'pack_disabled': self.pack_off,
                'profile': 'ordinary-owner-dashboard-no-agent',
            },
            'locale': {
                'request_lang': self.request_language,
                'settings_ui_lang': self.settings_ui['ui_lang'],
                'resolved': self.language,
            },
            'sources': self.seen.records,
            'directories': self.seen.listings,
        }
        return _snapshot(answer)


class PluginCapabilityProjection:
    """Built from host-owned dependencies only; no client JSON can construct this collector."""

    def __init__(self, *, host, packs_host, redactor):
        for module, name in ((host, 'plugins_host'), (packs_host, 'packs')):
            if not _is_real_host(module, name):
                raise TypeError('actual_plugin_host_required')
        if not (isinstance(host._lock, _HOST_LOCKS) and isinstance(packs_host._lock, _HOST_LOCKS)):
            raise TypeError('actual_plugin_host_lock_required')
        synchronous = callable(redactor) and not inspect.iscoroutinefunction(redactor)
        if not synchronous:
            raise TypeError('synchronous_plugin_redactor_required')
        self.host = host
        self.packs = packs_host
        self.redactor = redactor

    def _consistent_scan(self, root, observed_session, settings_ui) -> dict:
        baseline = self._scan(root, observed_session, settings_ui)
        again = self._scan(root, observed_session, settings_ui)
        if again != baseline:
            _short('plugin_sources_changed')
        if self.redactor(_snapshot(baseline)) != baseline:
            _short('credential_bearing_plugin_projection')
        return baseline

    def capture(self, brain_root: Path, *, observed_session: dict, settings_ui: dict) -> dict:
        try:
            resolved = _root(brain_root)
            if resolved != brain_root:
                _short('plugin_root_changed')
            if not _session_shape_ok(observed_session, resolved):
                _refuse('unsupported_plugin_surface')
            if not _ui_shape_ok(settings_ui):
                _refuse('invalid_plugin_ui_projection')
            # The host lock first, then the packs lock, both held for the two scans.
            with self.host._lock:
                with self.packs._lock:
                    return self._consistent_scan(resolved, observed_session, settings_ui)
        except _UNAVAILABLE as error:
            raise ValueError('insufficient_source: plugin_sources_unavailable') from error

    __call__ = capture

    def _scan(self, root, session, ui):
        return _Scan(self, root, session, ui).result()
