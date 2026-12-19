"""Stop and next-slot logic must respect real v4 view reservations; no native query is made."""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_experiment_service import ExperimentService
from improvement_experiment_admission import ExperimentAdmission
from improvement_experiment_protocol import matrix_cell
from improvement_claude import ClaudeTrialAdapter
from improvement_trial_service import OwnerTrialService
import test_improvement_view_reservations as reservations
import test_improvement_view_sources as sources

STILL_OPEN = 'pending|incomplete'
REFUND_ROW = (
    'SELECT c.* FROM agent_calls c JOIN improvement_trial_attempts a ON a.call_id=c.id '
    'WHERE a.trial_id=? AND a.brain_id=?'
)
SECOND_APPROACH = 'Retain owner rules.\nCheck all unmatched rows in a second approach.\n'


def row_count(connection, table):
    return connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0]


class ViewLifecycleTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    # Fixture helpers borrowed by name from the reservation suite.
    donor = reservations.ViewReservationTests
    request = donor.request
    load = donor.load
    bound = donor.bound
    live_request = donor.live_request
    del donor

    @property
    def experiment_id(self):
        return self.comparison['experiment_id']

    def lifecycle(self):
        trials, metadata = self.bound()
        trial_service = OwnerTrialService(self.host)
        self.addAsyncCleanup(trial_service.close)
        experiments = ExperimentService(self.f.plans, trial_service)
        self.addAsyncCleanup(experiments.close)
        return trials, metadata, experiments

    def reserve_live(self, trials, metadata, event_key):
        return trials.reserve(self.owner, self.live_request(metadata), event_key=event_key)

    def assert_next_slot_blocked(self, experiments, event_key):
        with self.assertRaisesRegex(IM.ConflictError, STILL_OPEN):
            experiments._next_slot(
                self.owner, self.experiment_id, self.comparison['id'], self.generation(), event_key
            )

    async def test_stop_cancels_and_refunds_the_view_trial_before_the_experiment_ends(self):
        trials, metadata, experiments = self.lifecycle()
        reserved = self.reserve_live(trials, metadata, 'view-lifecycle-genuine-reserve')
        self.host.revoke(
            self.owner, self.experiment_id, expected_generation=1, event_key='view-lifecycle-revoke'
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='view-lifecycle-off'
        )
        no_observation = patch.object(
            self.host,
            '_snapshot_observe',
            side_effect=AssertionError('Stop cannot observe revoked sources'),
        )
        with no_observation:
            stopped = await experiments.cancel(
                self.owner,
                self.experiment_id,
                expected_generation=self.generation(),
                event_key='view-lifecycle-owner-stop',
            )
        self.assertEqual(stopped['current']['phase'], 'cancelled')
        self.assertEqual(trials.get(self.owner, reserved['trial_id'])['status'], 'cancelled')
        with closing(self.assets.store._conn()) as connection:
            ledger_row = connection.execute(
                REFUND_ROW, (reserved['trial_id'], self.owner.brain_id)
            ).fetchone()
        self.assertIsNone(ledger_row['engine_at'])
        self.assertEqual(ledger_row['status'], 'refunded')

    async def test_next_slot_cannot_skip_a_pending_view_cell(self):
        trials, metadata, experiments = self.lifecycle()
        self.reserve_live(trials, metadata, 'view-lifecycle-pending-reserve')
        self.assert_next_slot_blocked(experiments, 'view-lifecycle-next-while-pending')

    async def test_finished_view_cell_without_a_result_does_not_free_the_next_slot(self):
        trials, metadata, experiments = self.lifecycle()
        reserved = self.reserve_live(trials, metadata, 'view-lifecycle-cancel-before-query')
        trials.cancel(
            self.owner,
            reserved['trial_id'],
            expected_generation=reserved['generation'],
            event_key='view-lifecycle-cancel-one',
        )
        self.assert_next_slot_blocked(experiments, 'view-lifecycle-next-terminal-no-result')

    def freeze_second_legacy_comparison(self):
        """Author, authorise, bind and freeze a second arm as an old-style comparison."""
        plans = self.f.plans
        draft = plans.authoring.stage(
            self.owner,
            self.experiment_id,
            self.body_patch(SECOND_APPROACH),
            event_key='view-lifecycle-second-genuine-draft',
        )
        authority = plans.authoring.authorize_diff(
            self.owner,
            draft['candidate_id'],
            expected_generation=1,
            before_hash=draft['base_hash'],
            after_hash=draft['content_hash'],
            event_key='view-lifecycle-second-exact-diff',
        )
        arm = plans.bind_arm(
            self.owner,
            self.experiment_id,
            draft['candidate_id'],
            authority['authority_id'],
            expected_generation=self.generation(),
            event_key='view-lifecycle-second-arm',
        )
        return plans.freeze(
            self.owner,
            self.experiment_id,
            arm['ordinal'],
            'tuning',
            expected_generation=arm['generation'],
            event_key='view-lifecycle-second-legacy-comparison',
        )

    async def test_legacy_and_view_comparisons_draw_on_one_snapshot_budget(self):
        trials, metadata, experiments = self.lifecycle()
        legacy = self.freeze_second_legacy_comparison()
        matrix = json.loads(self.assets.blobs.read(self.owner.brain_id, legacy['matrix_hash']))
        baseline_cell = next(
            cell
            for cell in range(legacy['cell_count'])
            if matrix_cell(matrix, cell)['variant'] == 'baseline'
        )
        supported = patch.object(
            ClaudeTrialAdapter,
            'verify',
            return_value={'supported': True, 'capability_hash': 'c' * 64},
        )
        with supported:
            ExperimentAdmission(self.f.plans).admit(
                self.owner,
                self.experiment_id,
                legacy['comparison_id'],
                baseline_cell,
                expected_generation=self.generation(),
                event_key='view-lifecycle-genuine-legacy-reservation',
            )
        self.reserve_live(trials, metadata, 'view-lifecycle-genuine-view-reservation')

        brain_id = self.owner.brain_id
        with closing(self.assets.store._conn()) as connection:
            for link_table in (
                'improvement_experiment_trial_links',
                'improvement_view_trial_links',
            ):
                self.assertEqual(row_count(connection, link_table), 1)
            history = experiments._snapshot(connection, brain_id, self.experiment_id)
            seen = {row['comparison_id'] for row in history[0] if 'comparison_id' in row}
            self.assertEqual(seen, {self.comparison['id'], legacy['comparison_id']})
            with (
                patch('improvement_experiment_service.MAX_COMPARISON_TRIALS', 1),
                self.assertRaisesRegex(IM.ConflictError, 'experiment_trial_history_changed'),
            ):
                experiments._snapshot(connection, brain_id, self.experiment_id)


if __name__ == '__main__':
    unittest.main()
