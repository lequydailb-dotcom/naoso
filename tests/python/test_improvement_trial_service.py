"""Trial service built on top of a real, freshly initialised scratch dashboard.

`DashboardServiceTests` doubles as a fixture for several other test files. They reach into
`f`, `host`, `stack`, `assets`, `target`, `ref`, `input`, `selections`, `factory` and `create`,
so those attribute and method names must not change. Every subprocess entry point is patched to
raise, which proves the service never shells out to an engine, a login flow or a model.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.metadata
import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import patch

import test_improvement_trial_dashboard as fixtures
from cryptography.fernet import Fernet
from improvement_assets import capture_source
from improvement_blobs import RevisionBlobs
from improvement_store import ImprovementStore
from resonance_store import GoalStore

SERVICE_MODULE = 'improvement_trial_service'
service = (
    importlib.import_module(SERVICE_MODULE) if importlib.util.find_spec(SERVICE_MODULE) else None
)

INPUT_REF = 'brain-file:reports/input.json'
LIFETIME_CHANGED = 'trial_service_source_lifetime_changed'
NO_NATIVE_CALL = 'No native/auth/model call'
# The single brain file the trial is allowed to read, described the way the dashboard sends it.
INPUT_SELECTION = {
    'source_ref': INPUT_REF,
    'timezone': 'UTC',
    'data_period': 'synthetic',
    'cutoff': '2026-10-23T00:00:00+00:00',
    'schema': 'application/json',
}


def table_size(store_owner, table):
    """Row count of one table in the improvement database behind `store_owner`."""
    with store_owner.store._conn() as connection:
        (count,) = connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()
    return count


def workflow_module():
    return sys.modules['workflow_runs']


class DashboardServiceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(service, 'Concrete dashboard service composition is missing')
        dashboard = fixtures.DashboardTests()
        dashboard.setUp()
        self.addCleanup(dashboard.doCleanups)
        # Dependants read the scratch dashboard through the short name `f`.
        self.f = dashboard
        self.host, self.stack = fixtures.H, dashboard.stack
        self._bind_live_stores()
        self.assets = self._fresh_encrypted_assets()
        self.target = self._captured_skill()
        self.ref = INPUT_REF
        self.input = dashboard.write(
            dashboard.brain, 'reports/input.json', '{"input":"private fixture"}\r\n'
        )
        self.selections = [dict(INPUT_SELECTION)]
        self._register_dummy_cli()
        self._forbid_subprocesses()

    # -- fixture plumbing -------------------------------------------------------------------

    def _bind_live_stores(self):
        """Point the state dir, session store and workflow store at the scratch dashboard."""
        enter = self.stack.enter_context
        enter(patch.dict(os.environ, {'NAOTA_STATE_DIR': str(self.f.state)}))
        enter(patch.object(self.host.sessions, '_store', self.f.store))
        enter(patch.object(workflow_module(), '_STORE', self.f.workflow))

    def _fresh_encrypted_assets(self):
        key = Fernet(Fernet.generate_key())

        def seal(plain):
            return 'enc:' + key.encrypt(plain.encode()).decode()

        def unseal(sealed):
            return key.decrypt(sealed.removeprefix('enc:').encode()).decode()

        blob_dir = self.f.state / 'improvement'
        goals = GoalStore(self.f.state / 'resonance.sqlite3')
        return ImprovementStore(goals, RevisionBlobs(blob_dir, encrypt=seal, decrypt=unseal))

    def _captured_skill(self):
        packs = self.f.state / 'packs-state'
        source, body = capture_source(self.f.brain, 'skill', 'custom', pack_state_dir=packs)
        return self.assets.capture(self.f.owner, source, body, event_key='service-capture-target')

    def _register_dummy_cli(self):
        """Make a harmless file the only native runtime this machine is trusted to run."""
        import claude_cli  # noqa: F401
        import claude_sdk_engine  # noqa: F401
        import improvement_claude

        self.cli_binary = self.f.root / 'inert-cli.exe'
        self.cli_binary.write_bytes(b'Never execute this synthetic binary')
        digest = hashlib.sha256(self.cli_binary.read_bytes()).hexdigest()
        # The SDK version comes from what is installed rather than a fixed number: the
        # requirements file has allowed a version range since 2026-11-10, and the pin that
        # `create_pin` writes uses the installed version.
        sdk_version = importlib.metadata.version('claude-agent-sdk')
        trusted = {(sys.platform, 'synthetic', digest, sdk_version)}
        enter = self.stack.enter_context
        enter(patch.dict(os.environ, {'NAOTA_CLAUDE_CLI': str(self.cli_binary)}))
        enter(patch.object(improvement_claude, 'VERIFIED_NATIVE_RUNTIMES', trusted))

    def _forbid_subprocesses(self):
        for entry_point in ('subprocess.run', 'subprocess.Popen'):
            blocked = patch(entry_point, side_effect=AssertionError(NO_NATIVE_CALL))
            self.stack.enter_context(blocked)

    # -- shared by dependants ---------------------------------------------------------------

    def factory(self, **options):
        return service.dashboard_host(self.host, self.assets, **options)

    def create(self, host=None):
        chosen = host or self._selected_host()
        return chosen.create(
            self.f.owner,
            'service-experiment',
            self.f.surface,
            [self.target['target_id']],
            source_refs=[self.ref],
            event_key='service-context-create',
        )

    def _selected_host(self):
        return self.factory(source_selections=self.selections)

    def _capture_now(self, host):
        return host.context_capture(self.f.owner, self.f.surface, self.f.targets)

    def _expect_lifetime_change(self):
        return self.assertRaisesRegex(ValueError, LIFETIME_CHANGED)

    # -- building the host ------------------------------------------------------------------

    def test_building_the_host_neither_captures_nor_opens_stores(self):
        capture_class = fixtures.D.DashboardContextCapture
        no_capture = patch.object(
            capture_class, '__call__', side_effect=AssertionError('No capture')
        )
        no_store = patch.object(
            self.host.sessions, 'get_store', side_effect=AssertionError('No store construction')
        )
        with no_capture, no_store:
            built = self.factory()
        self.assertIs(built.assets, self.assets)
        self.assertEqual(table_size(self.assets, 'improvement_trial_contexts'), 0)

    def test_unwarmed_stores_leave_the_host_unavailable(self):
        for holder, member in ((self.host.sessions, '_store'), (workflow_module(), '_STORE')):
            with patch.object(holder, member, None):
                with self.assertRaises((ValueError, PermissionError)):
                    self.factory()

    def test_selection_rows_refuse_extra_fields_duplicates_and_blanks(self):
        base = self.selections[0]
        refused = (
            [dict(base, permission_version=1)],
            [dict(base, freshness_policy='snapshot_version')],
            self.selections * 2,
            [{}],
        )
        for rows in refused:
            with self.subTest(rows=rows):
                with self.assertRaises(ValueError):
                    self.factory(source_selections=rows)

    def test_foreign_module_and_foreign_store_path_are_refused(self):
        with self.assertRaises((TypeError, ValueError)):
            service.dashboard_host(object(), self.assets)
        other_goals = GoalStore(self.f.state / 'other.sqlite3')
        stray_assets = ImprovementStore(other_goals, self.assets.blobs)
        with self.assertRaises((TypeError, ValueError)):
            service.dashboard_host(self.host, stray_assets)

    def test_lookalike_sessions_module_or_goal_store_is_refused(self):
        fake_sessions = types.SimpleNamespace(
            _store=self.f.store, SessionStore=self.host.sessions.SessionStore
        )
        with patch.object(self.host, 'sessions', fake_sessions):
            with self.assertRaises((TypeError, ValueError)):
                self.factory()
        fake_goals = types.SimpleNamespace(path=self.f.state / 'resonance.sqlite3')
        fake_assets = ImprovementStore(fake_goals, self.assets.blobs)
        with self.assertRaises((TypeError, ValueError)):
            service.dashboard_host(self.host, fake_assets)

    # -- creating a context -----------------------------------------------------------------

    def test_real_sources_give_a_bound_context_with_no_engine_call(self):
        context = self.create(self._selected_host())
        engine = context['engine_config']
        self.assertEqual(engine['model'], 'sonnet')
        self.assertEqual(engine['reasoning'], 'high')
        self.assertEqual(context['grant_status'], 'active')
        # The context may describe private inputs but must never contain their text.
        printed = str(context)
        self.assertNotIn('private fixture', printed)
        self.assertNotIn('PRIVATE MUTABLE TARGET BODY', printed)
        self.assertEqual(table_size(self.assets, 'agent_calls'), 0)

    def test_swapped_cli_binary_blocks_creation(self):
        prepared = self._selected_host()
        self.cli_binary.write_bytes(b'unverified replacement')
        with self.assertRaises(ValueError):
            self.create(prepared)

    def test_deleted_skill_file_is_not_rescued_by_old_rows(self):
        prepared = self._selected_host()
        skill_file = self.f.brain / 'skills/custom/SKILL.md'
        skill_file.unlink()
        with self.assertRaises((ValueError, PermissionError)):
            self.create(prepared)

    # -- stores changing under the host -----------------------------------------------------

    def test_revalidation_against_a_swapped_session_store_fails(self):
        prepared = self.factory()
        frozen = self._capture_now(prepared)
        # Clone the session database, then hand the session to a different brain in the clone.
        clone = self.host.sessions.SessionStore(self.f.state / 'replacement-sessions.db')
        self.addCleanup(clone.close)
        self.f.store._conn.backup(clone._conn)
        clone._conn.execute("UPDATE sessions SET brain='foreign-brain' WHERE id='session-1'")
        clone._conn.commit()
        with patch.object(self.host.sessions, '_store', clone):
            self.assertIs(self.host.get_store(), clone)
            with self._expect_lifetime_change():
                prepared.context_capture.revalidate(
                    self.f.owner, self.f.surface, self.f.targets, frozen_capture=frozen
                )

    def test_swapped_store_members_fail_before_capture(self):
        prepared = self.factory()
        sessions = self.f.store
        workflow = self.f.workflow
        elsewhere = self.f.state / 'other.db'
        # Each swap puts in something believable that is still not the original object.
        swaps = (
            (sessions, '_conn', workflow._db),
            (sessions, '_lock', workflow._lock),
            (sessions, 'db_path', elsewhere),
            (workflow, '_db', sessions._conn),
            (workflow, '_lock', sessions._lock),
            (workflow, 'path', elsewhere),
            (workflow_module(), '_STORE', object()),
            (self.host, 'sessions', types.SimpleNamespace(_store=sessions)),
        )
        for holder, member, stand_in in swaps:
            with self.subTest(member=member), patch.object(holder, member, stand_in):
                with self._expect_lifetime_change():
                    self._capture_now(prepared)

    def test_store_dropped_during_capture_voids_the_result(self):
        prepared = self.factory()
        capture_class = fixtures.D.DashboardContextCapture
        original_call = capture_class.__call__

        def capture_and_lose_sessions(collector, *args):
            captured = original_call(collector, *args)
            self.host.sessions._store = None
            return captured

        with patch.object(capture_class, '__call__', capture_and_lose_sessions):
            with self._expect_lifetime_change():
                self._capture_now(prepared)


if __name__ == '__main__':
    unittest.main()
