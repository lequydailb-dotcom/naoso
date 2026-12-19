"""Baseline (B) slots chosen by the host go through native preflight and atomic accounting.

native_plan_admission borrows setUp, owner, assets and admit() from this class.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import time
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import test_improvement_experiment_lineage as lineage_fixture
import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter

if importlib.util.find_spec('improvement_experiment_admission'):
    from improvement_experiment_admission import ExperimentAdmission
else:
    ExperimentAdmission = None

EXPERIMENT_ID = 'association-experiment'
FAKE_CAPABILITY = {'supported': True, 'capability_hash': 'c' * 64}
DRIFTED_INSTRUCTIONS = b'Changed protected instructions during synthetic native availability.\n'


def _forbid(target, attribute, message):
    return patch.object(target, attribute, side_effect=AssertionError(message))


class ExperimentAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.lineage = lineage_fixture.LineageTests()
        self.lineage.setUp()
        self.addCleanup(self.lineage.doCleanups)
        self.owner = self.lineage.owner
        self.assets = self.lineage.assets
        self.store = self.lineage.store
        self.plans_fixture = self.lineage.h

    def baseline_position(self):
        return self.lineage.request['lineage']['cell_position']

    def admit(self, **overrides):
        self.assertIsNotNone(ExperimentAdmission, 'Concrete v2 experiment admission is absent')
        options = {
            'expected_generation': self.lineage.frozen['generation'],
            'event_key': 'owner-admit-v2-slot',
            **overrides,
        }
        return ExperimentAdmission(self.plans_fixture.plans()).admit(
            self.owner,
            EXPERIMENT_ID,
            self.lineage.comparison['id'],
            self.baseline_position(),
            **options,
        )

    def trial_and_call_counts(self):
        return (
            self.plans_fixture.count('improvement_trials'),
            self.plans_fixture.count('agent_calls'),
        )

    def link_count(self):
        return self.plans_fixture.count('improvement_experiment_trial_links')

    def test_concurrent_admissions_cannot_allocate_the_same_frozen_cell_twice(self):
        counts_before = self.trial_and_call_counts()
        both_verifying = threading.Barrier(2)

        def verify_together(adapter):
            # Hold both admissions inside verification so they race for the same cell.
            both_verifying.wait(timeout=10)
            return FAKE_CAPABILITY

        with (
            patch.object(ClaudeTrialAdapter, 'verify', verify_together),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [
                pool.submit(self.admit, event_key='concurrent-frozen-cell-' + str(index))
                for index in range(2)
            ]
            results = []
            for future in futures:
                try:
                    results.append(future.result(timeout=20))
                except IM.ConflictError as conflict:
                    results.append(conflict)
        self.assertEqual(sum(isinstance(result, IM.ConflictError) for result in results), 1)
        self.assertEqual(self.link_count(), 1)
        self.assertEqual(self.trial_and_call_counts(), (counts_before[0] + 1, counts_before[1] + 1))

    def test_native_preflight_precedes_actual_attempt_run_call_link_and_mints_late_deadline(self):
        counts_before = self.trial_and_call_counts()
        now = [1000.0]
        verifications = []

        def verify_then_advance_clock(adapter):
            verifications.append(True)
            # Nothing is reserved yet while verification runs.
            self.assertEqual(self.trial_and_call_counts(), counts_before)
            now[0] = 2000.0
            return FAKE_CAPABILITY

        with (
            patch.object(ClaudeTrialAdapter, 'verify', verify_then_advance_clock),
            patch('improvement_experiment_admission.time.time', side_effect=lambda: now[0]),
        ):
            admitted = self.admit()
        self.assertEqual(len(verifications), 1)
        # The deadline counts from after verification, not from when admission began.
        self.assertEqual(admitted.request['deadline_at'], 2120.0)
        self.assertEqual(admitted.request['version'], 2)
        self.assertEqual(self.link_count(), 1)
        self.lineage.request = admitted.request
        loaded = self.lineage.load(require_link=True, trial_id=admitted.trial_id)
        self.assertEqual(loaded['cell']['variant'], 'baseline')

    def test_unavailable_native_or_post_preflight_source_drift_creates_no_attempt_run_call_or_link(
        self,
    ):
        counts_before = self.trial_and_call_counts()
        with (
            patch.object(ClaudeTrialAdapter, 'verify', return_value={'supported': False}),
            self.assertRaises(ValueError),
        ):
            self.admit()

        def verify_while_source_changes(adapter):
            self.plans_fixture.f.protected.write_bytes(DRIFTED_INSTRUCTIONS)
            return FAKE_CAPABILITY

        with (
            patch.object(ClaudeTrialAdapter, 'verify', verify_while_source_changes),
            self.assertRaises(IM.ConflictError),
        ):
            self.admit()
        self.assertEqual(self.trial_and_call_counts(), counts_before)
        self.assertEqual(self.link_count(), 0)

    def test_replay_preserves_exact_deadline_after_halt_without_native_or_blob_reads(self):
        first = self.admit()
        self.plans_fixture.plans().select(
            self.owner,
            EXPERIMENT_ID,
            'keep_base',
            ordinal=None,
            expected_generation=self.lineage.frozen['generation'],
            event_key='stop-after-admit-v2',
        )
        with (
            _forbid(ClaudeTrialAdapter, 'verify', 'Replay cannot probe'),
            _forbid(self.assets.blobs, 'read', 'Replay cannot decrypt'),
        ):
            self.assertEqual(self.admit(), first)
        self.assertEqual(self.link_count(), 1)

    def test_proposal_slot_denies_host_admission_before_any_decryption_or_native_probe(self):
        counts_before = self.trial_and_call_counts()
        self.assertIsNotNone(ExperimentAdmission)
        admission = ExperimentAdmission(self.plans_fixture.plans())
        # The neighbouring cell (position xor 1) is the candidate's, not the host's.
        candidate_position = self.baseline_position() ^ 1
        with (
            _forbid(self.assets.blobs, 'read', 'Unavailable candidate cannot decrypt'),
            _forbid(ClaudeTrialAdapter, 'verify', 'Unavailable candidate cannot probe'),
        ):
            with self.assertRaisesRegex(PermissionError, 'candidate_execution_unavailable'):
                admission.admit(
                    self.owner,
                    EXPERIMENT_ID,
                    self.lineage.comparison['id'],
                    candidate_position,
                    expected_generation=self.lineage.frozen['generation'],
                    event_key='unavailable-candidate-admission',
                )
        self.assertEqual(self.trial_and_call_counts(), counts_before)
        self.assertEqual(self.link_count(), 0)


if __name__ == '__main__':
    unittest.main()
