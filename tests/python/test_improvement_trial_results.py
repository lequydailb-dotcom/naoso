"""Finishing a trial on the host: evaluation, result row and call settlement commit together.

No model runs here. The trial store fixture fakes a finished product trace, and these
tests poke at the moment between staging and publishing to make sure a half-written
result can never appear.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib.util
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_improvement_trials as fixtures
import improvement_store as IM
import improvement_evaluation as EVAL

if importlib.util.find_spec('improvement_trial_results'):
    import improvement_trial_results as RESULTS
else:
    RESULTS = None

COUNT_RESULTS = 'SELECT COUNT(*) FROM improvement_trial_results'


class TrialResultTests(unittest.TestCase):
    # setUp, f, results, usage, staged and finish are reused by other test files.
    def setUp(self):
        self.assertIsNotNone(RESULTS, 'Host trial finalization is not implemented')
        self.f = fixtures.TrialStoreTests()
        self.f.setUp()
        self.results = RESULTS.TrialResults(self.f.trials)
        self.usage = {
            'experiment_id': 'experiment-1',
            'trial_id': None,
            'coverage': {'status': 'partial'},
            'requests': None,
        }
        usage_stub = patch('improvement_usage.trial_usage', side_effect=self._usage_for)
        usage_stub.start()
        self.addCleanup(usage_stub.stop)

    def _usage_for(self, experiment, trial):
        snapshot = copy.deepcopy(self.usage)
        snapshot.update(experiment_id=experiment, trial_id=trial)
        return snapshot

    # ---- fixture helpers -------------------------------------------------

    def _pinned_contract_id(self):
        pinned_hash = self.f.request['pins']['contract_hash']
        with self.f.rs._conn() as connection:
            row = connection.execute(
                'SELECT id FROM improvement_contracts WHERE manifest_hash=?', (pinned_hash,)
            ).fetchone()
        return row[0]

    def _pin_host_evaluator(self):
        """Swap the request's contract for one whose evaluator the host supports."""
        owner = self.f.owner
        contract = self.f.cases.get_contract(owner, self._pinned_contract_id())['contract']
        contract['evaluator'] = dict(EVAL.EVALUATOR_PIN)
        stored = self.f.cases.put_contract(owner, contract, event_key='host-evaluator-contract')
        self.f.request['pins']['contract_hash'] = stored['manifest_hash']

    def staged(self, *, supported=False):
        """Return (trial, lease token, raw output) for a trial waiting to be evaluated."""
        if supported:
            self._pin_host_evaluator()
        trial, lease, raw, _ = self.f.product_trace()
        staged_trial = self.f.trials.stage_evaluation(
            self.f.owner,
            trial['trial_id'],
            expected_generation=trial['generation'],
            lease_token=lease,
        )
        return staged_trial, lease, raw

    def _live_guard(self):
        pins = self.f.request['pins']
        return {
            'scope_hash': pins['scope_hash'],
            'grant_hash': pins['grant_hash'],
            'engine_config_hash': pins['engine_config_hash'],
            'baseline_context_hash': self.f.request['baseline_context_hash'],
            'target_generations': self.f.request['target_generations'],
        }

    def finish(self, trial, lease, **changes):
        guard = changes.pop('live_guard', self._live_guard)
        return self.results.finish(
            self.f.owner,
            trial['trial_id'],
            expected_generation=trial['generation'],
            lease_token=lease,
            capability_hash='d' * 64,
            live_guard=guard,
            checker_registry={},
            **changes,
        )

    def _report(self, trial, **extra):
        return self.results.read(self.f.owner, trial['trial_id'], 1, **extra)

    def _call_status(self, trial):
        return self._call(trial)['status']

    def _call(self, trial):
        return self.f.ledger.get(trial['attempts'][0]['call_id'])

    def _count(self, sql):
        with self.f.rs._conn() as connection:
            return connection.execute(sql).fetchone()[0]

    def _answer_file(self, trial):
        attempt_dir = self.f.trials.workspace.root / trial['trial_id'] / 'attempt-1'
        return attempt_dir / 'outputs' / 'answer.json'

    def _during_evaluation(self, side_effect):
        """Patch the evaluator so `side_effect(run_real)` runs in place of each call.

        run_real() calls the real evaluator with the arguments of that call.
        """
        real_evaluate = EVAL.evaluate_trial

        def wrapped(*args, **kwargs):
            return side_effect(lambda: real_evaluate(*args, **kwargs))

        return patch.object(EVAL, 'evaluate_trial', side_effect=wrapped)

    def _owner_decision(self, trial, verdict, report, generation, event_key):
        return self.f.trials.record_owner_decision(
            self.f.owner,
            trial['trial_id'],
            1,
            'content',
            verdict,
            output_hash=report['artifact_hash'],
            contract_hash=report['contract_hash'],
            expected_generation=generation,
            event_key=event_key,
        )

    # ---- tests -----------------------------------------------------------

    def test_unsupported_evaluator_still_completes_with_a_sealed_failing_report(self):
        trial, lease, raw = self.staged()
        finished = self.finish(trial, lease)
        self.assertEqual(finished['status'], 'completed')
        report = self._report(trial)
        # The fixture's storage receipt is incomplete on purpose, so the verdict fails.
        self.assertEqual(report['verdict'], 'fail')
        self.assertEqual(report['evaluation']['reason'], 'unsupported_evaluator')
        self.assertEqual(report['artifact_hash'], fixtures.fixtures.digest(raw.decode()))
        self.assertEqual(report['usage']['coverage']['status'], 'partial')
        self.assertEqual(self._call_status(trial), 'ok')
        mandatory = report['mandatory']
        self.assertTrue(any(row['verdict'] == 'unknown' for row in mandatory))
        reasoning = next(row for row in mandatory if row['id'] == 'actual_reasoning')
        self.assertEqual(reasoning['verdict'], 'unknown')
        with self.f.rs._conn() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute('DELETE FROM improvement_trial_results')
            sealed = connection.execute(
                'SELECT result_json FROM improvement_trial_attempts'
            ).fetchone()[0]
            self.assertNotIn('unsupported_evaluator', sealed)
        with self.assertRaises(PermissionError):
            self.results.read(self.f.other, trial['trial_id'], 1)

    def test_live_guard_is_required_and_checked_again_after_evaluating(self):
        trial, lease, _ = self.staged()
        with self.assertRaises((ValueError, PermissionError)):
            self.finish(trial, lease, live_guard=None)
        guard_calls = []

        def guard_with_revoked_grant_later():
            guard_calls.append(1)
            if len(guard_calls) == 1:
                return self._live_guard()
            return {**self._live_guard(), 'grant_hash': 'f' * 64}

        with self.assertRaises(IM.ConflictError):
            self.finish(trial, lease, live_guard=guard_with_revoked_grant_later)
        self.assertEqual(len(guard_calls), 2)
        self.assertEqual(self._call_status(trial), 'running')

    def test_failed_result_write_also_rolls_back_the_call_settlement(self):
        trial, lease, _ = self.staged()
        with self.f.rs._conn() as connection:
            connection.execute(
                'CREATE TRIGGER injected_result_failure BEFORE UPDATE ON improvement_trial_attempts '
                "WHEN NEW.status='completed' BEGIN SELECT RAISE(ABORT,'injected'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.finish(trial, lease)
        self.assertEqual(self._call_status(trial), 'running')
        self.assertEqual(self._count(COUNT_RESULTS), 0)
        with self.f.rs._conn() as connection:
            connection.execute('DROP TRIGGER injected_result_failure')
        self.assertEqual(self.finish(trial, lease)['status'], 'completed')

    def test_wrong_lease_or_edited_output_blocks_publishing(self):
        trial, lease, _ = self.staged()
        with self.assertRaises(IM.ConflictError):
            self.finish(trial, 'forged-token')
        self._answer_file(trial).write_bytes(b'owner changed this output')
        with self.assertRaises(IM.ConflictError):
            self.finish(trial, lease)
        self.assertEqual(self._call_status(trial), 'running')

    def test_host_evaluator_ignores_decisions_hidden_in_private_answers(self):
        trial, lease, _ = self.staged(supported=True)
        self.finish(trial, lease)
        report = self._report(trial)
        evaluation = report['evaluation']
        self.assertEqual(evaluation['mandatory_verdict'], 'pass')
        self.assertEqual(evaluation['business_verdict'], 'unknown')
        self.assertEqual(report['verdict'], 'fail')
        self.assertNotIn('private-answer', json.dumps(report))

    def test_output_edited_while_checker_runs_is_rejected(self):
        trial, lease, _ = self.staged(supported=True)
        answer = self._answer_file(trial)

        def edit_after_checking(run_real):
            verdict = run_real()
            answer.write_bytes(b'changed while the checker ran')
            return verdict

        with self._during_evaluation(edit_after_checking), self.assertRaises(IM.ConflictError):
            self.finish(trial, lease)
        self.assertEqual(self._count(COUNT_RESULTS), 0)

    def test_cancel_while_checking_keeps_the_call_counted_as_interrupted(self):
        trial, lease, _ = self.staged()

        def cancel_first(run_real):
            self.f.trials.cancel(
                self.f.owner,
                trial['trial_id'],
                expected_generation=trial['generation'],
                event_key='cancel-during-host-check',
            )
            return run_real()

        with self._during_evaluation(cancel_first), self.assertRaises(IM.ConflictError):
            self.finish(trial, lease)
        self.assertEqual(self.f.trials.get(self.f.owner, trial['trial_id'])['status'], 'cancelled')
        self.assertEqual(self._call_status(trial), 'interrupted')

    def test_policy_switched_off_while_checking_stops_the_publish(self):
        trial, lease, _ = self.staged()

        def switch_policy_off(run_real):
            self.f.assets.set_policy(
                self.f.owner, 'off', expected_version=0, event_key='revoke-during-host-check'
            )
            return run_real()

        with self._during_evaluation(switch_policy_off), self.assertRaises(PermissionError):
            self.finish(trial, lease)
        self.assertEqual(self.f.trials.get(self.f.owner, trial['trial_id'])['status'], 'evaluating')

    def test_trace_cannot_grow_once_evaluation_has_started(self):
        trial, lease, _ = self.staged()

        def try_to_append(run_real):
            next_sequence = self._count(
                'SELECT MAX(sequence)+1 FROM improvement_trial_observations'
            )
            late_packet = {
                'version': 1,
                'sequence': next_sequence,
                'type': 'worker_error',
                'reason': 'injected_after_complete',
                'error_type': 'RuntimeError',
            }
            with self.assertRaises(IM.ConflictError):
                self.f.trials.append_observation(
                    self.f.owner,
                    trial['trial_id'],
                    late_packet,
                    expected_generation=trial['generation'],
                    lease_token=lease,
                )
            return run_real()

        with self._during_evaluation(try_to_append):
            self.assertEqual(self.finish(trial, lease)['status'], 'completed')

    def test_recheck_after_owner_decision_adds_history_but_runs_nothing_new(self):
        trial, lease, _ = self.staged(supported=True)
        finished = self.finish(trial, lease)
        first_report = self._report(trial)
        first_result_id = self._count('SELECT id FROM improvement_trial_results')
        decision = self._owner_decision(
            trial, 'pass', first_report, finished['generation'], 'confirm-exact-trial-output'
        )
        call_snapshot = self._call(trial)
        recheck = {
            'expected_generation': decision['generation'],
            'event_key': 'recheck-owner-accepted-output',
            'checker_registry': {},
        }
        rechecked = self.results.reevaluate(self.f.owner, trial['trial_id'], 1, **recheck)
        self.assertEqual(
            rechecked, self.results.reevaluate(self.f.owner, trial['trial_id'], 1, **recheck)
        )
        latest = self._report(trial)
        self.assertEqual(latest['evaluation']['business_verdict'], 'pass')
        self.assertEqual(latest['mandatory'], first_report['mandatory'])
        self.assertEqual(latest['execution_status'], first_report['execution_status'])
        self.assertEqual(latest['previous_result_id'], first_result_id)
        self.assertEqual(self._report(trial, result_id=first_result_id), first_report)
        self.assertEqual(self._call(trial), call_snapshot)
        self.assertEqual(self._count(COUNT_RESULTS), 2)
        self.assertEqual(self._count('SELECT COUNT(*) FROM agent_calls'), 1)

    def test_owner_decision_landing_mid_recheck_blocks_the_new_result(self):
        trial, lease, _ = self.staged(supported=True)
        finished = self.finish(trial, lease)
        first_report = self._report(trial)

        def decide_meanwhile(run_real):
            self._owner_decision(
                trial, 'fail', first_report, finished['generation'], 'decision-during-recheck'
            )
            return run_real()

        with self._during_evaluation(decide_meanwhile), self.assertRaises(IM.ConflictError):
            self.results.reevaluate(
                self.f.owner,
                trial['trial_id'],
                1,
                expected_generation=finished['generation'],
                event_key='recheck-stale-owner-history',
                checker_registry={},
            )
        self.assertEqual(self._count(COUNT_RESULTS), 1)


if __name__ == '__main__':
    unittest.main()
