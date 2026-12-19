"""Release inventory checks over a throwaway source tree and fake wheels.

Nothing here starts the native child: the fixtures are inert bytes, and the only real
files touched are the base Python runtime handles in the Windows-only case at the end.
Other test files reuse ``NativeReleaseTests`` (``setUp``, ``wheel``, ``write_source``)
and ``pin`` as a ready-made package fixture, so those names and the fixture bytes stay.
"""

from _paths import ROOT, SERVER  # noqa: F401

import base64
import csv
import hashlib
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def pin():
    """A complete, well-formed engine pin for the selected Claude CLI."""
    return {
        'version': 1,
        'provider': 'anthropic-cli',
        'engine_id': 'claude-sdk',
        'model': 'selected',
        'reasoning': 'high',
        'cli_path': r'C:\selected\cli.exe',
        'cli_hash': 'a' * 64,
        'cli_version': '2.1.309',
        'sdk_version': '0.2.116',
        'profile_version': 'claude-isolated-roles-v2',
        'profile_hash': 'b' * 64,
    }


def _record_digest(raw):
    """The urlsafe, unpadded sha256 form a wheel RECORD row carries."""
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip('=')


def _metadata(name, version, requires):
    lines = ['Metadata-Version: 2.1', 'Name: ' + name, 'Version: ' + version]
    lines += ['Requires-Dist: ' + value for value in requires]
    return ('\n'.join(lines) + '\n').encode()


# Wheels laid out in every fixture: (distribution, version, files, Requires-Dist lines).
_FIXTURE_WHEELS = (
    (
        'claude-agent-sdk',
        '0.2.116',
        {'claude_agent_sdk/__init__.py': b'VALUE=1\n'},
        ('dep>=1; sys_platform == "win32"', 'absent-extra; extra == "dev"'),
    ),
    (
        'pywin32',
        '312',
        {
            'win32/lib/pywintypes.py': b'VALUE=2\n',
            'pywin32_system32/pywintypes312.dll': b'INERT_DLL_NEVER_LOADED',
            'pywin32.pth': b'import PRIVATE_MUST_NOT_EXECUTE\n',
        },
        (),
    ),
    (
        'dep',
        '1.0',
        {
            'dep/__init__.py': b'VALUE=3\n',
            'dep/data/schema.json': b'{"type":"object"}',
            'dep/__pycache__/ignored.pyc': b'IGNORED',
            'dep/tests/test_unused.py': b'IGNORED',
            'dep/_bundled/claude.exe': b'INERT_NEVER_EXECUTED',
        },
        (),
    ),
)


class NativeReleaseTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.find_spec('improvement_native_release')
        self.assertIsNotNone(spec, 'native release builder missing')
        self.m = importlib.import_module('improvement_native_release')
        workdir = tempfile.TemporaryDirectory(prefix='native-release-')
        self.tmp = workdir
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        self.source = self.root / 's'
        self.packages = self.root / 'p'
        for folder in (self.source, self.packages):
            folder.mkdir()
        self.write_source('entry.py', 'import helper\nimport claude_agent_sdk\n')
        self.write_source('helper.py', "import entry\nVALUE='private actual source'\n")
        for name, version, files, requires in _FIXTURE_WHEELS:
            self.wheel(name, version, files, requires=requires)

    def write_source(self, name, text):
        target = self.source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')

    def wheel(self, name, version, files, requires=()):
        """Install one fake distribution: its files, METADATA and a matching RECORD."""
        info = '%s-%s.dist-info' % (name.replace('-', '_'), version)
        payload = dict(files)
        payload[info + '/METADATA'] = _metadata(name, version, requires)
        buffer = io.StringIO()
        table = csv.writer(buffer, lineterminator='\n')
        for relative, raw in payload.items():
            target = self.packages / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            table.writerow((relative, 'sha256=' + _record_digest(raw), str(len(raw))))
        table.writerow((info + '/RECORD', '', ''))
        (self.packages / info / 'RECORD').write_text(buffer.getvalue(), encoding='utf-8')

    def inventory(self):
        return self.m._inventory(self.source, self.packages, ('entry.py',))

    def _tree(self):
        return {item.relative_to(self.root).as_posix() for item in self.root.rglob('*')}

    def _refuses(self):
        return self.assertRaises((ValueError, OSError))

    def test_wheel_manual_and_shell_completion_records_are_omitted_without_following_outside_import_root(
        self,
    ):
        # Man pages and shell completions live outside site-packages; the inventory
        # drops them without touching disk, while any other escape is rejected.
        extras = (
            '../../share/man/man1/segno.1',
            '../../share/bash-completion/completions/yt-dlp',
            '../../share/doc/yt_dlp/README.txt',
            '../../share/fish/vendor_completions.d/yt-dlp.fish',
            '../../share/man/man1/yt-dlp.1',
            '../../share/zsh/site-functions/_yt-dlp',
        )
        rejected = (
            '../../share/dep.py',
            '../../share/man/../dep.py',
            '../../share/doc/../../dep.py',
            '../../share//man/man1/dep.1',
            '../../share/man/./man1/dep.1',
            '/share/man/man1/dep.1',
            r'../../share/man/..\dep.py',
            '../../share/doc/C:dep.py',
            '../../share/man/man1/dep.1.',
            '../../share/man/man1/dep.1 ',
        )
        record = self.packages / 'dep-1.0.dist-info/RECORD'
        with record.open('a', encoding='utf-8', newline='') as handle:
            csv.writer(handle, lineterminator='\n').writerows((item, '', '0') for item in extras)
        tree_before = self._tree()
        sources, imports = self.inventory()
        self.assertEqual(set(sources), {'entry.py', 'helper.py'})
        self.assertIn('dep-1.0.dist-info/RECORD', imports)
        self.assertEqual(tree_before, self._tree())
        for item in extras:
            self.assertIsNone(self.m._record_path(item))
        for item in rejected:
            with self.subTest(name=item), self.assertRaisesRegex(ValueError, 'native_release_path'):
                self.m._record_path(item)

    def test_recursive_actual_source_and_windows_metadata_closure_without_executing_imports(self):
        sources, imports = self.inventory()
        self.assertEqual(set(sources), {'entry.py', 'helper.py'})
        for kept in ('dep/data/schema.json', 'pywin32_system32/pywintypes312.dll', 'pywin32.pth'):
            self.assertIn(kept, imports)
        noise = ('__pycache__', '/tests/', '/_bundled/')
        self.assertFalse(any(marker in item for item in imports for marker in noise))
        sdk_hash = hashlib.sha256(b'VALUE=1\n').hexdigest()
        self.assertEqual(imports['claude_agent_sdk/__init__.py'], sdk_hash)
        with self.assertRaises(ValueError):
            self.m._inventory(self.source, self.packages, ('entry.py',), sdk_version='0.0.0')

    def test_actual_import_byte_tampering_missing_dependency_and_authority_source_exclusion(self):
        entry = 'import helper\nimport improvement_native_qualifications\nimport claude_agent_sdk\n'
        self.write_source('entry.py', entry)
        self.write_source('improvement_native_qualifications.py', 'PRIVATE_AUTHORITY=1\n')
        sources, _ = self.inventory()
        # The authority module never becomes part of the pinned source closure.
        self.assertNotIn('improvement_native_qualifications.py', sources)
        (self.packages / 'dep/__init__.py').write_bytes(b'CHANGED')
        with self._refuses():
            self.inventory()
        self.wheel('dep', '1.0', {'dep/__init__.py': b'VALUE=3\n'})
        self.write_source('helper.py', 'import unavailable_required_distribution\n')
        with self._refuses():
            self.inventory()

    def test_record_mutation_after_catalog_cannot_pin_a_different_dependency_inventory(self):
        real_read = self.m._read
        record = self.packages / 'dep-1.0.dist-info/RECORD'
        hits = []

        def grow_record_once(path, *args):
            raw = real_read(path, *args)
            if path == record and not hits:
                hits.append(True)
                late = b'VALUE=4\n'
                (self.packages / 'dep/late.py').write_bytes(late)
                row = 'dep/late.py,sha256=%s,%d\n' % (_record_digest(late), len(late))
                path.write_bytes(raw + row.encode())
            return raw

        error = None
        with patch.object(self.m, '_read', side_effect=grow_record_once):
            try:
                self.inventory()
            except (ValueError, OSError) as caught:
                error = caught
        self.assertEqual(hits, [True])
        self.assertIsNotNone(
            error, 'changed RECORD was accepted with the stale resolved file inventory'
        )

    def test_parsed_metadata_mutation_cannot_drop_an_installed_dependency(self):
        real_read = self.m._read
        info = self.packages / 'claude_agent_sdk-0.2.116.dist-info'
        metadata, record = info / 'METADATA', info / 'RECORD'
        metadata_bytes, record_bytes = metadata.read_bytes(), record.read_bytes()
        without_dep = b'\n'.join(
            line
            for line in metadata_bytes.split(b'\n')
            if not line.startswith(b'Requires-Dist: dep')
        )
        hits = []
        outcome = error = None

        def hide_dependency_during_one_read(path, *args):
            # Serve a METADATA without the dep requirement, then put the bytes back so
            # nothing on disk betrays the swap afterwards.
            if path != metadata or hits:
                return real_read(path, *args)
            hits.append(True)
            metadata.write_bytes(without_dep)
            try:
                return real_read(path, *args)
            finally:
                metadata.write_bytes(metadata_bytes)

        with patch.object(self.m, '_read', side_effect=hide_dependency_during_one_read):
            try:
                outcome = self.inventory()
            except (ValueError, OSError) as caught:
                error = caught
        self.assertEqual(hits, [True])
        self.assertEqual(metadata.read_bytes(), metadata_bytes)
        self.assertEqual(record.read_bytes(), record_bytes)
        if error is None:
            self.assertNotIn(
                'dep/__init__.py', outcome[1], 'mutation did not exercise dependency omission'
            )
        self.assertIsNotNone(
            error,
            'restored METADATA/RECORD accepted a closure that dropped its declared dependency',
        )

    def test_collision_escape_missing_source_and_total_file_limit_fail_closed(self):
        for seeds in (('entry.py', 'ENTRY.py'), ('missing.py',)):
            with self._refuses():
                self.m._inventory(self.source, self.packages, seeds)
        with patch.object(self.m, '_MAX_FILES', 5), self._refuses():
            self.inventory()
        with (self.packages / 'dep-1.0.dist-info/RECORD').open('a', encoding='utf-8') as handle:
            handle.write('../escape.py,sha256=invalid,1\n')
        with self._refuses():
            self.inventory()

    def test_path_independent_content_fingerprint_changes_on_actual_content_not_local_ids(self):
        content = {
            'version': 1,
            'runtime': {'executable': '1' * 64, 'dll': '2' * 64},
            'source': {'entry.py': '3' * 64},
            'imports': {'dep/__init__.py': '4' * 64},
        }
        canonical = json.dumps(content, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        expected = hashlib.sha256(canonical.encode()).hexdigest()
        self.assertEqual(self.m._fingerprint(content), expected)
        other_dll = dict(content, runtime=dict(content['runtime'], dll='5' * 64))
        self.assertNotEqual(self.m._fingerprint(other_dll), expected)

    def test_empty_external_registry_refuses_before_observation_and_never_self_registers(self):
        import improvement_native_qualifications as authority

        self.assertEqual(authority.REVIEWED_RELEASES, {})
        tripwire = AssertionError('unregistered installation observed')
        with patch.object(self.m, 'observe_release', side_effect=tripwire):
            with self.assertRaises((ValueError, PermissionError)):
                self.m.qualified_launch(pin(), kind='trial', scratch=r'C:\private\scratch')
        self.assertEqual(authority.REVIEWED_RELEASES, {})

    def test_reviewed_fingerprint_required_and_local_manifest_paths_are_not_authority(self):
        import improvement_native_qualifications as authority

        config = pin()
        registry_key = (
            'win32',
            config['cli_version'],
            config['cli_hash'],
            config['sdk_version'],
            config['profile_version'],
            config['profile_hash'],
            'c' * 64,
        )
        worker_for = {
            'guardian': 'improvement_native_lifetime.py',
            'trial': 'improvement_worker.py',
            'operation': 'improvement_operation_worker.py',
        }

        def manifest(kind):
            python = {
                'path': r'C:\Python\python.exe',
                'sha256': '1' * 64,
                'volume_serial_64': 1,
                'file_id_128': '2' * 32,
            }
            pinned = ('improvement_native_bootstrap.py', 'improvement_native_image.py')
            return {
                'version': 1,
                'entrypoint': kind,
                'runtime': {
                    'executable': python,
                    'dll': dict(python, path=r'C:\Python\python312.dll'),
                },
                'source': {
                    'root': r'C:\server',
                    'files': dict.fromkeys(pinned + (worker_for[kind],), '3' * 64),
                },
                'imports': {'site_packages': r'C:\packages', 'files': {}},
            }

        observed = {
            'version': 1,
            'fingerprint': 'c' * 64,
            'content': {},
            'manifests': {kind: manifest(kind) for kind in worker_for},
            'coverage': {'authority': 'unknown'},
        }
        scratch = r'C:\private\scratch'
        # Registry and observation are patched seams: no real launch or qualification runs.
        with (
            patch.dict(authority.REVIEWED_RELEASES, {registry_key: 'd' * 64}, clear=True),
            patch.object(self.m.sys, 'platform', 'win32'),
            patch.object(self.m, 'observe_release', return_value=observed),
        ):
            launch = self.m.qualified_launch(config, kind='preflight', scratch=scratch)
            expected_policy = {'version': 1, 'bootstrap': manifest('trial'), 'scratch': scratch}
            self.assertEqual(launch['policy'], expected_policy)
            self.assertEqual(launch['qualification_hash'], 'd' * 64)
            # A fingerprint the registry never reviewed must not launch anything.
            observed['fingerprint'] = 'e' * 64
            with self.assertRaises((ValueError, PermissionError)):
                self.m.qualified_launch(config, kind='operation', scratch=scratch)

    def test_bad_pin_kind_scratch_and_registry_values_refuse(self):
        import improvement_native_qualifications as authority  # noqa: F401

        bad_pins = (
            dict(pin(), version=True),
            dict(pin(), extra='private'),
            dict(pin(), cli_hash=False),
        )
        for config in bad_pins:
            with self.subTest(value=config), self.assertRaises((ValueError, TypeError)):
                self.m.observe_release(config)
        bad_launches = ((True, r'C:\scratch'), ('query', r'C:\scratch'), ('trial', 'relative'))
        for kind, scratch in bad_launches:
            with self.subTest(kind=kind), self.assertRaises((ValueError, TypeError)):
                self.m.qualified_launch(pin(), kind=kind, scratch=scratch)

    @unittest.skipUnless(
        os.name == 'nt', 'actual base-Python runtime file handles, no process launch'
    )
    def test_actual_base_runtime_file_identity_and_current_bytes_are_manifest_observations(self):
        import improvement_claude as profile

        required = (
            'improvement_native_bootstrap.py',
            'improvement_native_image.py',
            'improvement_native_lifetime.py',
            'improvement_worker.py',
            'improvement_operation_worker.py',
        )
        for name in required:
            self.write_source(name, 'VALUE=1\n')
        profile_files = ('entry.py', 'helper.py')
        hashes = {
            name: hashlib.sha256((self.source / name).read_bytes()).hexdigest()
            for name in profile_files
        }
        config = pin()
        config['profile_hash'] = hashlib.sha256(
            json.dumps(hashes, sort_keys=True, separators=(',', ':')).encode()
        ).hexdigest()

        def observe():
            return self.m.observe_release(
                config, source_root=self.source, site_packages=self.packages
            )

        with (
            patch.object(profile, 'PROFILE_SOURCES', profile_files),
            patch.object(self.m, '_SEEDS', required),
        ):
            first = observe()
            # Scribbling on a returned manifest must not leak into the next observation.
            first['manifests']['trial']['source']['files']['entry.py'] = '0' * 64
            second = observe()
        self.assertEqual(first['fingerprint'], second['fingerprint'])
        self.assertNotEqual(second['manifests']['trial']['source']['files']['entry.py'], '0' * 64)
        self.assertEqual(second['coverage']['authority'], 'unknown')
        self.assertEqual(second['fingerprint'], self.m._fingerprint(second['content']))
        handles = second['manifests']['guardian']['runtime']
        self.assertEqual(set(handles), {'executable', 'dll'})
        for handle in handles.values():
            self.assertEqual(set(handle), {'path', 'sha256', 'volume_serial_64', 'file_id_128'})
            on_disk = hashlib.sha256(Path(handle['path']).read_bytes()).hexdigest()
            self.assertEqual(on_disk, handle['sha256'])
            self.assertGreater(handle['volume_serial_64'], 0)
            self.assertEqual(len(handle['file_id_128']), 32)
        self.assertEqual(
            second['content']['runtime'], {name: item['sha256'] for name, item in handles.items()}
        )


if __name__ == '__main__':
    unittest.main()
