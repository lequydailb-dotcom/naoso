"""A frozen plan cell is admitted only while its grant is still live in the real database.

Three services reserve a trial out of a frozen plan: experiment admission, baseline
preparation and view admission. For each one we swap in a stand-in native verifier and check
that it receives a bound authority, that pulling the grant during verification leaves nothing
reserved, and that admitting the same cell again replays the stored result without a probe.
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

# Admission should add exactly one row to each of these tables, and none when refused.
RESERVATION_TABLES = ('improvement_trials', 'agent_calls')
STAND_IN_CAPABILITY = {'supported': True, 'capability_hash': 'c' * 64}
UNBOUND_MESSAGE = 'actual frozen-plan admission must bind before native verification'


def probe_during_replay(*_args, **_kwargs):
    raise AssertionError('historical plan replay probed')


def borrow_fixture(test, fixture_class):
    """Run another suite's setUp and copy its owner and asset store onto this test."""
    donor = fixture_class()
    donor.setUp()
    test.addCleanup(donor.doCleanups)
    test.owner, test.assets = donor.owner, donor.assets
    return donor


class GrantBindingChecks:
    """Mixin: the concrete test class must expose self.owner and self.assets."""

    def table_totals(self):
        """Row count of every reservation table, in RESERVATION_TABLES order."""
        totals = []
        with closing(self.assets.store._conn()) as reader:
            for table in RESERVATION_TABLES:
                totals.append(reader.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0])
        return tuple(totals)

    def open_tx(self):
        store = self.assets.store
        return store._Tx(store)

    def expect_live_grant(self, boundary, verdict):
        with self.open_tx() as connection:
            self.assertEqual(boundary.current(connection, None), verdict)

    def stand_in_verifier(self, pull_grant):
        """A replacement for ClaudeTrialAdapter.verify that inspects the bound authority."""
        totals_before = self.table_totals()

        def verify(trial_adapter):
            boundary = trial_adapter._native_boundary
            self.assertIsNotNone(boundary, UNBOUND_MESSAGE)
            self.assertIs(boundary.assets, self.assets)
            self.assertIs(boundary.principal, self.owner)
            # Nothing may be reserved yet: verification comes first.
            self.assertEqual(self.table_totals(), totals_before)
            self.expect_live_grant(boundary, 'allow')

            if pull_grant:
                # Switch the policy off mid-verification; the same boundary must now refuse.
                self.assets.set_policy(
                    self.owner, 'off', expected_version=0, event_key='native-plan-revoke'
                )
                with self.open_tx() as tx, self.assertRaises(PermissionError):
                    boundary.current(tx, None)
                raise PermissionError('engineering_observed_plan_authority_denial')

            self.expect_live_grant(boundary, 'allow')
            return STAND_IN_CAPABILITY

        return verify

    def run_admission_scenario(self, admit, *, revoke=False):
        totals_before = self.table_totals()
        verifier = self.stand_in_verifier(revoke)
        with patch.object(ClaudeTrialAdapter, 'verify', verifier):
            if revoke:
                with self.assertRaisesRegex(ValueError, 'trial_native_unavailable'):
                    admit()
                self.assertEqual(self.table_totals(), totals_before)
                return

            first_result = admit()
            grown_by_one = tuple(total + 1 for total in totals_before)
            self.assertEqual(self.table_totals(), grown_by_one)
            # A second admission must come from storage; any probe fails the test.
            with patch.object(ClaudeTrialAdapter, 'verify', side_effect=probe_during_replay):
                self.assertEqual(admit(), first_result)


class ExperimentCellTests(GrantBindingChecks, unittest.TestCase):
    def setUp(self):
        self.donor = borrow_fixture(self, experiment_fixture.ExperimentAdmissionTests)

    def test_experiment_cell_is_bound_and_replayed_without_probe(self):
        self.run_admission_scenario(self.donor.admit)

    def test_experiment_cell_reserves_nothing_when_grant_is_pulled(self):
        self.run_admission_scenario(self.donor.admit, revoke=True)


class BaselinePreparationCellTests(GrantBindingChecks, unittest.TestCase):
    def setUp(self):
        donor = borrow_fixture(self, preparation_fixture.PreparationTests)
        donor.freeze()
        self.baseline_service = donor.service()

    def admit_next_baseline(self):
        return self.baseline_service.admit_next(
            self.owner,
            'association-experiment',
            expected_generation=2,
            event_key='native-preparation-admit',
        )

    def test_baseline_cell_is_bound_and_replayed_without_probe(self):
        self.run_admission_scenario(self.admit_next_baseline)

    def test_baseline_cell_reserves_nothing_when_grant_is_pulled(self):
        self.run_admission_scenario(self.admit_next_baseline, revoke=True)


class ViewCellTests(
    GrantBindingChecks, view_fixture.SourceFixture, unittest.IsolatedAsyncioTestCase
):
    # SourceFixture prepares a sealed preparation, its semantic result and the candidate and
    # view lineage on a synthetic SDK adapter, so no real CLI process is ever started.

    async def admit_through_view_service(self, revoke=False):
        from improvement_comparison_schedule import ComparisonSchedule
        from improvement_view_admission import ViewExperimentAdmission

        view_service = self.views_service()
        self.freeze(view_service)
        frozen_plans = self.f.plans
        view_admission = ViewExperimentAdmission(
            frozen_plans,
            view_service,
            ComparisonSchedule(frozen_plans, frozen_plans.admission.trials),
        )
        current_generation = self.generation()
        comparison = self.comparison

        def admit_cell():
            return view_admission.admit_next(
                self.owner,
                comparison['experiment_id'],
                comparison['id'],
                expected_generation=current_generation,
                event_key='native-view-admission',
            )

        # The scenario waits on SQLite, so it runs in a worker thread, not on the loop.
        await asyncio.to_thread(self.run_admission_scenario, admit_cell, revoke=revoke)

    async def test_view_cell_is_bound_and_replayed_without_probe(self):
        await self.admit_through_view_service()

    async def test_view_cell_reserves_nothing_when_grant_is_pulled(self):
        await self.admit_through_view_service(revoke=True)


if __name__ == '__main__':
    unittest.main()
