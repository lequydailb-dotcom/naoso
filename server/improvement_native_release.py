"""What an installed release actually contains, and launch admission from an outside review.

Listing files and hashing them never authorizes running anything. The registration the host
reviews lives in its own source file, which is deliberately left out of this fingerprint. Nothing
here runs a CLI, touches an account, builds an SDK client, starts a process, or executes a .pth
file or any package code it finds. Covering the declared files is neither an import sandbox nor a
proof of which sections were loaded first.
"""

from __future__ import annotations

import ast
import base64
import csv
import hashlib
import io
import json
import os
import re
import stat
import sys
import sysconfig
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

_MAX_FILES = 4096
_MAX_BYTES = 64 * 1024 * 1024
_METADATA_CAP = 1024 * 1024
_RECORD_CAP = 16 * 1024 * 1024
_RECORD_ROWS = 32768
_WALK_ENTRIES = 65536
_SOURCE_MODULES = 16384
_TEXT_CAP = 32766
# The reviewed registration. It is never part of the closure it vouches for.
_AUTHORITY = 'improvement_native_qualifications.py'
_AUTHORITY_MODULE = _AUTHORITY[:-3]
# Entry points of the native path; everything they import locally is pulled in after them.
_SEEDS = (
    'improvement_native_release.py',
    'improvement_native_bootstrap.py',
    'improvement_fixed_worker_launch.py',
    'improvement_native_image.py',
    'improvement_native_capture.py',
    'improvement_native_capture_win32.py',
    'improvement_image_channel.py',
    'improvement_private_channel.py',
    'improvement_native_protocol.py',
    'improvement_native_sdk.py',
    'improvement_native_worker.py',
    'improvement_native_profile.py',
    'improvement_native_decisions.py',
    'improvement_native_observation.py',
    'improvement_query_dispatch.py',
    'improvement_read_outcome_broker.py',
    'improvement_read_outcome_proof.py',
)
# Folder names skipped both in the source tree and inside installed distributions.
_OMIT = frozenset(
    (
        '__pycache__',
        '_bundled',
        'tests',
        'test',
        'testing',
        'docs',
        'doc',
        'demos',
        'demo',
        'examples',
        'samples',
    )
)
# The only files of a .dist-info folder that are pinned.
_METADATA = frozenset(('METADATA', 'RECORD', 'WHEEL', 'top_level.txt', 'entry_points.txt'))
# Installed extras outside site-packages that RECORD may list next to `../Scripts`.
_ANCILLARY_DIRS = (
    ('share', 'man'),
    ('share', 'doc'),
    ('share', 'bash-completion', 'completions'),
    ('share', 'fish', 'vendor_completions.d'),
    ('share', 'zsh', 'site-functions'),
)
# Claims this module never makes; stated in every observation so nobody reads them in.
_COVERAGE = {
    'authority': 'unknown',
    'unlisted_import_exclusion': 'unknown',
    'initial_loaded_sections': 'unknown',
    'dynamic_import_closure': 'unknown',
}
_PIN_FIELDS = frozenset(
    (
        'version',
        'provider',
        'engine_id',
        'model',
        'reasoning',
        'cli_path',
        'cli_hash',
        'cli_version',
        'sdk_version',
        'profile_version',
        'profile_hash',
    )
)
_LAUNCH_KINDS = ('trial', 'operation', 'preflight')
_MANIFEST_KINDS = ('guardian', 'trial', 'operation')
# Requirement markers are judged as on the Windows x64 host that runs the native path.
_TARGET_MARKERS = {
    'os_name': 'nt',
    'sys_platform': 'win32',
    'platform_system': 'Windows',
    'platform_machine': 'AMD64',
}


def _fail(reason='invalid'):
    raise ValueError(f'native_release_{reason}')


def _canonical_text(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    )


def _copy(value):
    return json.loads(_canonical_text(value))


def _fingerprint(content):
    return hashlib.sha256(_canonical_text(content).encode('utf-8')).hexdigest()


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _digest(value):
    if type(value) is str and re.fullmatch('[0-9a-f]{64}', value):
        return
    _fail()


def _pin(value):
    keyed = (
        type(value) is dict and all(type(key) is str for key in value) and set(value) == _PIN_FIELDS
    )
    if not keyed:
        _fail()
    if type(value['version']) is not int or value['version'] != 1:
        _fail()
    for key in _PIN_FIELDS:
        if key == 'version':
            continue
        text = value[key]
        if type(text) is not str or not text or '\x00' in text or len(text) > _TEXT_CAP:
            _fail()
    _digest(value['cli_hash'])
    _digest(value['profile_hash'])
    from improvement_native_bootstrap import _absolute

    _absolute(value['cli_path'])
    supported = (
        value['provider'] == 'anthropic-cli'
        and value['engine_id'] == 'claude-sdk'
        and value['reasoning'] in ('low', 'medium', 'high', 'xhigh', 'max')
    )
    if not supported:
        _fail()
    return _copy(value)


