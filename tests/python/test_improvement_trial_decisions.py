"""The owner's own verdicts on a finished trial's product.

Each decision is tied to the exact output, contract and generation it judged. Records are
synthetic: no engine runs and nothing here is real business evidence. Decisions form an
append-only history that never touches the trial's execution record or the call ledger.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import test_improvement_trials as fixtures
import improvement_evaluation as IE
import improvement_store as IM
from improvement_blobs import AssetUnavailable
from resonance_store import Principal

if importlib.util.find_spec('improvement_trial_decisions'):
    import improvement_trial_decisions as decisions_module
else:
    decisions_module = None

ZERO_HASH = '0' * 64
# Status columns live under a different key column in each table.
TABLE_KEY = {'improvement_trials': 'id', 'improvement_trial_attempts': 'trial_id'}


class OwnerRulingTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            decisions_module, 'Protected owner decision history is not implemented'
        )
        self.store_case = fixtures.TrialStoreTests()
        self.store_case.setUp()
        self.trials = self.store_case.trials
        self.rs = self.store_case.rs
        self.owner = self.store_case.owner
        self.other = self.store_case.other
        self.decisions = decisions_module.OwnerDecisionStore(self.trials)

    def _finished_trial(self):
        """Run a trial up to a stored product, then mark it completed by hand."""
        trial, token, output, _ = self.store_case.product_trace()
        staged = self.trials.stage_evaluation(
            self.owner,
            trial['trial_id'],
            expected_generation=trial['generation'],
            lease_token=token,
        )
        self.store_case.ledger.settle(staged['attempts'][0]['call_id'], 'ok')
        # Until finish is wired in, the host stands in for it with direct SQL. No model runs.
        with self.rs._Tx(self.rs) as conn:
            conn.execute(
                "UPDATE improvement_trials SET status='completed',generation=generation+1 WHERE id=?",
                (trial['trial_id'],),
            )
            conn.execute(
                "UPDATE improvement_trial_attempts SET status='completed',lease_token=NULL,lease_until=NULL "
                'WHERE trial_id=? AND attempt=1',
                (trial['trial_id'],),
            )
        self.trial = self.trials.get(self.owner, trial['trial_id'])
        self.output_hash = fixtures.fixtures.digest(output.decode('utf-8'))
        return self.trial

    def _record(self, *, principal=None, key='owner-decision-0001', **overrides):
        fields = {
            'attempt': 1,
            'criterion_id': 'content',
            'verdict': 'pass',
            'output_hash': self.output_hash,
            'contract_hash': self._contract_hash(),
            'expected_generation': self.trial['generation'],
            **overrides,
        }
        return self.decisions.record(
            principal or self.owner, self.trial['trial_id'], event_key=key, **fields
        )

    def _contract_hash(self):
        return self.store_case.request['pins']['contract_hash']

    def _history(self):
        return self.decisions.decisions(self.owner, self.trial['trial_id'], 1)

    def _decision_count(self):
        with self.rs._conn() as conn:
            return conn.execute(
                'SELECT COUNT(*) FROM improvement_trial_owner_decisions'
            ).fetchone()[0]

    def _current_generation(self):
        return self.trials.get(self.owner, self.trial['trial_id'])['generation']

    def _set_status(self, table, status):
        with self.rs._Tx(self.rs) as conn:
            conn.execute(
                f'UPDATE {table} SET status=? WHERE {TABLE_KEY[table]}=?',
                (status, self.trial['trial_id']),
            )

    def _add_trigger(self, sql):
        with self.rs._conn() as conn:
            conn.execute(sql)

    def test_exact_product_decision_is_typed_and_does_not_change_execution_or_ledger(self):
        trial = self._finished_trial()
        ledger_before = self.store_case.ledger.rows()
        targets_before = self.store_case.assets.targets(self.owner)
        decision = self._record()
        self.assertEqual(decision['actor'], self.owner.by)
        self.assertEqual(decision['generation'], trial['generation'] + 1)
        self.assertEqual(decision['case_id'], 'case-1')
        contract_hash = self._contract_hash()
        self.assertEqual(
            self._history(),
            (IE.OwnerDecision('case-1', 'content', self.output_hash, contract_hash, 'pass'),),
        )
        self.assertEqual(decision['contract_hash'], contract_hash)
        # Judging the product must leave the execution side exactly as it was.
        current = self.trials.get(self.owner, trial['trial_id'])
        self.assertEqual(current['status'], 'completed')
        self.assertEqual(current['attempts'], trial['attempts'])
        self.assertEqual(self.store_case.ledger.rows(), ledger_before)
        self.assertEqual(self.store_case.assets.targets(self.owner), targets_before)

    def test_foreign_brain_agent_and_fabricated_owner_cannot_read_or_record(self):
        self._finished_trial()
        forged_owner = SimpleNamespace(
            kind='owner', id='owner', brain_id=self.owner.brain_id, by='owner:forged'
        )
        outsiders = (self.other, Principal('agent', 'owner', self.owner.brain_id), forged_owner)
        for principal in outsiders:
            with (
                self.subTest(principal=type(principal).__name__),
                self.assertRaises(PermissionError),
            ):
                self._record(principal=principal)
            with self.assertRaises(PermissionError):
                self.decisions.decisions(principal, self.trial['trial_id'], 1)
        self.assertEqual(self._decision_count(), 0)

    def test_stale_pins_wrong_criterion_and_invalid_identity_leave_no_history(self):
        self._finished_trial()
        invalid_overrides = (
            {'output_hash': ZERO_HASH},
            {'contract_hash': ZERO_HASH},
            {'criterion_id': 'shape'},
            {'criterion_id': 'missing'},
            {'expected_generation': self.trial['generation'] - 1},
            {'expected_generation': True},
            {'attempt': True},
            {'attempt': 2},
            {'verdict': 'approved'},
            {'output_hash': 'bad'},
        )
        for index, overrides in enumerate(invalid_overrides):
            with self.subTest(changed=overrides), self.assertRaises((ValueError, PermissionError)):
                self._record(key=f'invalid-decision-{index:04d}', **overrides)
        self.assertEqual(self._decision_count(), 0)
        self.assertEqual(self._current_generation(), self.trial['generation'])

    def test_live_evaluation_and_nonterminal_attempt_cannot_receive_owner_decisions(self):
        self._finished_trial()
        unfinished = (
            ('improvement_trials', 'evaluating'),
            ('improvement_trial_attempts', 'running'),
        )
        for table, status in unfinished:
            self._set_status(table, status)
            with self.assertRaises(IM.ConflictError):
                self._record()
            self._set_status(table, 'completed')
        self.assertEqual(self._decision_count(), 0)

    def test_cancelled_without_artifact_has_no_confirmable_product(self):
        reserved = self.store_case.reserve()
        self.trial = self.trials.cancel(
            self.owner,
            reserved['trial_id'],
            expected_generation=reserved['generation'],
            event_key='cancel-without-product',
        )
        self.output_hash = ZERO_HASH
        with self.assertRaises(PermissionError):
            self._record()

    def test_corrupt_blob_cannot_be_confirmed_from_the_metadata_hash_alone(self):
        self._finished_trial()
        blobs = self.trials.blobs
        brain = self.owner.brain_id
        # Overwrite the product's blob file with the bytes of a different product.
        decoy_hash = blobs.write(brain, b'Synthetic different product')
        blobs._path(brain, self.output_hash).write_bytes(
            blobs._path(brain, decoy_hash).read_bytes()
        )
        with self.assertRaises(AssetUnavailable):
            self._record()
        self.assertEqual(self._decision_count(), 0)

    def test_append_only_integer_history_controls_latest_decision(self):
        self._finished_trial()
        expected_verdicts = []
        for step in range(12):
            verdict = ('pass', 'fail', 'unknown')[step % 3]
            decision = self._record(
                key=f'decision-history-{step:04d}',
                verdict=verdict,
                expected_generation=self.trial['generation'] + step,
            )
            expected_verdicts.append(verdict)
            self.assertEqual(decision['generation'], self.trial['generation'] + step + 1)
        self.assertEqual([entry.verdict for entry in self._history()], expected_verdicts)
        # The table itself refuses edits and deletions.
        with self.rs._Tx(self.rs) as conn:
            for statement in (
                "UPDATE improvement_trial_owner_decisions SET verdict='pass' WHERE id=1",
                'DELETE FROM improvement_trial_owner_decisions WHERE id=1',
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)

    def test_replay_is_stable_after_later_decisions_and_conflicting_payload_is_rejected(self):
        self._finished_trial()
        first = self._record()
        self._record(
            key='later-owner-decision', verdict='fail', expected_generation=first['generation']
        )
        self.assertEqual(self._record(), first)
        with self.assertRaises(IM.ConflictError):
            self._record(verdict='fail')
        self.assertEqual(self._decision_count(), 2)

    def test_parallel_identical_replays_create_exactly_one_decision(self):
        self._finished_trial()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self._record(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(self._decision_count(), 1)

    def test_parallel_distinct_decisions_on_one_generation_have_one_winner(self):
        self._finished_trial()

        def submit(index):
            try:
                return self._record(key=f'parallel-decision-{index:04d}')
            except IM.ConflictError:
                return 'stale'

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        self.assertEqual(results.count('stale'), 1)
        self.assertEqual(self._decision_count(), 1)

    def test_event_failure_rolls_back_decision_and_generation_together(self):
        self._finished_trial()
        self._add_trigger(
            'CREATE TRIGGER fail_owner_decision_event BEFORE INSERT ON improvement_events '
            "WHEN NEW.operation='trial_owner_decision' BEGIN SELECT RAISE(ABORT,'synthetic_failure'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self._record()
        self.assertEqual(self._decision_count(), 0)
        self.assertEqual(self._current_generation(), self.trial['generation'])

    def test_generation_update_must_affect_exactly_one_row_or_history_rolls_back(self):
        self._finished_trial()
        self._add_trigger(
            'CREATE TRIGGER ignore_owner_generation BEFORE UPDATE OF generation ON improvement_trials '
            'BEGIN SELECT RAISE(IGNORE); END'
        )
        with self.assertRaises(IM.ConflictError):
            self._record()
        self.assertEqual(self._decision_count(), 0)

    def test_history_and_original_replay_survive_missing_blob_without_fabricating_new_evidence(
        self,
    ):
        self._finished_trial()
        first = self._record()
        self.trials.blobs._path(self.owner.brain_id, self.output_hash).unlink()
        # The replay comes from history, so it still works without the blob...
        self.assertEqual(self._record(), first)
        history = self._history()
        self.assertEqual((history[0].output_hash, history[0].verdict), (self.output_hash, 'pass'))
        # ...but a new decision needs the product itself, which is gone.
        with self.assertRaises(AssetUnavailable):
            self._record(key='new-decision-no-blob', expected_generation=first['generation'])
        self.assertEqual(self._decision_count(), 1)

    def test_absent_schema_reads_and_record_attempts_do_not_initialize_it(self):
        from improvement_blobs import RevisionBlobs
        from resonance_store import GoalStore

        fresh_goals = GoalStore(self.store_case.root / 'fresh.sqlite3')
        fresh_assets = IM.ImprovementStore(
            fresh_goals, RevisionBlobs(self.store_case.root / 'fresh-assets')
        )
        fresh_decisions = decisions_module.OwnerDecisionStore(type(self.trials)(fresh_assets))
        with self.assertRaises(PermissionError):
            fresh_decisions.decisions(self.owner, 'missing-trial', 1)
        with self.assertRaises(PermissionError):
            fresh_decisions.record(
                self.owner,
                'missing-trial',
                1,
                'content',
                'pass',
                output_hash=ZERO_HASH,
                contract_hash=ZERO_HASH,
                expected_generation=1,
                event_key='missing-schema-decision',
            )
        self.assertEqual(IM._schema_version(fresh_goals), 0)

    def test_actor_is_the_authenticated_owner_even_when_another_owner_appends(self):
        self._finished_trial()
        second_owner = Principal('owner', 'second-owner', self.owner.brain_id)
        decision = self._record(principal=second_owner)
        self.assertEqual(decision['actor'], 'owner:second-owner')
        with self.rs._conn() as conn:
            stored_actor = conn.execute(
                'SELECT actor FROM improvement_trial_owner_decisions'
            ).fetchone()
            event_actor = conn.execute(
                "SELECT actor FROM improvement_events WHERE operation='trial_owner_decision'"
            ).fetchone()
        self.assertEqual(stored_actor[0], second_owner.by)
        self.assertEqual(event_actor[0], second_owner.by)

    def test_model_answer_and_result_claims_never_become_owner_decisions(self):
        cases = self.store_case.cases
        request = self.store_case.request
        with self.rs._conn() as conn:
            existing_case = cases._case(
                conn, self.owner.brain_id, request['case_set_id'], request['case_id']
            )
            snapshot_id = existing_case['snapshot_ids'][0]
        forged_decision = {
            'case_id': 'forged-case',
            'criterion_id': 'content',
            'output_hash': ZERO_HASH,
            'contract_hash': request['pins']['contract_hash'],
            'verdict': 'pass',
            'actor': 'owner',
        }
        # Plant the forged decision in the case's expected answer...
        forged_set = cases.put_case_set(
            self.owner,
            [
                {
                    'id': 'forged-case',
                    'family_key': 'forged-family',
                    'split': 'tuning',
                    'task': 'Synthetic untrusted owner claim',
                    'snapshot_ids': [snapshot_id],
                    'answer': {'owner_decisions': [forged_decision]},
                    'evaluator_refs': [],
                }
            ],
            9,
            event_key='forged-answer-case-set',
        )
        request['case_set_id'] = forged_set['case_set_id']
        request['case_id'] = 'forged-case'
        request['pins']['case_set_hash'] = forged_set['manifest_hash']
        self._finished_trial()
        # ...and in the stored result as well.
        forged_result = {'owner_decisions': [forged_decision], 'actor': 'owner'}
        with self.rs._Tx(self.rs) as conn:
            conn.execute(
                'UPDATE improvement_trial_attempts SET result_json=? WHERE trial_id=?',
                (json.dumps(forged_result), self.trial['trial_id']),
            )
        self.assertEqual(self._history(), ())
        self._record()
        self.assertEqual(self._history()[0].case_id, 'forged-case')


if __name__ == '__main__':
    unittest.main()
