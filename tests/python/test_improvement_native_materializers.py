"""Native input format producers over a real host and real SQL; no native run happens."""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import importlib.util
import json
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_claude as claude
import improvement_store as IM
import test_improvement_host_snapshots as H
import test_improvement_trials as T
import test_improvement_preparation as P
import test_improvement_view_materialization as V
import test_improvement_operation_execution as O

PLANNED = 'claude-owned-images-v3'
INPUT_KINDS = ('baseline', 'view', 'operation')
ATTEMPT_STATE_SQL = (
    'SELECT materialization_hash,engine_at,workspace_json '
    'FROM improvement_trial_attempts WHERE trial_id=?'
)
EXPOSURES_SQL = 'SELECT * FROM improvement_case_exposures ORDER BY fingerprint'


def planned_profile_host():
    """Patch the host snapshot fixture so its engine pin carries the planned native profile."""
    original_setup = H.HostSnapshotTests.setUp

    def setup_with_planned_profile(fixture):
        original_setup(fixture)
        fixture.engine.update(profile_version=PLANNED, profile_hash=claude.profile_hash())

    return patch.object(H.HostSnapshotTests, 'setUp', setup_with_planned_profile)


def attempt_state(connection, trial_id):
    return tuple(connection.execute(ATTEMPT_STATE_SQL, (trial_id,)).fetchone())


def exposure_rows(connection):
    return [tuple(row) for row in connection.execute(EXPOSURES_SQL)]


def started(test, fixture_class):
    fixture = fixture_class()
    fixture.setUp()
    test.addCleanup(fixture.doCleanups)
    return fixture


class NativeFormatSelectionTests(unittest.TestCase):
    def selector(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_native_formats'),
            'closed host-pinned input format selector missing',
        )
        return importlib.import_module('improvement_native_formats')

    def test_closed_exact_source_profile_selector_preserves_old_defaults_and_refuses_drift(self):
        formats = self.selector()
        trials = started(self, T.TrialStoreTests)
        default_pin = trials.request['engine_config']
        self.assertEqual([formats.input_version(default_pin, k) for k in INPUT_KINDS], [1, 3, 1])

        planned_pin = {
            **default_pin,
            'profile_version': PLANNED,
            'profile_hash': claude.profile_hash(),
        }
        self.assertEqual(formats.NATIVE_PROFILE_VERSION, PLANNED)
        self.assertEqual([formats.input_version(planned_pin, k) for k in INPUT_KINDS], [5, 4, 2])

        drifted_fields = (
            {'profile_hash': 'f' * 64},
            {'provider': 'foreign'},
            {'engine_id': 'foreign'},
            {'version': True},
        )
        for drift in drifted_fields:
            with self.subTest(drift=drift), self.assertRaises(ValueError):
                formats.input_version({**planned_pin, **drift}, 'baseline')
        with self.assertRaises(ValueError):
            formats.input_version(planned_pin, 'request-mode')

        # Selecting formats is a pure lookup; the global runtime profile stays as it was.
        self.assertEqual(
            claude.PROFILE_VERSION,
            'claude-isolated-roles-v2',
            'producer unit must not activate global runtime',
        )

    def test_native_baseline_without_concrete_host_refuses_before_solver_or_exposure(self):
        trials = started(self, T.TrialStoreTests)
        pin = trials.request['engine_config']
        pin.update(profile_version=PLANNED, profile_hash=claude.profile_hash())
        trials.request['pins']['engine_config_hash'] = IM._hash(pin)
        reserved = trials.reserve()
        trial_id = reserved['trial_id']
        claim = trials.trials.claim(trials.owner, trial_id, expected_generation=1)

        solver_guard = AssertionError('unbound native input cannot decrypt solver')
        with (
            patch.object(trials.trials.cases, '_solver', side_effect=solver_guard),
            self.assertRaisesRegex(PermissionError, 'native_host_unbound'),
        ):
            trials.trials.materialize(
                trials.owner,
                trial_id,
                expected_generation=claim['generation'],
                lease_token=claim['lease_token'],
                baseline_context=trials.context,
            )
        with closing(trials.rs._conn()) as connection:
            self.assertEqual(attempt_state(connection, trial_id), (None, None, None))

    def test_native_host_constructor_rejects_stub_or_foreign_actual_repository(self):
        from improvement_trials import TrialStore

        trials = started(self, T.TrialStoreTests)
        other_store = started(self, H.HostSnapshotTests)
        for host in (object(), other_store.host):
            with (
                self.subTest(host=type(host).__name__),
                self.assertRaisesRegex(TypeError, 'concrete_same_store_native_host_required'),
            ):
                TrialStore(trials.assets, native_host=host)