def _identity(info):
    # On Windows, Python 3.12 reports ctime differently through stat and fstat, so ctime is only
    # ever compared between two results of the same call, never used as identity across them.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _directory(path):
    from improvement_blobs import check_ancestry

    resolved = Path(path).absolute()
    check_ancestry(resolved)
    if not resolved.is_dir():
        _fail('directory_unavailable')
    return resolved


def _read(path, maximum=_MAX_BYTES):
    """Bytes of a regular file, refusing any sign that it changed while being read."""
    from improvement_blobs import check_ancestry

    check_ancestry(path)
    listed = path.lstat()
    if not stat.S_ISREG(listed.st_mode) or listed.st_size > maximum:
        _fail('file_unavailable')
    with path.open('rb') as handle:
        opened = os.fstat(handle.fileno())
        if _identity(opened) != _identity(listed):
            _fail('file_changed')
        raw = handle.read(maximum + 1)
        drained = os.fstat(handle.fileno())
        steady = (
            len(raw) <= maximum
            and _identity(drained) == _identity(opened)
            and drained.st_ctime_ns == opened.st_ctime_ns
        )
        if not steady:
            _fail('file_changed')
    check_ancestry(path)
    relisted = path.lstat()
    if _identity(relisted) != _identity(listed) or relisted.st_ctime_ns != listed.st_ctime_ns:
        _fail('file_changed')
    return raw


def _bad_segment(part):
    return part in ('', '.', '..') or part.endswith((' ', '.'))


def _relative(name):
    acceptable = (
        type(name) is str
        and name
        and len(name) <= 1000
        and '\\' not in name
        and ':' not in name
        and not name.startswith('/')
        and not any(_bad_segment(part) for part in name.split('/'))
    )
    if not acceptable:
        _fail('path')
    return name


def _module_name(relative):
    stem = relative[: -len('/__init__.py')] if relative.endswith('/__init__.py') else relative[:-3]
    return stem.replace('/', '.')


def _from_import_prefix(node, package):
    """Dotted module a `from ... import` names, with relative levels resolved against `package`."""
    if not node.level:
        return node.module or ''
    if node.level > len(package):
        _fail('relative_import')
    parent = package[: len(package) - node.level + 1]
    if node.module:
        parent = [*parent, node.module]
    return '.'.join(parent)


def _dynamic_import_name(node):
    """The constant module name of `__import__('x')` or `importlib.import_module('x')`, if any."""
    if not node.args or not isinstance(node.args[0], ast.Constant):
        return None
    callee = node.func
    plain = isinstance(callee, ast.Name) and callee.id == '__import__'
    dotted = isinstance(callee, ast.Attribute) and callee.attr == 'import_module'
    if not (plain or dotted):
        return None
    name = node.args[0].value
    if type(name) is str and name and not name.startswith('.'):
        return name
    return None


def _imports(raw, relative):
    """Every module name the source imports, read from its syntax tree; nothing is executed."""
    try:
        tree = ast.parse(raw, filename=relative)
    except (SyntaxError, ValueError, RecursionError):
        _fail('source_syntax')
    package = relative.split('/')[:-1]
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = _from_import_prefix(node, package)
            if not prefix:
                continue
            found.add(prefix)
            found.update(f'{prefix}.{alias.name}' for alias in node.names if alias.name != '*')
        elif isinstance(node, ast.Call):
            name = _dynamic_import_name(node)
            if name is not None:
                found.add(name)
    return found


def _normalize(name):
    return re.sub('[-_.]+', '-', name).lower()


def _outside_site_packages(name, parts):
    """True for a RECORD row that installs a command or manual outside site-packages.

    Those are not imports and are never followed; their bytes stay pinned through RECORD. Any
    other row that climbs out with `..` is left for `_relative` to refuse.
    """
    ups = 0
    while ups < len(parts) and parts[ups] == '..':
        ups += 1
    if not ups or ups >= len(parts):
        return False
    tail = parts[ups:]
    if tail[0] == 'Scripts' and '..' not in tail:
        return True
    if tuple(name.split('/')) != parts or '..' in tail:
        return False
    if any(len(tail) > len(prefix) and tail[: len(prefix)] == prefix for prefix in _ANCILLARY_DIRS):
        _relative('/'.join(tail))
        return True
    return False


