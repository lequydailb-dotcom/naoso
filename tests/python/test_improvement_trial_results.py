"""Host evaluation and call settlement stay atomic; no model is ever run."""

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


class TrialResultTests(unittest.TestCase):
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
        self.usage_patch = patch(
            'improvement_usage.trial_usage', side_effect=self.consumption_snapshot
        )
        self.usage_patch.start()
        self.addCleanup(self.usage_patch.stop)

    def consumption_snapshot(self, experiment, trial):
        return {**copy.deepcopy(self.usage), 'experiment_id': experiment, 'trial_id': trial}

    def staged(self, *, supported=False):
        if supported:
            agreement = self.f.cases.get_contract(self.f.owner, self.contract_id())['contract']
            agreement['evaluator'] = dict(EVAL.EVALUATOR_PIN)
            anchored = self.f.cases.put_contract(
                self.f.owner, agreement, event_key='host-evaluator-contract'
            )
            self.f.request['pins']['contract_hash'] = anchored['manifest_hash']
        trial, token, plain, _ = self.f.product_trace()
        trial = self.f.trials.stage_evaluation(
            self.f.owner,
            trial['trial_id'],
            expected_generation=trial['generation'],
            lease_token=token,
        )
        return trial, token, plain

    def contract_id(self):
        with self.f.rs._conn() as conn:
            return conn.execute(
                'SELECT id FROM improvement_contracts WHERE manifest_hash=?',
                (self.f.request['pins']['contract_hash'],),
            ).fetchone()[0]

    def guard(self):
        req = self.f.request
        return {
            'scope_hash': req['pins']['scope_hash'],
            'grant_hash': req['pins']['grant_hash'],
            'engine_config_hash': req['pins']['engine_config_hash'],
            'baseline_context_hash': req['baseline_context_hash'],
            'target_generations': req['target_generations'],
        }

    def finish(self, trial, token, **changes):
        return self.results.finish(
            self.f.owner,
            trial['trial_id'],
            expected_generation=trial['generation'],
            lease_token=token,
            capability_hash='d' * 64,
            live_guard=changes.pop('live_guard', self.guard),
            checker_registry={},
            **changes,
        )

    def test_terminal_execution_retains_failed_receipt_and_unknown_evidence_in_encrypted_result(
        self,
    ):
        trial, token, plain = self.staged()
        active = self.finish(trial, token)
        self.assertEqual(active['status'], 'completed')
        summary = self.results.read(self.f.owner, trial['trial_id'], 1)
        self.assertEqual(
            summary['verdict'], 'fail'
        )  # This synthetic storage receipt is incomplete on purpose.
        self.assertEqual(summary['evaluation']['reason'], 'unsupported_evaluator')
        self.assertEqual(summary['artifact_hash'], fixtures.fixtures.digest(plain.decode()))
        self.assertEqual(summary['usage']['coverage']['status'], 'partial')
        self.assertEqual(self.f.ledger.get(trial['attempts'][0]['call_id'])['status'], 'ok')
        self.assertTrue(any(row['verdict'] == 'unknown' for row in summary['mandatory']))
        self.assertEqual(
            next(row for row in summary['mandatory'] if row['id'] == 'actual_reasoning')['verdict'],
            'unknown',
        )
        with self.f.rs._conn() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute('DELETE FROM improvement_trial_results')
            stored = conn.execute('SELECT result_json FROM improvement_trial_attempts').fetchone()[
                0
            ]
            self.assertNotIn('unsupported_evaluator', stored)
        with self.assertRaises(PermissionError):
            self.results.read(self.f.other, trial['trial_id'], 1)

    def test_guard_is_mandatory_and_rechecked_after_host_evaluation(self):
        trial, token, _ = self.staged()
        with self.assertRaises((ValueError, PermissionError)):
            self.finish(trial, token, live_guard=None)
        invocations = []

        def withdrawn():
            invocations.append(1)
            return (
                self.guard() if len(invocations) == 1 else {**self.guard(), 'grant_hash': 'f' * 64}
            )

        with self.assertRaises(IM.ConflictError):
            self.finish(trial, token, live_guard=withdrawn)
        self.assertEqual(len(invocations), 2)
        self.assertEqual(self.f.ledger.get(trial['attempts'][0]['call_id'])['status'], 'running')

    def test_result_and_call_settlement_roll_back_together(self):
        trial, token, _ = self.staged()
        with self.f.rs._conn() as conn:
            conn.execute(
                'CREATE TRIGGER injected_result_failure BEFORE UPDATE ON improvement_trial_attempts '
                "WHEN NEW.status='completed' BEGIN SELECT RAISE(ABORT,'injected'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.finish(trial, token)
        self.assertEqual(self.f.ledger.get(trial['attempts'][0]['call_id'])['status'], 'running')
        with self.f.rs._conn() as conn:
            self.assertEqual(
                conn.execute('SELECT COUNT(*) FROM improvement_trial_results').fetchone()[0],
                0,
            )
            conn.execute('DROP TRIGGER injected_result_failure')
        self.assertEqual(self.finish(trial, token)['status'], 'completed')

    def test_changed_output_or_stale_lease_cannot_publish_a_result(self):
        trial, token, _ = self.staged()
        with self.assertRaises(IM.ConflictError):
            self.finish(trial, 'forged-token')
        emitted = (
            self.f.trials.workspace.root
            / trial['trial_id']
            / 'attempt-1'
            / 'outputs'
            / 'answer.json'
        )
        emitted.write_bytes(b'owner changed this output')
        with self.assertRaises(IM.ConflictError):
            self.finish(trial, token)
        self.assertEqual(self.f.ledger.get(trial['attempts'][0]['call_id'])['status'], 'running')

    def test_supported_evaluator_does_not_accept_owner_decisions_from_private_answers(self):
        trial, token, _ = self.staged(supported=True)
        self.finish(trial, token)
        summary = self.results.read(self.f.owner, trial['trial_id'], 1)
        self.assertEqual(summary['evaluation']['mandatory_verdict'], 'pass')
        self.assertEqual(summary['evaluation']['business_verdict'], 'unknown')
        self.assertEqual(summary['verdict'], 'fail')
        self.assertNotIn('private-answer', json.dumps(summary))

    def test_output_changed_during_evaluation_cannot_be_committed(self):
        trial, token, _ = self.staged(supported=True)
        emitted = (
            self.f.trials.workspace.root
            / trial['trial_id']
            / 'attempt-1'
            / 'outputs'
            / 'answer.json'
        )
        initial = EVAL.evaluate_trial

        def validator_modified_emitted(*pos_args, **kw_args):
            outcome = initial(*pos_args, **kw_args)
            emitted.write_bytes(b'changed while the checker ran')
            return outcome

        with (
            patch.object(EVAL, 'evaluate_trial', side_effect=validator_modified_emitted),
            self.assertRaises(IM.ConflictError),
        ):
            self.finish(trial, token)
        with self.f.rs._conn() as conn:
            self.assertEqual(
                conn.execute('SELECT COUNT(*) FROM improvement_trial_results').fetchone()[0],
                0,
            )

    def test_cancellation_during_evaluation_preserves_cancelled_counted_call(self):
        trial, token, _ = self.staged()
        initial = EVAL.evaluate_trial

        def cancel_while_evaluating(*pos_args, **kw_args):
            self.f.trials.cancel(
                self.f.owner,
                trial['trial_id'],
                expected_generation=trial['generation'],
                event_key='cancel-during-host-check',
            )
            return initial(*pos_args, **kw_args)

        with (
            patch.object(EVAL, 'evaluate_trial', side_effect=cancel_while_evaluating),
            self.assertRaises(IM.ConflictError),
        ):
            self.finish(trial, token)
        self.assertEqual(self.f.trials.get(self.f.owner, trial['trial_id'])['status'], 'cancelled')
        self.assertEqual(
            self.f.ledger.get(trial['attempts'][0]['call_id'])['status'], 'interrupted'
        )

    def test_policy_revocation_during_checker_prevents_publishing(self):
        trial, token, _ = self.staged()
        initial = EVAL.evaluate_trial

        def withdraw_while_evaluating(*pos_args, **kw_args):
            self.f.assets.set_policy(
                self.f.owner, 'off', expected_version=0, event_key='revoke-during-host-check'
            )
            return initial(*pos_args, **kw_args)

        with (
            patch.object(EVAL, 'evaluate_trial', side_effect=withdraw_while_evaluating),
            self.assertRaises(PermissionError),
        ):
            self.finish(trial, token)
        self.assertEqual(self.f.trials.get(self.f.owner, trial['trial_id'])['status'], 'evaluating')

    def test_evaluating_trace_is_frozen_before_unlocked_checker_runs(self):
        trial, token, _ = self.staged()
        initial = EVAL.evaluate_trial

        def append_during_validator(*pos_args, **kw_args):
            with self.f.rs._conn() as conn:
                series = conn.execute(
                    'SELECT MAX(sequence)+1 FROM improvement_trial_observations'
                ).fetchone()[0]
            parcel = {
                'version': 1,
                'sequence': series,
                'type': 'worker_error',
                'reason': 'injected_after_complete',
                'error_type': 'RuntimeError',
            }
            with self.assertRaises(IM.ConflictError):
                self.f.trials.append_observation(
                    self.f.owner,
                    trial['trial_id'],
                    parcel,
                    expected_generation=trial['generation'],
                    lease_token=token,
                )
            return initial(*pos_args, **kw_args)

        with patch.object(EVAL, 'evaluate_trial', side_effect=append_during_validator):
            self.assertEqual(self.finish(trial, token)['status'], 'completed')

    def test_owner_recheck_appends_history_without_new_query_or_changing_execution_facts(self):
        trial, token, _ = self.staged(supported=True)
        finished = self.finish(trial, token)
        initial = self.results.read(self.f.owner, trial['trial_id'], 1)
        with self.f.rs._conn() as conn:
            leading_id = conn.execute('SELECT id FROM improvement_trial_results').fetchone()[0]
        ruling = self.f.trials.record_owner_decision(
            self.f.owner,
            trial['trial_id'],
            1,
            'content',
            'pass',
            output_hash=initial['artifact_hash'],
            contract_hash=initial['contract_hash'],
            expected_generation=finished['generation'],
            event_key='confirm-exact-trial-output',
        )
        invocation_prior = self.f.ledger.get(trial['attempts'][0]['call_id'])
        settings = {
            'expected_generation': ruling['generation'],
            'event_key': 'recheck-owner-accepted-output',
            'checker_registry': {},
        }
        updated = self.results.reevaluate(self.f.owner, trial['trial_id'], 1, **settings)
        self.assertEqual(
            updated, self.results.reevaluate(self.f.owner, trial['trial_id'], 1, **settings)
        )
        newest = self.results.read(self.f.owner, trial['trial_id'], 1)
        self.assertEqual(newest['evaluation']['business_verdict'], 'pass')
        self.assertEqual(newest['mandatory'], initial['mandatory'])
        self.assertEqual(newest['execution_status'], initial['execution_status'])
        self.assertEqual(newest['previous_result_id'], leading_id)
        self.assertEqual(
            self.results.read(self.f.owner, trial['trial_id'], 1, result_id=leading_id), initial
        )
        self.assertEqual(self.f.ledger.get(trial['attempts'][0]['call_id']), invocation_prior)
        with self.f.rs._conn() as conn:
            self.assertEqual(
                conn.execute('SELECT COUNT(*) FROM improvement_trial_results').fetchone()[0],
                2,
            )
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM agent_calls').fetchone()[0], 1)

    def test_new_owner_decision_during_recheck_invalidates_publication(self):
        trial, token, _ = self.staged(supported=True)
        finished = self.finish(trial, token)
        initial = self.results.read(self.f.owner, trial['trial_id'], 1)
        assess = EVAL.evaluate_trial

        def new_ruling(*pos_args, **kw_args):
            self.f.trials.record_owner_decision(
                self.f.owner,
                trial['trial_id'],
                1,
                'content',
                'fail',
                output_hash=initial['artifact_hash'],
                contract_hash=initial['contract_hash'],
                expected_generation=finished['generation'],
                event_key='decision-during-recheck',
            )
            return assess(*pos_args, **kw_args)

        with (
            patch.object(EVAL, 'evaluate_trial', side_effect=new_ruling),
            self.assertRaises(IM.ConflictError),
        ):
            self.results.reevaluate(
                self.f.owner,
                trial['trial_id'],
                1,
                expected_generation=finished['generation'],
                event_key='recheck-stale-owner-history',
                checker_registry={},
            )
        with self.f.rs._conn() as conn:
            self.assertEqual(
                conn.execute('SELECT COUNT(*) FROM improvement_trial_results').fetchone()[0],
                1,
            )


if __name__ == '__main__':
    unittest.main()
