"""The host QualificationSession and its private M0 scope, with no native child.

Release observation and runtime identity are fixed through patched seams; everything
else (store, blobs, private root, environments) is the real owner code.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib
import importlib.util
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import improvement_native_qualifications as registry
import test_improvement_native_sdk as native

ENDPOINT = 'http://127.0.0.1:15432'
FINGERPRINT = 'a' * 64
REVIEW = 'b' * 64
SESSION_EVENT = "SELECT * FROM improvement_events WHERE operation='native_qualification_session'"


def _candidates(prefix, review=REVIEW):
    return patch.object(
        registry,
        'REVIEWED_QUALIFICATION_CANDIDATES',
        {(*prefix, FINGERPRINT): review} if review else {},
        create=True,
    )


def _no_scratch(reason):
    return AssertionError(reason)


class QualificationSessionTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.find_spec('improvement_qualification_session')
        self.assertIsNotNone(spec, 'concrete host QualificationSession missing')
        self.m = importlib.import_module('improvement_qualification_session')
        pin = native.pin()
        pin['profile_version'] = 'claude-owned-images-v3'
        self.pin = pin
        self.runtime = {
            'platform': sys.platform,
            'cli_hash': pin['cli_hash'],
            'sdk_version': pin['sdk_version'],
            'profile_hash': pin['profile_hash'],
            'managed_policy': 'absent',
        }
        identity = ('cli_version', 'cli_hash', 'sdk_version', 'profile_version', 'profile_hash')
        self.prefix = (sys.platform, *(pin[name] for name in identity))
        self.fingerprint, self.review_hash = FINGERPRINT, REVIEW
        self.endpoint = ENDPOINT

    def options(self, **changes):
        settings = {
            'pin': self.pin,
            'endpoint': self.endpoint,
            'expected_fingerprint': self.fingerprint,
            'lifetime_seconds': 300,
            'maximum_queries': 4,
        }
        settings.update(changes)
        return settings

    def blocked_scratch(self, reason):
        return patch.object(self.m.tempfile, 'TemporaryDirectory', side_effect=_no_scratch(reason))

    def open(self, **changes):
        release = {
            'version': 1,
            'fingerprint': self.fingerprint,
            'manifests': {'engineering': 'not launch authority'},
        }
        with (
            _candidates(self.prefix),
            patch.object(self.m, '_runtime_identity', return_value=copy.deepcopy(self.runtime)),
            patch.object(self.m, 'observe_release', return_value=release),
        ):
            session = self.m.QualificationSession.open(**self.options(**changes))
        self.addCleanup(session.cleanup)
        return session

    def workspace(self, session, *parts, nested=False):
        folder = session.root.joinpath(*parts)
        folder.mkdir(parents=nested)
        return folder

    def test_no_reviewed_candidate_refuses_before_inventory_or_scratch_allocation(self):
        no_inventory = AssertionError('unreviewed inventory')
        with (
            _candidates(self.prefix, review=None),
            patch.object(self.m, 'observe_release', side_effect=no_inventory),
            self.blocked_scratch('unreviewed scratch'),
        ):
            with self.assertRaisesRegex(PermissionError, 'qualification_candidate_unreviewed'):
                self.m.QualificationSession.open(**self.options())

    def test_runtime_or_source_drift_refuses_before_scratch_allocation(self):
        drifts = (
            ('cli_hash', 'f' * 64),
            ('sdk_version', 'foreign'),
            ('profile_hash', 'f' * 64),
            ('managed_policy', 'present'),
        )
        for field, value in drifts:
            drifted = dict(self.runtime, **{field: value})
            with (
                self.subTest(field=field),
                _candidates(self.prefix),
                patch.object(self.m, '_runtime_identity', return_value=drifted),
                self.blocked_scratch('drift scratch'),
            ):
                with self.assertRaises(PermissionError):
                    self.m.QualificationSession.open(**self.options())
        # Same runtime, but the observed release is not the reviewed one.
        with (
            _candidates(self.prefix),
            patch.object(self.m, '_runtime_identity', return_value=self.runtime),
            patch.object(self.m, 'observe_release', return_value={'fingerprint': 'f' * 64}),
            self.blocked_scratch('drift scratch'),
        ):
            with self.assertRaises(PermissionError):
                self.m.QualificationSession.open(**self.options())

    def test_actual_fresh_private_root_records_encrypted_m0_scope_before_any_call(self):
        session = self.open()
        scope = session.scope()
        expected = {
            'domain': 'qualification',
            'pin_hash': self.m.IM._hash(self.pin),
            'release_fingerprint': self.fingerprint,
            'review_hash': self.review_hash,
        }
        self.assertEqual(scope['domain'], expected['domain'])
        self.assertIs(scope['account_ready'], False)
        for field in ('pin_hash', 'release_fingerprint', 'review_hash'):
            self.assertEqual(scope[field], expected[field])
        self.assertEqual(scope['maximum_queries'], 4)
        self.assertEqual(session.read_scope(), scope)
        # Mutating the returned scope cannot change what is stored.
        scope['domain'] = 'caller-mutation'
        self.assertEqual(session.read_scope()['domain'], 'qualification')
        assets = session.assets
        with closing(assets.store._conn()) as connection:
            calls = connection.execute('SELECT COUNT(*) FROM agent_calls').fetchone()[0]
            self.assertEqual(calls, 0)
            event = connection.execute(SESSION_EVENT).fetchone()
            self.assertIsNotNone(event)
            envelope = json.loads(event['result_json'])
        blob = assets.blobs._path(session.principal.brain_id, envelope['blob_hash'])
        stored = blob.read_text()
        self.assertTrue(stored.startswith('enc:'))
        self.assertNotIn('127.0.0.1', stored)
        self.assertTrue(assets.store.path.is_relative_to(session.root))
        self.assertTrue(assets.blobs.root.is_relative_to(session.root))

    def test_each_actual_environment_uses_fresh_empty_home_and_no_ambient_auth(self):
        session = self.open()
        cwd = self.workspace(session, 'trials', 'attempt', nested=True)
        host_secrets = {
            'ANTHROPIC_API_KEY': 'host-key-never-copy',
            'CLAUDE_CONFIG_DIR': 'host-config-never-copy',
        }
        with patch.dict('os.environ', host_secrets):
            first, second = session.environment(cwd), session.environment(cwd)
        self.assertNotEqual(first['HOME'], second['HOME'])
        for environment in (first, second):
            self.assertEqual(list(Path(environment['HOME']).iterdir()), [])
        self.assertTrue(Path(first['HOME']).is_relative_to(session.root))
        self.assertEqual(first['USERPROFILE'], first['HOME'])
        self.assertEqual(first['ANTHROPIC_API_KEY'], 'naota-native-qualification-dummy')
        self.assertEqual(first['ANTHROPIC_BASE_URL'], self.endpoint)
        self.assertNotIn('CLAUDE_CONFIG_DIR', first)
        self.assertNotIn('host-key-never-copy', str(first))

    def test_private_environment_supplies_closed_wire_paths_when_posix_base_omits_appdata(self):
        session = self.open()
        cwd = self.workspace(session, 'portable-trial')
        real_worker_environment = self.m.worker_environment

        def without_appdata(*args, **kwargs):
            base = real_worker_environment(*args, **kwargs)
            return {
                key: value for key, value in base.items() if key not in ('APPDATA', 'LOCALAPPDATA')
            }

        with patch.object(self.m, 'worker_environment', side_effect=without_appdata):
            environment = session.environment(cwd)
        home = Path(environment['HOME'])
        self.assertEqual(environment['APPDATA'], str(home / 'AppData' / 'Roaming'))
        self.assertEqual(environment['LOCALAPPDATA'], str(home / 'AppData' / 'Local'))
        self.assertEqual(
            list(home.iterdir()), [], 'preparation leaves the actual private HOME empty'
        )

    def test_foreign_workspace_and_closed_session_never_get_an_environment(self):
        session = self.open()
        foreign = Path(tempfile.mkdtemp())
        self.addCleanup(foreign.rmdir)
        with self.assertRaises(PermissionError):
            session.environment(foreign)
        cwd = self.workspace(session, 'trials')
        session.close()
        with self.assertRaises(PermissionError):
            session.environment(cwd)
        domain = session.read_scope()['domain']
        self.assertEqual(domain, 'qualification', 'forensic read remains available after close')
        self.assertTrue(session.root.exists())

    def test_parent_traversal_cannot_make_a_foreign_workspace_appear_within_root(self):
        session = self.open()
        sibling = Path(tempfile.mkdtemp(prefix='qual-outside-', dir=session.root.parent))
        self.addCleanup(sibling.rmdir)
        with self.assertRaises(PermissionError):
            session.environment(session.root / '..' / sibling.name)

    def test_expired_environment_and_unsettled_owner_keep_forensic_state_without_cleanup(self):
        session = self.open()
        cwd = self.workspace(session, 'trials')
        deadline = session.scope()['deadline_at']
        with patch.object(self.m.time, 'time', return_value=deadline):
            with self.assertRaisesRegex(PermissionError, 'expired'):
                session.environment(cwd)
        holder = object()
        session._owners.add(holder)
        with self.assertRaisesRegex(RuntimeError, 'owners_unsettled'):
            session.cleanup()
        self.assertTrue(session.root.exists())
        self.assertEqual(session.read_scope()['domain'], 'qualification')
        session._owners.remove(holder)

    def test_actual_scope_blob_corruption_cannot_be_read_as_a_valid_run(self):
        session = self.open()
        with closing(session.assets.store._conn()) as connection:
            event = connection.execute(
                "SELECT result_json FROM improvement_events WHERE operation='native_qualification_session'"
            ).fetchone()
        blob_hash = json.loads(event[0])['blob_hash']
        session.assets.blobs._path(session.principal.brain_id, blob_hash).unlink()
        with self.assertRaises(Exception) as caught:
            session.read_scope()
        self.assertIn(type(caught.exception).__name__, ('AssetUnavailable', 'PermissionError'))

    def test_session_root_cannot_be_reassigned_to_a_foreign_directory(self):
        session = self.open()
        with self.assertRaises(AttributeError):
            session.root = Path(tempfile.gettempdir())

    def test_canonical_profile_seeds_owner_and_recursively_pins_helper_bytes_offline(self):
        import improvement_claude as profile
        import improvement_native_release as release
        import test_improvement_native_release as inventory

        owner = 'improvement_qualification_session.py'
        helper = 'improvement_qualification_environment.py'
        self.assertIn(
            owner,
            profile.PROFILE_SOURCES,
            'qualifier owner omitted from selected profile/release closure',
        )
        fixture = inventory.NativeReleaseTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for name in set(profile.PROFILE_SOURCES) | set(release._SEEDS):
            fixture.write_source(name, 'VALUE=1\n')
        owner_text = (
            'import improvement_qualification_environment\nimport claude_agent_sdk\nVALUE=1\n'
        )
        fixture.write_source(owner, owner_text)
        fixture.write_source(helper, 'VALUE=2\n')
        config = inventory.pin()
        sha256 = self.m.hashlib.sha256
        config['profile_hash'] = release._fingerprint(
            {
                name: sha256((fixture.source / name).read_bytes()).hexdigest()
                for name in profile.PROFILE_SOURCES
            }
        )

        def observe():
            return release.observe_release(
                config, source_root=fixture.source, site_packages=fixture.packages
            )

        runtime = {'executable': {'sha256': '1' * 64}, 'dll': {'sha256': '2' * 64}}
        # The source and RECORD closure is real; the runtime and manifest seams are inert
        # so this runs anywhere, and it proves nothing about launch or native qualification.
        with (
            patch.object(release, '_runtime_pins', return_value=runtime),
            patch(
                'improvement_native_bootstrap.validate_bootstrap_manifest',
                side_effect=lambda value: copy.deepcopy(value),
            ),
        ):
            before = observe()
            for name in (owner, helper):
                self.assertIn(name, before['content']['source'])
            fixture.write_source(owner, owner_text + 'CHANGED=1\n')
            with self.assertRaisesRegex(ValueError, 'profile_changed'):
                observe()
            fixture.write_source(owner, owner_text)
            fixture.write_source(helper, 'VALUE=3\n')
            after = observe()
            self.assertNotEqual(after['fingerprint'], before['fingerprint'])
            self.assertNotEqual(
                after['content']['source'][helper], before['content']['source'][helper]
            )

    def test_closed_bounds_and_dummy_endpoint_refuse_without_opening_authority(self):
        bad_options = (
            {'lifetime_seconds': True},
            {'lifetime_seconds': 0},
            {'lifetime_seconds': 3601},
            {'maximum_queries': True},
            {'maximum_queries': 0},
            {'maximum_queries': 33},
            {'endpoint': 'http://localhost:15432'},
        )
        for changes in bad_options:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.open(**changes)


if __name__ == '__main__':
    unittest.main()