def _record_path(name):
    """The RECORD row's path when it is pinned and followed, else None."""
    parts = PurePosixPath(name).parts
    if parts and parts[0] == '..' and _outside_site_packages(name, parts):
        return None
    _relative(name)
    skipped = (
        any(part in _OMIT for part in parts)
        or name.endswith(('.pyc', '.pyo', '.exe'))
        or any(part.endswith('.data') for part in parts)
    )
    if skipped:
        return None
    if parts[0].endswith('.dist-info') and (len(parts) != 2 or parts[1] not in _METADATA):
        return None
    return name


def _note_top_modules(modules, relative, distribution):
    """Record which importable top-level names `relative` provides for `distribution`."""
    parts = relative.split('/')
    if parts[0].endswith('.dist-info'):
        return
    top = parts[0].split('.')[0]
    if top.isidentifier():
        modules.setdefault(top, set()).add(distribution)
    # pywin32 puts its modules in win32/ and win32/lib/, imported by their bare names.
    if len(parts) > 1 and parts[0] == 'win32' and (len(parts) == 2 or parts[1] == 'lib'):
        top = parts[-1].split('.')[0]
        if top.isidentifier():
            modules.setdefault(top, set()).add(distribution)


def _record_rows(record, distribution, modules):
    rows = []
    seen = set()
    try:
        text = record.decode('utf-8')
        for index, row in enumerate(csv.reader(io.StringIO(text))):
            if index >= _RECORD_ROWS or len(row) != 3:
                _fail('record')
            relative = _record_path(row[0])
            if relative is None:
                continue
            folded = relative.casefold()
            if folded in seen:
                _fail('record_collision')
            seen.add(folded)
            rows.append((relative, row[1], row[2]))
            _note_top_modules(modules, relative, distribution)
    except (UnicodeError, csv.Error):
        _fail('record')
    return rows


def _catalog(packages):
    """Installed distributions by normalized name, and the distributions behind each module."""
    catalog = {}
    modules = {}
    folders = sorted(packages.glob('*.dist-info'), key=lambda path: path.name.casefold())
    if len(folders) > _MAX_FILES:
        _fail('distribution_limit')
    for folder in folders:
        _directory(folder)
        metadata_raw = _read(folder / 'METADATA', _METADATA_CAP)
        metadata = BytesParser().parsebytes(metadata_raw)
        single = (
            len(metadata.get_all('Name', [])) == 1 and len(metadata.get_all('Version', [])) == 1
        )
        if not single:
            _fail('metadata')
        name = _normalize(metadata['Name'])
        if name in catalog:
            _fail('distribution_collision')
        record = _read(folder / 'RECORD', _RECORD_CAP)
        rows = _record_rows(record, name, modules)
        listed = {row[0] for row in rows}
        record_name = folder.name + '/RECORD'
        if folder.name + '/METADATA' not in listed or record_name not in listed:
            _fail('metadata_unrecorded')
        catalog[name] = (metadata, rows, record_name, _sha256(record), _sha256(metadata_raw))
    return catalog, modules


def _source_modules(source):
    """Every .py file under `source` (omitted folders skipped) by dotted module name."""
    from improvement_blobs import check_ancestry

    by_module = {}
    by_folded = {}
    visited = 0
    for folder, children, files in os.walk(source, followlinks=False):
        here = Path(folder)
        check_ancestry(here)
        visited += 1 + len(children) + len(files)
        if visited > _WALK_ENTRIES:
            _fail('source_catalog_limit')
        children[:] = sorted(child for child in children if child not in _OMIT)
        for child in children:
            check_ancestry(here / child)
        for file_name in sorted(files):
            if not file_name.endswith('.py'):
                continue
            relative = _relative((here / file_name).relative_to(source).as_posix())
            if relative == _AUTHORITY:
                continue
            if len(by_module) >= _SOURCE_MODULES:
                _fail('source_catalog_limit')
            if relative.casefold() in by_folded:
                _fail('source_collision')
            by_folded[relative.casefold()] = relative
            module = _module_name(relative)
            if module in by_module:
                _fail('module_collision')
            by_module[module] = relative
    return by_module


