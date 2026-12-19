"""Admitting a frozen plan cell checks the live grant in real SQL before native verification.

Three entry points reserve a trial from a frozen plan: experiment admission, baseline
preparation and view admission. Each must hand the verifier a bound authority, refuse to
reserve when the grant is revoked mid-check, and replay an admitted cell without probing.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
from contextlib import closing
import unittest
from unittest.mock import patch

from improvement_claude import ClaudeTrialAdapter
import test_improvement_experiment_admission as experiment_fixture
import test_improvement_preparation as preparation_fixture
import test_improvement_view_sources as view_fixture

COUNTED_TABLES = ('improvement_trials', 'agent_calls')
FAKE_CAPABILITY = {'supported': True, 'capability_hash': 'c' * 64}


def _replay_must_not_probe(*_args, **_kwargs):
    raise AssertionError('historical plan replay probed')


class PlanAuthorityAssertions:
    """Shared checks; the test class provides self.owner and self.assets."""

    def row_counts(self):
        with closing(self.assets.store._conn()) as connection:
            return tuple(
                connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                for table in COUNTED_TABLES
            )

    def assert_current_is(self, boundary, expected):
        with self.assets.store._Tx(self.assets.store) as connection:
            self.assertEqual(boundary.current(connection, None), expected)

    def fake_verifier(self, revoke):
        counts_at_start = self.row_counts()

        def fake_verify(adapter):
            boundary = adapter._native_boundary
            self.assertIsNotNone(
                boundary, 'actual frozen-plan admission must bind before native verification'
            )
            self.assertIs(boundary.assets, self.assets)
            self.assertIs(boundary.principal, self.owner)
            # Verification runs before anything is reserved.
            self.assertEqual(self.row_counts(), counts_at_start)
            self.assert_current_is(boundary, 'allow')

            if not revoke:
                self.assert_current_is(boundary, 'allow')
                return FAKE_CAPABILITY

            # Turn the grant off while verification is in flight; the bound authority
            # must notice at once.
            self.assets.set_policy(
                self.owner, 'off', expected_version=0, event_key='native-plan-revoke'
            )
            with self.assets.store._Tx(self.assets.store) as connection:
                with self.assertRaises(PermissionError):
                    boundary.current(connection, None)
            raise PermissionError('engineering_observed_plan_authority_denial')

        return fake_verify

    def check(self, admit, *, revoke=False):
        counts_at_start = self.row_counts()
        with patch.object(ClaudeTrialAdapter, 'verify', self.fake_verifier(revoke)):
            if revoke:
                with self.assertRaisesRegex(ValueError, 'trial_native_unavailable'):
                    admit()
                self.assertEqual(self.row_counts(), counts_at_start)
                return

            admitted = admit()
            # Exactly one new trial row and one new agent call.
            self.assertEqual(self.row_counts(), tuple(count + 1 for count in counts_at_start))
            with patch.object(ClaudeTrialAdapter, 'verify', side_effect=_replay_must_not_probe):
                self.assertEqual(admit(), admitted)


def _start_fixture(test, fixture_class):
    helper = fixture_class()
    helper.setUp()
    test.addCleanup(helper.doCleanups)
    test.owner = helper.owner
    test.assets = helper.assets
    return helper


class ExperimentPlanAuthorityTests(PlanAuthorityAssertions, unittest.TestCase):
    def setUp(self):
        self.experiment = _start_fixture(self, experiment_fixture.ExperimentAdmissionTests)

    def test_frozen_experiment_cell_binds_authority_and_replay_is_cold(self):
        self.check(self.experiment.admit)

    def test_policy_revocation_during_experiment_preflight_cannot_reserve(self):
        self.check(self.experiment.admit, revoke=True)


class PreparationPlanAuthorityTests(PlanAuthorityAssertions, unittest.TestCase):
    def setUp(self):
        preparation = _start_fixture(self, preparation_fixture.PreparationTests)
        preparation.freeze()
        self.preparation_service = preparation.service()

    def admit_baseline(self):
        return self.preparation_service.admit_next(
            self.owner,
            'association-experiment',
            expected_generation=2,
            event_key='native-preparation-admit',
        )

    def test_frozen_baseline_preparation_binds_authority_and_replay_is_cold(self):
        self.check(self.admit_baseline)

    def test_policy_revocation_during_preparation_preflight_cannot_reserve(self):
        self.check(self.admit_baseline, revoke=True)


class ViewPlanAuthorityTests(
    PlanAuthorityAssertions, view_fixture.SourceFixture, unittest.IsolatedAsyncioTestCase
):
    # SourceFixture builds a real sealed preparation, semantic result and the exact
    # candidate/view lineage on a synthetic SDK adapter, so no native process runs.

    async def check_admission_through_views(self, revoke=False):
        from improvement_comparison_schedule import ComparisonSchedule
        from improvement_view_admission import ViewExperimentAdmission

        views = self.views_service()
        self.freeze(views)
        plans = self.f.plans
        schedule = ComparisonSchedule(plans, plans.admission.trials)
        admission = ViewExperimentAdmission(plans, views, schedule)
        generation = self.generation()

        def admit_view():
            return admission.admit_next(
                self.owner,
                self.comparison['experiment_id'],
                self.comparison['id'],
                expected_generation=generation,
                event_key='native-view-admission',
            )

        # The checks block on SQLite, so keep them off the event loop.
        await asyncio.to_thread(self.check, admit_view, revoke=revoke)

    async def test_frozen_view_cell_binds_authority_and_replay_is_cold(self):
        await self.check_admission_through_views()

    async def test_policy_revocation_during_view_preflight_cannot_reserve(self):
        await self.check_admission_through_views(revoke=True)


if __name__ == '__main__':
    unittest.main()
