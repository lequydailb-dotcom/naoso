"""Contracts of the fixed native bootstrap.

No SDK client is created, no native child is started and no account is probed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if importlib.util.find_spec('improvement_native_bootstrap'):
    import improvement_native_bootstrap as BOOT
else:
    BOOT = None


# Each fixed entrypoint name and the one worker script it is allowed to start.
TARGETS = {
    'trial': 'improvement_worker.py',
    'operation': 'improvement_operation_worker.py',
    'guardian': 'improvement_native_lifetime.py',
}
MAX_FRAME = 1024 * 1024
SECTIONS = ('runtime', 'source', 'imports')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    text = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    )
    return text.encode('utf-8')


def framed(body):
    return struct.pack('>I', len(body)) + body


def manifest(entrypoint='trial'):
    executable_pin = {
        'path': r'C:\Python312\python.exe',
        'sha256': 'a' * 64,
        'volume_serial_64': 17,
        'file_id_128': 'b' * 32,
    }
    dll_pin = {**executable_pin, 'path': r'C:\Python312\python312.dll'}
    source_files = {
        'improvement_native_bootstrap.py': 'c' * 64,
        'improvement_native_image.py': 'd' * 64,
        TARGETS[entrypoint]: 'e' * 64,
    }
    return {
        'version': 1,
        'entrypoint': entrypoint,
        'runtime': {'executable': executable_pin, 'dll': dll_pin},
        'source': {'root': r'D:\Trusted Source\server', 'files': source_files},
        'imports': {
            'site_packages': r'D:\Trusted Venv\Lib\site-packages',
            'files': {'owned/package.py': 'f' * 64},
        },
    }


def edited_manifest(edit):
    """A fresh manifest after ``edit`` has changed it in place."""
    document = manifest()
    edit(document)
    return document


def set_root_path(document, section, path):
    """Point the path-bearing field of one manifest section at ``path``."""
    if section == 'runtime':
        document['runtime']['executable']['path'] = path
    elif section == 'source':
        document['source']['root'] = path
    else:
        document['imports']['site_packages'] = path


class BootstrapContractTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(BOOT, 'The fixed isolated bootstrap is not implemented')

    def pipe(self, data):
        """A read end of an OS pipe already holding ``data``, writer closed."""
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, data)
        finally:
            os.close(write_fd)
        self.addCleanup(os.close, read_fd)
        return read_fd

    def assert_manifest_refused(self, candidates):
        for candidate in candidates:
            with self.subTest(value=candidate), self.assertRaises(ValueError):
                BOOT.validate_bootstrap_manifest(candidate)

    def test_three_fixed_entrypoints_and_canonical_defensive_manifest(self):
        for entrypoint, target_script in TARGETS.items():
            original = manifest(entrypoint)
            validated = BOOT.validate_bootstrap_manifest(original)
            self.assertEqual(validated, original)
            # The validated result is a copy: clearing it leaves the caller's data alone.
            validated['source']['files'].clear()
            self.assertIn(target_script, original['source']['files'])
            frame = BOOT.encode_bootstrap_frame(original)
            body = canonical(original)
            self.assertEqual(frame[:4], struct.pack('>I', len(body)))
            self.assertEqual(frame[4:], body)

    def test_one_frame_preserves_exact_following_worker_packet_even_with_fragmented_reads(self):
        expected = manifest()
        worker_packet = b'{"version":1,"private_worker_packet":"caf\xc3\xa9\\u0000"}\n'
        read_fd = self.pipe(BOOT.encode_bootstrap_frame(expected) + worker_packet)
        real_read = os.read

        def read_three_bytes_at_most(fd, size):
            return real_read(fd, min(size, 3))

        with patch.object(BOOT.os, 'read', side_effect=read_three_bytes_at_most):
            self.assertEqual(BOOT.read_bootstrap_frame(read_fd), expected)
        # The bootstrap reads exactly one frame and leaves the worker's bytes untouched.
        self.assertEqual(os.read(read_fd, len(worker_packet) + 1), worker_packet)

    def test_truncated_empty_or_oversize_frames_fail_before_consuming_following_content(self):
        for truncated in (b'', b'\x00\x00', struct.pack('>I', 7) + b'{}'):
            with self.subTest(raw=truncated), self.assertRaises(ValueError):
                BOOT.read_bootstrap_frame(self.pipe(truncated))
        for declared_size in (0, MAX_FRAME + 1):
            read_fd = self.pipe(struct.pack('>I', declared_size) + b'NEXT')
            with self.subTest(size=declared_size), self.assertRaises(ValueError):
                BOOT.read_bootstrap_frame(read_fd)
            self.assertEqual(os.read(read_fd, 5), b'NEXT')

    def test_duplicate_json_keys_nonobjects_invalid_utf8_and_constants_are_rejected(self):
        valid_text = canonical(manifest()).decode('utf-8')
        duplicated_nested_key = valid_text.replace(
            '"volume_serial_64":17', '"volume_serial_64":17,"volume_serial_64":17', 1
        )
        bad_bodies = [
            b'{"version":1,"version":1}',
            b'[]',
            b'null',
            b'{',
            b'\xff',
            b'{"version":NaN}',
            duplicated_nested_key.encode(),
        ]
        for body in bad_bodies:
            with self.subTest(raw=body[:80]), self.assertRaises(ValueError):
                BOOT.read_bootstrap_frame(self.pipe(framed(body)))

    def test_schema_refuses_additional_auth_prompt_environment_and_boolean_integer_confusion(self):
        top_level_overrides = (
            {'version': True},
            {'version': 1.0},
            {'version': 2},
            {'auth': {}},
            {'prompt': 'private'},
            {'environment': {'KEY': 'private'}},
        )
        refused = [None, []]
        refused += [manifest() | override for override in top_level_overrides]
        refused += [
            edited_manifest(lambda doc, section=section: doc[section].update(extra='foreign'))
            for section in SECTIONS
        ]
        # A bool is an int in Python, but the serial number must be a real positive integer.
        refused += [
            edited_manifest(
                lambda doc, serial=serial: doc['runtime']['dll'].update(volume_serial_64=serial)
            )
            for serial in (True, 0, -1, 2**64, '17')
        ]
        self.assert_manifest_refused(refused)

    def test_arbitrary_scripts_file_paths_absent_required_sources_and_broken_digests_are_declined(
        self,
    ):
        refused = [
            manifest() | {'entrypoint': 'other.py'},
            manifest() | {'entrypoint': '../improvement_worker.py'},
        ]
        for required in manifest()['source']['files']:
            refused.append(
                edited_manifest(lambda doc, name=required: doc['source']['files'].pop(name))
            )
        unsafe_import_paths = (
            '../outside.py',
            '/absolute.py',
            'C:relative.py',
            'a\\b.py',
            'a//b.py',
            'a/./b.py',
            'a.py:stream',
        )
        for path in unsafe_import_paths:
            refused.append(
                edited_manifest(
                    lambda doc, path=path: doc['imports'].update(files={path: 'a' * 64})
                )
            )
        for digest in ('', 'A' * 64, 'z' * 64, True):
            refused.append(
                edited_manifest(
                    lambda doc, digest=digest: doc['source']['files'].update(
                        {'improvement_worker.py': digest}
                    )
                )
            )
        for candidate in refused:
            with self.subTest(pin=candidate), self.assertRaises(ValueError):
                BOOT.validate_bootstrap_manifest(candidate)

    def test_file_paths_are_windows_absolute_and_nul_surrogates_redirector_shapes_are_not_repaired(
        self,
    ):
        not_absolute_windows = (
            'relative',
            r'C:relative',
            r'\rooted',
            '/usr/bin/python',
            'C:\\bad\x00path',
            'C:\\bad\ud800path',
        )
        for path in not_absolute_windows:
            for section in SECTIONS:
                candidate = manifest()
                set_root_path(candidate, section, path)
                with (
                    self.subTest(path=repr(path), location=section),
                    self.assertRaises(ValueError),
                ):
                    BOOT.validate_bootstrap_manifest(candidate)

    def test_frame_encoder_refuses_python_only_payloads_and_excessive_pin_inventory(self):
        too_many_files = {str(n) + '.py': 'a' * 64 for n in range(4097)}
        for import_files in ({'bad.py': b'bytes'}, {'bad.py': object()}, too_many_files):
            candidate = manifest()
            candidate['imports']['files'] = import_files
            with self.subTest(count=len(import_files)), self.assertRaises(ValueError):
                BOOT.encode_bootstrap_frame(candidate)

    def test_close_failure_retains_complete_account_owner_and_retries_only_unclosed_resources(self):
        owner = BOOT.BootstrapOwner(manifest())
        close_log = []

        class Resource:
            def __init__(self, name, fail_once=False):
                self.name = name
                self.fail_once = fail_once

            def close(self):
                close_log.append(self.name)
                if self.fail_once:
                    self.fail_once = False
                    raise OSError('controlled_close_failure')

        guard = Resource('guard')
        dll_dir = Resource('dll_dir', fail_once=True)
        reader = Resource('reader')
        owner._resources.extend([guard, dll_dir, reader])

        # Resources close last-in first-out; the failing one and those under it stay owned.
        with self.assertRaisesRegex(OSError, 'controlled_close_failure') as failure:
            owner.close()
        self.assertIs(failure.exception.owner, owner)
        self.assertEqual(close_log, ['reader', 'dll_dir'])
        self.assertEqual(owner._resources, [guard, dll_dir])

        owner.close()
        owner.close()
        self.assertEqual(close_log, ['reader', 'dll_dir', 'dll_dir', 'guard'])
        self.assertEqual(owner._resources, [])

    def test_bootstrap_tidy_error_retains_account_owner_and_preserves_the_target_failure(self):
        target_error = RuntimeError('controlled_target_failure')
        cleanup_error = OSError('controlled_cleanup_failure')

        def raise_error(error):
            raise error

        stub_owner = SimpleNamespace(
            prepare=lambda: None,
            run_target=lambda: raise_error(target_error),
            close=lambda: raise_error(cleanup_error),
        )
        with (
            patch.object(BOOT, 'read_bootstrap_frame', return_value=manifest()),
            patch.object(BOOT, 'BootstrapOwner', return_value=stub_owner),
            patch.object(BOOT.sys, 'argv', ['improvement_native_bootstrap.py']),
        ):
            with self.assertRaisesRegex(OSError, 'controlled_cleanup_failure') as failure:
                BOOT.bootstrap_main()
        self.assertIs(failure.exception.owner, stub_owner)
        self.assertIs(failure.exception.__cause__, target_error)

    @unittest.skipIf(os.name == 'nt', 'Linux-safe import and explicit Windows-only runtime')
    def test_module_import_is_pure_but_actual_bootstrap_runtime_requires_windows(self):
        owner = BOOT.BootstrapOwner(manifest())
        with self.assertRaisesRegex(OSError, 'windows'):
            owner.prepare()
        owner.close()


@unittest.skipUnless(os.name == 'nt', 'Real in-process Windows declared-file guards')
class WindowsBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(BOOT, 'The fixed isolated bootstrap is not implemented')

    def test_actual_module_file_paths_are_seen_state_and_venv_executable_is_not_silently_rebound(
        self,
    ):
        runtime_paths = BOOT._runtime_paths()
        self.assertEqual(set(runtime_paths), {'executable', 'dll'})
        self.assertTrue(
            all(
                Path(path).is_absolute() and Path(path).is_file() for path in runtime_paths.values()
            )
        )
        # Inside a venv the launcher differs from the base interpreter; pinning the
        # launcher must not be quietly redirected to the real executable.
        if Path(runtime_paths['executable']) != Path(sys.executable):
            pinned = manifest()
            pinned['runtime']['executable']['path'] = str(Path(sys.executable))
            owner = BOOT.BootstrapOwner(pinned)
            with (
                patch.object(BOOT, '_require_isolated', return_value=None),
                self.assertRaises(ValueError),
            ):
                owner.prepare()
            owner.close()

    def test_exact_declared_files_fixed_target_and_retained_dll_directory_without_sdk_import(self):
        # Only the isolation flags and a direct-base sys.executable are faked here; the
        # runtime module paths and the NTFS file guards are the real ones.
        runtime_paths = BOOT._runtime_paths()
        import msvcrt
        import improvement_native_image as image

        def sdk_modules():
            return {name for name in sys.modules if name.startswith('claude_agent_sdk')}

        sdk_before = sdk_modules()
        # _paths may hand down a deeply nested NAOTA_TEST_TMP from the runner; a short
        # temp root keeps these owned handles inside the guard's MAX_PATH limit.
        local_appdata = os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))
        short_temp = Path(local_appdata) / 'Temp'
        with tempfile.TemporaryDirectory(prefix='jb-', dir=short_temp) as scratch:
            root = Path(scratch)
            source = root / 'server'
            packages = root / 'site-packages'
            source.mkdir()
            for directory in (
                packages,
                packages / 'win32',
                packages / 'win32' / 'lib',
                packages / 'pywin32_system32',
            ):
                directory.mkdir(exist_ok=True)
            (source / 'improvement_native_bootstrap.py').write_bytes(
                Path(BOOT.__file__).read_bytes()
            )
            (source / 'improvement_native_image.py').write_bytes(
                (SERVER / 'improvement_native_image.py').read_bytes()
            )
            # The guardian target only proves it ran with a clean argv and exits with 7.
            target = source / 'improvement_native_lifetime.py'
            target.write_bytes(b'import sys\nassert sys.argv == [__file__]\nraise SystemExit(7)\n')

            def file_pin(path):
                digest = sha(Path(path).read_bytes())
                with image.ImageReadGuard(path, digest) as guard, open(path, 'rb') as handle:
                    os_handle = msvcrt.get_osfhandle(handle.fileno())
                    identity = guard.compare_file_handle(os_handle)['actual']
                return {
                    'path': str(path),
                    'sha256': digest,
                    'volume_serial_64': identity['volume_serial_64'],
                    'file_id_128': identity['file_id_128'],
                }

            pinned = {
                'version': 1,
                'entrypoint': 'guardian',
                'runtime': {name: file_pin(path) for name, path in runtime_paths.items()},
                'source': {
                    'root': str(source),
                    'files': {path.name: sha(path.read_bytes()) for path in source.iterdir()},
                },
                'imports': {'site_packages': str(packages), 'files': {}},
            }
            saved_sys_path = list(sys.path)
            saved_argv = list(sys.argv)
            with (
                patch.object(BOOT, '__file__', str(source / 'improvement_native_bootstrap.py')),
                patch.object(BOOT, '_require_isolated', return_value=None),
                patch.object(BOOT.sys, 'executable', runtime_paths['executable']),
                patch.object(BOOT.sys, '_base_executable', runtime_paths['executable']),
            ):
                owner = BOOT.BootstrapOwner(pinned)
                snapshot = owner.prepare()
                try:
                    self.assertEqual(
                        snapshot['coverage'],
                        {
                            'declared_pins': 'verified',
                            'unlisted_import_exclusion': 'unknown',
                            'initial_loaded_sections': 'unknown',
                            'host_manifest_authentication': 'external_required',
                        },
                    )
                    expected_prefix = [
                        str(source),
                        str(packages),
                        str(packages / 'win32'),
                        str(packages / 'win32' / 'lib'),
                    ]
                    self.assertEqual(sys.path[:4], expected_prefix)
                    # While prepared, the declared target is locked against writes.
                    with self.assertRaises(PermissionError):
                        target.write_bytes(b'changed')
                    self.assertEqual(owner.run_target(), 7)
                    self.assertEqual(sys.argv, saved_argv)
                    self.assertEqual(sdk_modules(), sdk_before)
                finally:
                    owner.close()
            self.assertEqual(sys.path, saved_sys_path)
            # After close the lock is gone and the file is writable again.
            target.write_bytes(b'released')


if __name__ == '__main__':
    unittest.main()