def _source_closure(source, seeds, by_module):
    """Hashes of the seeds and every local file they import, plus external top-level names."""
    if type(seeds) is not tuple or any(type(name) is not str for name in seeds):
        _fail('seeds')
    if len({name.casefold() for name in seeds}) != len(seeds):
        _fail('source_collision')
    queue = set(seeds) - {_AUTHORITY}
    hashes = {}
    external = set()
    while queue:
        relative = min(queue)
        queue.discard(relative)
        _relative(relative)
        if relative in hashes:
            continue
        raw = _read(source / relative)
        hashes[relative] = _sha256(raw)
        if len(hashes) > _MAX_FILES:
            _fail('file_limit')
        for name in _imports(raw, relative):
            pieces = name.split('.')
            if pieces[0] == _AUTHORITY_MODULE:
                continue
            prefixes = ('.'.join(pieces[:end]) for end in range(1, len(pieces) + 1))
            local = [by_module[prefix] for prefix in prefixes if prefix in by_module]
            if local:
                queue.update(local)
            elif (
                pieces[0] not in sys.stdlib_module_names
                and pieces[0] not in sys.builtin_module_names
            ):
                external.add(pieces[0])
    return hashes, external


def _distribution_closure(catalog, modules, external):
    """Distribution name to the extras requested of it, following Requires-Dist for Windows."""
    queue = {'claude-agent-sdk': set(), 'pywin32': set()}
    for module in external:
        if module not in modules:
            _fail('dependency_missing')
        for distribution in modules[module]:
            queue.setdefault(distribution, set())
    from packaging.requirements import Requirement, InvalidRequirement
    from packaging.markers import default_environment

    markers = default_environment()
    markers.update(_TARGET_MARKERS)
    chosen = {}
    while queue:
        name = min(queue)
        requested = queue.pop(name)
        if name not in catalog:
            _fail('dependency_missing')
        earlier = chosen.get(name)
        if earlier is not None and requested <= earlier:
            continue
        extras = requested | (earlier or set())
        chosen[name] = extras
        for line in catalog[name][0].get_all('Requires-Dist', []):
            try:
                requirement = Requirement(line)
            except InvalidRequirement:
                _fail('requirement')
            if requirement.url is not None:
                _fail('requirement_url')
            if requirement.marker:
                applies = any(
                    requirement.marker.evaluate({**markers, 'extra': extra})
                    for extra in {''} | extras
                )
                if not applies:
                    continue
            dependency = _normalize(requirement.name)
            if dependency not in catalog:
                _fail('dependency_missing')
            installed = catalog[dependency][0]['Version']
            if requirement.specifier and not requirement.specifier.contains(
                installed, prereleases=True
            ):
                _fail('dependency_version')
            queue.setdefault(dependency, set()).update(requirement.extras)
    return chosen


def _record_hash(digest):
    """RECORD's spelling of a sha256: urlsafe base64 without padding."""
    encoded = base64.urlsafe_b64encode(bytes.fromhex(digest)).decode('ascii')
    return 'sha256=' + encoded.rstrip('=')


def _installed_files(packages, catalog, chosen, source_count):
    """Hash every pinned file of the chosen distributions and check it against RECORD."""
    pinned = {}
    seen = set()
    for name in sorted(chosen):
        _metadata, rows, record_name, record_hash, metadata_hash = catalog[name]
        metadata_name = record_name.rsplit('/', 1)[0] + '/METADATA'
        for relative, recorded, size in rows:
            if relative.casefold() in seen:
                _fail('import_collision')
            if source_count + len(pinned) >= _MAX_FILES:
                _fail('file_limit')
            raw = _read(packages.joinpath(*relative.split('/')))
            digest = _sha256(raw)
            if relative == metadata_name and digest != metadata_hash:
                _fail('metadata_changed')
            if relative == record_name:
                # RECORD cannot hash itself; it was hashed when the catalog read it.
                if recorded or size:
                    _fail('record_self_hash')
                if digest != record_hash:
                    _fail('record_changed')
            elif recorded != _record_hash(digest) or size != str(len(raw)):
                _fail('installed_file_changed')
            pinned[relative] = digest
            seen.add(relative.casefold())
    return pinned


def _inventory(source, packages, seeds, *, sdk_version=None):
    """Private inventory step; a fixture calling it gains no launch authority."""
    source = _directory(source)
    packages = _directory(packages)
    by_module = _source_modules(source)
    sources, external = _source_closure(source, seeds, by_module)
    catalog, modules = _catalog(packages)
    if sdk_version is not None:
        sdk = catalog.get('claude-agent-sdk')
        if sdk is None or sdk[0]['Version'] != sdk_version:
            _fail('sdk_changed')
    chosen = _distribution_closure(catalog, modules, external)
    imports = _installed_files(packages, catalog, chosen, len(sources))
    return dict(sorted(sources.items())), dict(sorted(imports.items()))


