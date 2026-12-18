"""The concrete dashboard trial service, assembled from really initialised scratch app sources.

Other test files build on `DashboardServiceTests`: they read `f`, `host`, `stack`, `assets`,
`target`, `ref`, `input`, `selections`, `factory` and `create`, so those names are kept as is.
No native engine, auth or model call can happen: subprocess is patched to fail loudly.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.metadata
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import test_improvement_trial_dashboard as fixtures
from cryptography.fernet import Fernet
from improvement_assets import capture_source
from improvement_blobs import RevisionBlobs
from improvement_store import ImprovementStore
from resonance_store import GoalStore

if importlib.util.find_spec('improvement_trial_service'):
    import improvement_trial_service as service
else:
    service = None

INPUT_REF = 'brain-file:reports/input.json'
LIFETIME_CHANGED = 'trial_service_source_lifetime_changed'
NO_NATIVE_CALL = 'No native/auth/model call'


def _count_rows(assets, table):
    with assets.store._conn() as conn:
        return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


class DashboardServiceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(service, 'Concrete dashboard service composition is missing')
        # `f` is the underlying dashboard fixture; dependants reach through it by that name.
        self.f = fixtures.DashboardTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.host = fixtures.H
        self.stack = self.f.stack
        self._point_host_at_fixture_stores()
        self.assets = self._encrypted_store()
        self.target = self._capture_custom_skill()
        self.ref = INPUT_REF
        self.input = self.f.write(
            self.f.brain, 'reports/input.json', '{"input":"private fixture"}\r\n'
        )
        self.selections = [
            {
                'source_ref': self.ref,
                'timezone': 'UTC',
                'data_period': 'synthetic',
                'cutoff': '2026-10-23T00:00:00+00:00',
                'schema': 'application/json',
            }
        ]
        self._install_inert_cli()
        for target in ('subprocess.run', 'subprocess.Popen'):
            self.stack.enter_context(patch(target, side_effect=AssertionError(NO_NATIVE_CALL)))

    def _point_host_at_fixture_stores(self):
        self.stack.enter_context(patch.dict(os.environ, {'NAOTA_STATE_DIR': str(self.f.state)}))
        self.stack.enter_context(patch.object(self.host.sessions, '_store', self.f.store))
        self.stack.enter_context(
            patch.object(sys.modules['workflow_runs'], '_STORE', self.f.workflow)
        )

    def _encrypted_store(self):
        cipher = Fernet(Fernet.generate_key())
        blobs = RevisionBlobs(
            self.f.state / 'improvement',
            encrypt=lambda text: 'enc:' + cipher.encrypt(text.encode()).decode(),
            decrypt=lambda text: cipher.decrypt(text.removeprefix('enc:').encode()).decode(),
        )
        return ImprovementStore(GoalStore(self.f.state / 'resonance.sqlite3'), blobs)

    def _capture_custom_skill(self):
        source, body = capture_source(
            self.f.brain, 'skill', 'custom', pack_state_dir=self.f.state / 'packs-state'
        )
        return self.assets.capture(self.f.owner, source, body, event_key='service-capture-target')

    def _install_inert_cli(self):
        """Register a dummy CLI file as the one verified native runtime for this machine."""
        import claude_cli
        import claude_sdk_engine
        import improvement_claude

        self.cli_binary = self.f.root / 'inert-cli.exe'
        self.cli_binary.write_bytes(b'Never execute this synthetic binary')
        self.stack.enter_context(patch.dict(os.environ, {'NAOTA_CLAUDE_CLI': str(self.cli_binary)}))
        # Use whatever SDK version is installed here instead of pinning a number: since
        # 2026-11-10 requirements.txt allows a range (the SDK self-updates within its series),
        # and `create_pin` records the installed version.
        verified_runtime = (
            sys.platform,
            'synthetic',
            hashlib.sha256(self.cli_binary.read_bytes()).hexdigest(),
            importlib.metadata.version('claude-agent-sdk'),
        )
        self.stack.enter_context(
            patch.object(improvement_claude, 'VERIFIED_NATIVE_RUNTIMES', {verified_runtime})
        )

    def factory(self, **kwargs):
        return service.dashboard_host(self.host, self.assets, **kwargs)

    def create(self, host=None):
        host = host or self.factory(source_selections=self.selections)
        return host.create(
            self.f.owner,
            'service-experiment',
            self.f.surface,
            [self.target['target_id']],
            source_refs=[self.ref],
            event_key='service-context-create',
        )

    def _capture_now(self, host):
        return host.context_capture(self.f.owner, self.f.surface, self.f.targets)

    def test_actual_sources_build_complete_bound_context_without_native_query(self):
        host = self.factory(source_selections=self.selections)
        context = self.create(host)
        self.assertEqual(context['engine_config']['model'], 'sonnet')
        self.assertEqual(context['engine_config']['reasoning'], 'high')
        self.assertEqual(context['grant_status'], 'active')
        # Metadata may describe the private sources, never quote them.
        self.assertNotIn('private fixture', str(context))
        self.assertNotIn('PRIVATE MUTABLE TARGET BODY', str(context))
        self.assertEqual(_count_rows(self.assets, 'agent_calls'), 0)

    def test_construction_is_metadata_only_and_does_not_probe_or_capture(self):
        with (
            patch.object(
                fixtures.D.DashboardContextCapture,
                '__call__',
                side_effect=AssertionError('No capture'),
            ),
            patch.object(
                self.host.sessions, 'get_store', side_effect=AssertionError('No store construction')
            ),
        ):
            host = self.factory()
        self.assertIs(host.assets, self.assets)
        self.assertEqual(_count_rows(self.assets, 'improvement_trial_contexts'), 0)

    def test_cold_source_lifetimes_are_unavailable_without_warming(self):
        cold_sources = ((self.host.sessions, '_store'), (sys.modules['workflow_runs'], '_STORE'))
        for module, attribute in cold_sources:
            with (
                patch.object(module, attribute, None),
                self.assertRaises((ValueError, PermissionError)),
            ):
                self.factory()

    def test_source_selection_is_closed_and_host_fixes_freshness(self):
        selection = self.selections[0]
        rejected_selections = (
            [{**selection, 'permission_version': 1}],
            [{**selection, 'freshness_policy': 'snapshot_version'}],
            self.selections * 2,
            [{}],
        )
        for rows in rejected_selections:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.factory(source_selections=rows)

    def test_current_selected_binary_and_target_drift_are_observed(self):
        host = self.factory(source_selections=self.selections)
        self.cli_binary.write_bytes(b'unverified replacement')
        with self.assertRaises(ValueError):
            self.create(host)

    def test_foreign_module_or_store_path_cannot_be_production_dependencies(self):
        with self.assertRaises((TypeError, ValueError)):
            service.dashboard_host(object(), self.assets)
        elsewhere = ImprovementStore(GoalStore(self.f.state / 'other.sqlite3'), self.assets.blobs)
        with self.assertRaises((TypeError, ValueError)):
            service.dashboard_host(self.host, elsewhere)

    def test_missing_skill_cannot_be_replaced_by_stale_database_metadata(self):
        host = self.factory(source_selections=self.selections)
        (self.f.brain / 'skills/custom/SKILL.md').unlink()
        with self.assertRaises((ValueError, PermissionError)):
            self.create(host)

    def test_production_module_and_goal_store_instances_are_concrete(self):
        lookalike_sessions = types.SimpleNamespace(
            _store=self.f.store, SessionStore=self.host.sessions.SessionStore
        )
        with (
            patch.object(self.host, 'sessions', lookalike_sessions),
            self.assertRaises((TypeError, ValueError)),
        ):
            self.factory()
        lookalike_goals = types.SimpleNamespace(path=self.f.state / 'resonance.sqlite3')
        with self.assertRaises((TypeError, ValueError)):
            service.dashboard_host(self.host, ImprovementStore(lookalike_goals, self.assets.blobs))

    def test_replaced_ordinary_session_source_cannot_validate_retained_owner_authority(self):
        host = self.factory()
        frozen = self._capture_now(host)
        # A copy of the session database where the session now belongs to another brain.
        replacement = self.host.sessions.SessionStore(self.f.state / 'replacement-sessions.db')
        self.addCleanup(replacement.close)
        self.f.store._conn.backup(replacement._conn)
        replacement._conn.execute("UPDATE sessions SET brain='foreign-brain' WHERE id='session-1'")
        replacement._conn.commit()
        with patch.object(self.host.sessions, '_store', replacement):
            self.assertIs(self.host.get_store(), replacement)
            with self.assertRaisesRegex(ValueError, LIFETIME_CHANGED):
                host.context_capture.revalidate(
                    self.f.owner, self.f.surface, self.f.targets, frozen_capture=frozen
                )

    def test_changed_native_source_members_or_modules_fail_before_capture(self):
        host = self.factory()
        sessions, workflow = self.f.store, self.f.workflow
        # Each row swaps one member for something that looks plausible but is not the original.
        swaps = [
            (sessions, '_conn', workflow._db),
            (sessions, '_lock', workflow._lock),
            (sessions, 'db_path', self.f.state / 'other.db'),
            (workflow, '_db', sessions._conn),
            (workflow, '_lock', sessions._lock),
            (workflow, 'path', self.f.state / 'other.db'),
            (sys.modules['workflow_runs'], '_STORE', object()),
            (self.host, 'sessions', types.SimpleNamespace(_store=sessions)),
        ]
        for owner_object, member, replacement in swaps:
            with self.subTest(member=member), patch.object(owner_object, member, replacement):
                with self.assertRaisesRegex(ValueError, LIFETIME_CHANGED):
                    self._capture_now(host)

    def test_source_replacement_during_observation_rejects_result(self):
        host = self.factory()
        real_capture = fixtures.D.DashboardContextCapture.__call__

        def capture_then_drop_sessions(collector, *args):
            result = real_capture(collector, *args)
            self.host.sessions._store = None
            return result

        with patch.object(
            fixtures.D.DashboardContextCapture, '__call__', capture_then_drop_sessions
        ):
            with self.assertRaisesRegex(ValueError, LIFETIME_CHANGED):
                self._capture_now(host)


if __name__ == '__main__':
    unittest.main()