class NativePreparationMaterializerTests(unittest.TestCase):
    def setUp(self):
        with planned_profile_host():
            self.prep = P.PreparationTests()
            self.prep.setUp()
        self.addCleanup(self.prep.doCleanups)
        self.prep.freeze()
        self.admitted = self.prep.admit()
        self.trials = self.prep.service().trials
        self.claim = self.trials.claim(
            self.prep.owner, self.admitted.trial_id, expected_generation=1
        )
        self.context = self.prep.host.context_loader(self.prep.owner, self.admitted.request)

    def lease(self):
        return {
            'expected_generation': self.claim['generation'],
            'lease_token': self.claim['lease_token'],
        }

    def materialize(self):
        return self.trials.materialize(
            self.prep.owner,
            self.admitted.trial_id,
            baseline_context=self.context,
            **self.lease(),
        )

    def test_actual_preparation3_emits_real_baseline5_before_proposal_or_paired_view(self):
        manifest = self.materialize()
        self.assertEqual(self.admitted.request['version'], 3)
        self.assertEqual(manifest['version'], 5)
        self.assertNotIn('effective_view', manifest)
        self.assertEqual(
            manifest['assets'][0]['content'].encode(), self.prep.f.f.skill.read_bytes()
        )
        self.assertEqual(manifest['baseline_context'], self.context)

        trial_id = self.admitted.trial_id
        receipt = self.trials.workspace.prepare(trial_id, 1, manifest)
        self.addCleanup(self.trials.workspace.cleanup, trial_id, 1)
        prepared = self.trials.prepared(self.prep.owner, trial_id, receipt=receipt, **self.lease())
        self.assertEqual(prepared['status'], 'prepared')

        # A baseline must not leave behind proposal, view or comparison rows.
        with closing(self.prep.store._conn()) as connection:
            for table in (
                'improvement_skill_candidates',
                'improvement_effective_views',
                'improvement_comparisons',
            ):
                count = connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                self.assertEqual(count, 0)

    def test_source_edit_during_actual_solver_read_rolls_back_native_baseline_exposure(self):
        real_solver = self.trials.cases._solver
        edits_made = []
        with closing(self.prep.store._conn()) as connection:
            exposures_before = exposure_rows(connection)

        def solver_then_edit_source(*args, **kwargs):
            result = real_solver(*args, **kwargs)
            skill_file = self.prep.f.f.skill
            skill_file.write_bytes(
                skill_file.read_bytes() + b'\nOwner changed source during native baseline read.\n'
            )
            edits_made.append(True)
            return result

        with (
            patch.object(self.trials.cases, '_solver', side_effect=solver_then_edit_source),
            self.assertRaises((PermissionError, IM.ConflictError)),
        ):
            self.materialize()
        self.assertEqual(edits_made, [True])
        with closing(self.prep.store._conn()) as connection:
            self.assertEqual(attempt_state(connection, self.admitted.trial_id), (None, None, None))
            self.assertEqual(exposure_rows(connection), exposures_before)