def _runtime_pins():
    if os.name != 'nt':
        raise OSError('native_release_windows_required')
    from improvement_native_bootstrap import _runtime_paths, _same_path
    from improvement_native_image import ImageReadGuard
    import msvcrt

    paths = _runtime_paths()
    base_executable = getattr(sys, '_base_executable', sys.executable)
    if not _same_path(paths['executable'], base_executable):
        _fail('base_executable_mismatch')
    pins = {}
    for name, value in paths.items():
        path = Path(value)
        digest = _sha256(_read(path))
        with ImageReadGuard(path, digest) as guard, path.open('rb') as handle:
            compared = guard.compare_file_handle(msvcrt.get_osfhandle(handle.fileno()))
            if compared['matches'] is not True:
                _fail('runtime_changed')
            actual = compared['actual']
            pins[name] = {
                'path': str(path),
                'sha256': actual['sha256'],
                'volume_serial_64': actual['volume_serial_64'],
                'file_id_128': actual['file_id_128'],
            }
    if set(pins) != {'executable', 'dll'}:
        _fail('runtime')
    return pins


def observe_release(pin, *, source_root=None, site_packages=None):
    """Read one candidate release. Overriding the roots only changes what is observed."""
    pin = _pin(pin)
    from improvement_claude import PROFILE_SOURCES
    from improvement_native_bootstrap import validate_bootstrap_manifest

    source = _directory(Path(__file__).parent if source_root is None else source_root)
    purelib = sysconfig.get_path('purelib') if site_packages is None else site_packages
    packages = _directory(purelib)
    seeds = tuple(sorted((set(PROFILE_SOURCES) | set(_SEEDS)) - {_AUTHORITY}))
    sources, imports = _inventory(source, packages, seeds, sdk_version=pin['sdk_version'])
    profile_files = {name: sources[name] for name in PROFILE_SOURCES if name != _AUTHORITY}
    if _fingerprint(profile_files) != pin['profile_hash']:
        _fail('profile_changed')
    runtime = _runtime_pins()
    content = {
        'version': 1,
        'runtime': {name: pinned['sha256'] for name, pinned in runtime.items()},
        'source': sources,
        'imports': imports,
    }
    manifests = {}
    for kind in _MANIFEST_KINDS:
        manifests[kind] = validate_bootstrap_manifest(
            {
                'version': 1,
                'entrypoint': kind,
                'runtime': runtime,
                'source': {'root': str(source), 'files': sources},
                'imports': {'site_packages': str(packages), 'files': imports},
            }
        )
    observation = {
        'version': 1,
        'fingerprint': _fingerprint(content),
        'content': content,
        'manifests': manifests,
        'coverage': _COVERAGE,
    }
    return _copy(observation)


def qualified_launch(pin, *, kind, scratch):
    """Admit a launch only when an outside reviewed registration matches these exact pins."""
    pin = _pin(pin)
    from improvement_native_bootstrap import _absolute
    from improvement_fixed_worker_launch import _policy
    from improvement_native_qualifications import REVIEWED_RELEASES

    if type(kind) is not str or kind not in _LAUNCH_KINDS:
        _fail()
    _absolute(scratch)
    release_key = (
        sys.platform,
        pin['cli_version'],
        pin['cli_hash'],
        pin['sdk_version'],
        pin['profile_version'],
        pin['profile_hash'],
    )
    reviewed = {
        key: evidence
        for key, evidence in REVIEWED_RELEASES.items()
        if type(key) is tuple and len(key) == 7 and key[:6] == release_key
    }
    if not reviewed:
        raise PermissionError('native_release_unqualified')
    for key, evidence in reviewed.items():
        _digest(key[-1])
        _digest(evidence)
    observed = observe_release(pin)
    evidence = reviewed.get((*release_key, observed['fingerprint']))
    if evidence is None:
        raise PermissionError('native_release_unqualified')
    manifests = observed['manifests']
    bootstrap = manifests['trial'] if kind == 'preflight' else manifests[kind]
    admission = {
        'guardian_manifest': manifests['guardian'],
        'policy': _policy({'version': 1, 'bootstrap': bootstrap, 'scratch': scratch}),
        'image_policy': {'version': 1, 'path': pin['cli_path'], 'sha256': pin['cli_hash']},
        'release_fingerprint': observed['fingerprint'],
        'qualification_hash': evidence,
    }
    return _copy(admission)
