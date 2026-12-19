"""Fixed bootstrap for the Windows improvement worker.

Checking the declared files is NOT an import sandbox. Before launch the host itself has to
authenticate these bootstrap bytes together with the full qualified manifest (source, runtime and
import files); a file hashing itself proves nothing, and the path of a loaded module or the file
on disk today says nothing about the sections that were mapped at start.
Importing this module loads no SDK, account, model input or business code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import sys
import types
from pathlib import Path, PureWindowsPath

_SELF_FILE = 'improvement_native_bootstrap.py'
_IMAGE_FILE = 'improvement_native_image.py'
_ENTRY_FILES = {
    'trial': 'improvement_worker.py',
    'operation': 'improvement_operation_worker.py',
    'guardian': 'improvement_native_lifetime.py',
}
_FRAME_LIMIT = 1 << 20
_FILE_LIMIT = 4096
_SOURCE_LIMIT = 8 << 20
_WIN_PATH_UNITS = 32766
_HEX64 = re.compile(r'[0-9a-f]{64}')
_HEX32 = re.compile(r'[0-9a-f]{32}')
_DRIVE = re.compile(r'[A-Za-z]:')
_BAD_TAIL = (' ', '.')
_PIN_KEYS = {'path', 'sha256', 'volume_serial_64', 'file_id_128'}
_IDENTITY_KEYS = ('sha256', 'volume_serial_64', 'file_id_128')
# Owners whose cleanup failed stay referenced here so their handles live until a retry.
_kept_owners = []


def _refuse():
    raise ValueError('invalid_native_bootstrap')


def _require(condition):
    if not condition:
        _refuse()


def _check_text(value):
    """A non-empty str without NUL that fits a Windows wide-string path."""
    _require(type(value) is str and value and '\x00' not in value)
    try:
        units = len(value.encode('utf-16-le')) // 2
    except UnicodeEncodeError:
        _refuse()
    _require(units <= _WIN_PATH_UNITS)


def _check_sha256(value):
    _require(type(value) is str and _HEX64.fullmatch(value) is not None)


def _check_keys(value, fields):
    _require(type(value) is dict)
    _require(all(type(key) is str for key in value) and set(value) == fields)


def _dotted(part):
    """'.' or '..', or a name Windows would silently trim (trailing space or dot)."""
    return part in ('.', '..') or part.endswith(_BAD_TAIL)


def _absolute(value):
    _check_text(value)
    pure = PureWindowsPath(value)
    _require(pure.is_absolute() and _DRIVE.fullmatch(pure.drive) is not None)
    segments = value.replace('\\', '/').split('/')[1:]
    _require(not any(_dotted(segment) for segment in segments))


def _relative_name_ok(name):
    if len(name) > 1000 or name.startswith('/'):
        return False
    if '\\' in name or ':' in name:
        return False
    return all(segment and not _dotted(segment) for segment in name.split('/'))


def _check_file_map(value):
    """A {relative/posix/name: sha256} map without case-insensitive duplicates."""
    _require(type(value) is dict and len(value) <= _FILE_LIMIT)
    seen = set()
    for name, digest in value.items():
        _check_text(name)
        key = name.casefold()
        _require(_relative_name_ok(name) and key not in seen)
        seen.add(key)
        _check_sha256(digest)


def _canonical(value):
    text = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    )
    return text.encode('utf-8')


def _check_runtime_pin(pin):
    _check_keys(pin, _PIN_KEYS)
    _absolute(pin['path'])
    _check_sha256(pin['sha256'])
    serial = pin['volume_serial_64']
    _require(type(serial) is int and 0 < serial < 2**64)
    file_id = pin['file_id_128']
    _require(type(file_id) is str and _HEX32.fullmatch(file_id) is not None)


def validate_bootstrap_manifest(manifest):
    """Check the declared pins and return a deep copy.

    Qualifying and authenticating the manifest is the host's job, not this function's.
    """
    _check_keys(manifest, {'version', 'entrypoint', 'runtime', 'source', 'imports'})
    version, entry = manifest['version'], manifest['entrypoint']
    _require(type(version) is int and version == 1)
    _require(type(entry) is str and entry in _ENTRY_FILES)
    runtime = manifest['runtime']
    _check_keys(runtime, {'executable', 'dll'})
    for pin in runtime.values():
        _check_runtime_pin(pin)
    source, imports = manifest['source'], manifest['imports']
    _check_keys(source, {'root', 'files'})
    _check_keys(imports, {'site_packages', 'files'})
    _absolute(source['root'])
    _absolute(imports['site_packages'])
    _check_file_map(source['files'])
    _check_file_map(imports['files'])
    needed = {_SELF_FILE, _IMAGE_FILE, _ENTRY_FILES[entry]}
    _require(needed <= set(source['files']))
    _require(len(source['files']) + len(imports['files']) <= _FILE_LIMIT)
    encoded = _canonical(manifest)
    _require(len(encoded) <= _FRAME_LIMIT)
    return json.loads(encoded)


def encode_bootstrap_frame(manifest) -> bytes:
    """One canonical manifest preceded by its length as a 4-byte big-endian unsigned int."""
    body = _canonical(validate_bootstrap_manifest(manifest))
    return struct.pack('>I', len(body)) + body


def _read_exactly(fd, count):
    """Read exactly count bytes with os.read, so nothing past this frame is consumed."""
    chunks = bytearray()
    while len(chunks) < count:
        piece = os.read(fd, count - len(chunks))
        if not piece:
            raise ValueError('native_bootstrap_frame_incomplete')
        chunks += piece
    return bytes(chunks)


def _unique_keys(pairs):
    """object_pairs_hook that refuses a key appearing twice in one JSON object."""
    merged = {}
    for key, item in pairs:
        _require(key not in merged)
        merged[key] = item
    return merged


def _no_constants(_name):
    """parse_constant hook: NaN and Infinity are never valid here."""
    _refuse()


def read_bootstrap_frame(fd=0):
    """Read exactly one frame from fd, leaving the worker packet that follows untouched."""
    _require(type(fd) is int and fd >= 0)
    (length,) = struct.unpack('>I', _read_exactly(fd, 4))
    _require(0 < length <= _FRAME_LIMIT)
    try:
        body = _read_exactly(fd, length)
        parsed = json.loads(body, object_pairs_hook=_unique_keys, parse_constant=_no_constants)
        return validate_bootstrap_manifest(parsed)
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError('invalid_native_bootstrap') from None


def _require_isolated():
    flags = sys.flags
    isolated = flags.isolated == 1 and flags.no_site == 1
    if not isolated or not sys.dont_write_bytecode or 'site' in sys.modules:
        raise ValueError('native_bootstrap_isolation_required')


def _runtime_paths():
    """Real paths of the running executable and the Python DLL, read in-process via Win32."""
    if os.name != 'nt':
        raise OSError('native_bootstrap_windows_required')
    import ctypes
    from ctypes import wintypes

    python_dll = getattr(sys, 'dllhandle', None)
    if type(python_dll) is not int or python_dll <= 0:
        raise ValueError('native_bootstrap_python_dll_unavailable')
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    module_file_name = kernel32.GetModuleFileNameW
    module_file_name.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    module_file_name.restype = wintypes.DWORD
    found = {}
    for label, module in (('executable', None), ('dll', python_dll)):
        buf = ctypes.create_unicode_buffer(32768)
        written = module_file_name(module, buf, len(buf))
        if written <= 0 or written >= len(buf):
            raise OSError('native_bootstrap_module_path_unavailable')
        found[label] = buf.value
    return found


def _same_path(left, right):
    def canonical(item):
        return os.path.normcase(os.path.normpath(str(item)))

    return canonical(left) == canonical(right)


def _verified_bytes(path, digest):
    """File bytes, refused when empty, larger than the cap, or not matching digest."""
    with open(path, 'rb') as handle:
        content = handle.read(_SOURCE_LIMIT + 1)
    intact = 0 < len(content) <= _SOURCE_LIMIT
    if not intact or hashlib.sha256(content).hexdigest() != digest:
        raise ValueError('native_bootstrap_source_changed')
    return content


def _load_guard_type(root, files):
    """Execute the verified image module in a fresh namespace and return its guard class."""
    image_path = root / _IMAGE_FILE
    code = _verified_bytes(image_path, files[_IMAGE_FILE])
    image = types.ModuleType('_naota_verified_bootstrap_image')
    image.__file__ = str(image_path)
    exec(compile(code, str(image_path), 'exec'), image.__dict__)
    return image.ImageReadGuard


def _keep_for_retry(owner, error):
    if all(kept is not owner for kept in _kept_owners):
        _kept_owners.append(owner)
    error.owner = owner


class BootstrapOwner:
    """Holds the declared-file guards, the DLL search entry and the verified fixed target.

    prepare, run_target and close are called synchronously inside one isolated Windows
    worker. The manifest is copied on construction. Files are checked only through the public
    ImageReadGuard methods, never a private handle. snapshot() states plainly that excluding
    unlisted imports, the initially loaded sections and host authentication are NOT proven.
    When close fails, the remaining resources, the owner and error.owner are kept for a retry.
    """

    def __init__(self, manifest):
        self._manifest = validate_bootstrap_manifest(manifest)
        self._resources = []
        self._guards = []
        self._path_before = None
        self._target_path = None
        self._target_bytes = None
        self._prepared = False
        self._closing = False
        self._closed = False
        self._target_started = False

    def _usable(self):
        return self._prepared and not (self._closing or self._closed)

    def _add_guard(self, kind, path, digest):
        try:
            made = kind(path, digest)
        except BaseException as error:
            # A guard that failed half way may still hold a handle that close() must release.
            leftover = getattr(error, 'guard', None)
            if leftover is not None:
                self._resources.append(leftover)
            raise
        self._resources.append(made)
        self._guards.append(made)
        return made

    def _check_runtime(self, runtime):
        live = _runtime_paths()
        expected_exe = runtime['executable']['path']
        base_exe = getattr(sys, '_base_executable', sys.executable)
        exe_ok = _same_path(sys.executable, expected_exe) and _same_path(base_exe, expected_exe)
        if not exe_ok or any(
            not _same_path(live[label], pin['path']) for label, pin in runtime.items()
        ):
            raise ValueError('native_bootstrap_runtime_path_mismatch')

    def _pin_runtime_files(self, guard_type, runtime):
        import msvcrt

        for pin in runtime.values():
            guard = self._add_guard(guard_type, Path(pin['path']), pin['sha256'])
            handle = open(pin['path'], 'rb')
            self._resources.append(handle)
            verdict = guard.compare_file_handle(msvcrt.get_osfhandle(handle.fileno()))
            actual = verdict['actual']
            same = verdict['matches'] is True and all(
                actual[key] == pin[key] for key in _IDENTITY_KEYS
            )
            if not same:
                raise ValueError('native_bootstrap_runtime_identity_mismatch')

    def _guard_tree(self, guard_type, base, listing):
        for name, digest in listing.items():
            self._add_guard(guard_type, base.joinpath(*name.split('/')), digest)

    def _set_import_path(self, root, packages):
        search = [root, packages, packages / 'win32', packages / 'win32' / 'lib']
        dll_dir = packages / 'pywin32_system32'
        if not all(folder.is_dir() for folder in (*search, dll_dir)):
            raise ValueError('native_bootstrap_import_directory_unavailable')
        dll_entry = os.add_dll_directory(str(dll_dir))
        self._resources.append(dll_entry)
        self._path_before = sys.path.copy()
        front = [str(folder) for folder in search]
        rest = [entry for entry in sys.path if all(not _same_path(entry, f) for f in front)]
        sys.path[:] = front + rest

    def _prepare_steps(self):
        _require_isolated()
        runtime = self._manifest['runtime']
        self._check_runtime(runtime)
        here = Path(__file__)
        root = here.resolve().parent
        here_ok = here.name == _SELF_FILE
        if not here_ok or not _same_path(root, self._manifest['source']['root']):
            raise ValueError('native_bootstrap_source_root_mismatch')
        sources = self._manifest['source']['files']
        guard_type = _load_guard_type(root, sources)
        self._pin_runtime_files(guard_type, runtime)
        self._guard_tree(guard_type, root, sources)
        packages = Path(self._manifest['imports']['site_packages'])
        self._guard_tree(guard_type, packages, self._manifest['imports']['files'])
        self._target_path = root / _ENTRY_FILES[self._manifest['entrypoint']]
        self._target_bytes = _verified_bytes(self._target_path, sources[self._target_path.name])
        self._set_import_path(root, packages)

    def prepare(self):
        if self._prepared or self._closing or self._closed:
            raise ValueError('native_bootstrap_owner_unavailable')
        if os.name != 'nt':
            raise OSError('native_bootstrap_windows_required')
        try:
            self._prepare_steps()
            self._prepared = True
            return self.snapshot()
        except BaseException as error:
            self._close_after(error)
            raise

    def _close_after(self, error):
        """Clean up after a failed prepare; a cleanup failure is raised, chained to error."""
        try:
            self.close()
        except BaseException as cleanup_error:
            raise cleanup_error from error

    def snapshot(self):
        if not self._usable():
            raise ValueError('native_bootstrap_owner_unavailable')
        for checker in self._guards:
            checker.snapshot()
        coverage = {
            'declared_pins': 'verified',
            'unlisted_import_exclusion': 'unknown',
            'initial_loaded_sections': 'unknown',
            'host_manifest_authentication': 'external_required',
        }
        digest = hashlib.sha256(_canonical(self._manifest)).hexdigest()
        return {
            'version': 1,
            'entrypoint': self._manifest['entrypoint'],
            'manifest_hash': digest,
            'declared_files': len(self._guards),
            'site_processing': False,
            'coverage': coverage,
        }

    def run_target(self):
        self.snapshot()
        if self._target_started:
            raise ValueError('native_bootstrap_target_already_run')
        self._target_started = True
        target = str(self._target_path)
        argv_before = list(sys.argv)
        sys.argv[:] = [target]
        main_globals = {'__name__': '__main__', '__file__': target}
        main_globals.update(dict.fromkeys(('__package__', '__spec__', '__cached__', '__loader__')))
        try:
            exec(compile(self._target_bytes, target, 'exec'), main_globals)
        except SystemExit as stop:
            if stop.code is None:
                return 0
            return stop.code if type(stop.code) is int else 1
        finally:
            sys.argv[:] = argv_before
        return 0

    def _release_resources(self):
        # Newest first, and each one leaves the list only once it closed, so a retry resumes.
        pending = self._resources
        while pending:
            pending[-1].close()
            del pending[-1]

    def close(self):
        self._closing = True
        try:
            self._release_resources()
        except BaseException as failure:
            _keep_for_retry(self, failure)
            raise
        restore, self._path_before = self._path_before, None
        if restore is not None:
            sys.path[:] = restore
        self._closed = True
        _kept_owners[:] = [kept for kept in _kept_owners if kept is not self]


def _close_keeping(owner, cause=None):
    """Close owner; on failure keep it referenced and chain the error to cause (if any)."""
    try:
        owner.close()
    except BaseException as failure:
        _keep_for_retry(owner, failure)
        if cause is None:
            raise
        raise failure from cause


def bootstrap_main():
    """Read one pin frame, run the one fixed target, keep owners whose cleanup failed."""
    if len(sys.argv) != 1:
        raise ValueError('native_bootstrap_arguments_forbidden')
    owner = BootstrapOwner(read_bootstrap_frame())
    try:
        owner.prepare()
        exit_code = owner.run_target()
    except BaseException as error:
        _close_keeping(owner, error)
        raise
    _close_keeping(owner)
    return exit_code


if __name__ == '__main__':
    raise SystemExit(bootstrap_main())