class NativeViewMaterializerTests(V.sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    request = V.ViewMaterializationTests.request
    load = V.ViewMaterializationTests.load
    bound = V.ViewMaterializationTests.bound
    live_request = V.ViewMaterializationTests.live_request
    materialize = V.ViewMaterializationTests.materialize

    def setUp(self):
        with planned_profile_host():
            super().setUp()

    async def asyncSetUp(self):
        # The semantic authoring setup inherited here writes synthetic legacy packets, so
        # during setup alone the historical formats are forced. The view call in the test
        # itself then goes through the real selector against the stored planned profile.
        if importlib.util.find_spec('improvement_native_formats') is None:
            await super().asyncSetUp()
            return
        legacy_versions = {'baseline': 1, 'view': 3, 'operation': 1}
        with patch(
            'improvement_native_formats.input_version',
            side_effect=lambda pin, kind: legacy_versions[kind],
        ):
            await super().asyncSetUp()

    def resolve_view(self, request, trial_id):
        """Resolve the stored view and confirm no canonical bundle was written for it."""
        with closing(self.assets.store._conn()) as connection:
            resolved, _ = self.host._views.resolve_request(
                self.owner,
                request,
                connection=connection,
                require_link=True,
                trial_id=trial_id,
            )
            bundle_row = connection.execute(
                'SELECT 1 FROM improvement_bundles WHERE manifest_hash=?',
                (request['pins']['candidate_bundle_hash'],),
            ).fetchone()
            self.assertIsNone(bundle_row)
        return resolved

    async def test_actual_pair_installs_exact_revision_and_candidate_without_canonical_bundle_fabrication(
        self,
    ):
        attempts, metadata = self.bound()
        skill_file = self.f.f.f.skill
        source_before = skill_file.read_bytes()
        manifests = []
        for position in (0, 1):
            request, claimed, manifest = self.materialize(
                attempts, metadata, position, 'native-view-materialize-' + str(position)
            )
            trial_id = claimed['trial_id']
            self.assertEqual(request['engine_config']['profile_version'], PLANNED)
            self.assertEqual(manifest['version'], 4)
            self.assertEqual(manifest['effective_view'], request['view'])

            resolved = self.resolve_view(request, trial_id)
            view_asset = resolved.manifest['assets'][0]
            expected_asset = {
                'id': view_asset['id'],
                'path': view_asset['canonical_ref'],
                'hash': view_asset['content_hash'],
                'content': resolved.content.decode('utf-8'),
            }
            self.assertEqual(manifest['assets'], [expected_asset])

            receipt = attempts.workspace.prepare(trial_id, 1, manifest)
            self.addCleanup(attempts.workspace.cleanup, trial_id, 1)
            self.assertEqual(attempts.workspace.validate(receipt), manifest)
            prepared = attempts.prepared(
                self.owner,
                trial_id,
                expected_generation=claimed['generation'],
                lease_token=claimed['lease_token'],
                receipt=receipt,
            )
            self.assertEqual(prepared['status'], 'prepared')
            manifests.append(manifest)

        # The owner's skill file is untouched; both arms share the case and context only.
        self.assertEqual(skill_file.read_bytes(), source_before)
        first, second = manifests
        self.assertEqual(first['case'], second['case'])
        self.assertEqual(first['baseline_context'], second['baseline_context'])
        self.assertNotEqual(first['assets'][0]['id'], second['assets'][0]['id'])


class NativeOperationMaterializerTests(unittest.TestCase):
    def test_actual_role_emits2_and_prepared_recomputes_input_without_fabricated_view(self):
        with planned_profile_host():
            operations = O.OperationExecutionTests()
            operations.setUp()
        self.addCleanup(operations.doCleanups)
        service = operations.execution()
        prepared, _, receipt = operations.prepared(service)
        manifest = service.workspace.validate(receipt)
        self.assertEqual(manifest['version'], 2)
        self.assertEqual(manifest['data'], operations.data)
        self.assertEqual(
            manifest['engine_config_hash'], IM._hash(operations.f.host.selected_engine())
        )
        self.assertNotIn('effective_view', manifest)
        self.assertEqual(prepared['status'], 'prepared')


if __name__ == '__main__':
    unittest.main()
