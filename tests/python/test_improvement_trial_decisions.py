"""Owner verdicts recorded against the product of a finished trial.

A verdict names the exact output hash, contract hash and generation it was given for. All data
here is made up and no engine is started, so nothing counts as real business evidence. The
verdict log only grows; writing to it never alters the trial's run record or the call ledger.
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
DECISIONS_TABLE = 'improvement_trial_owner_decisions'
# The two status-bearing tables key their rows by different columns.
ROW_KEY_COLUMN = {'improvement_trials': 'id', 'improvement_trial_attempts': 'trial_id'}

MARK_TRIAL_COMPLETED = (
    "UPDATE improvement_trials SET status='completed',generation=generation+1 WHERE id=?"
)
MARK_ATTEMPT_COMPLETED = (
    "UPDATE improvement_trial_attempts SET status='completed',lease_token=NULL,lease_until=NULL "
    'WHERE trial_id=? AND attempt=1'
)
ABORT_DECISION_EVENT = (
    'CREATE TRIGGER fail_owner_decision_event BEFORE INSERT ON improvement_events '
    "WHEN NEW.operation='trial_owner_decision' BEGIN SELECT RAISE(ABORT,'synthetic_failure'); END"
)
SWALLOW_GENERATION_BUMP = (
    'CREATE TRIGGER ignore_owner_generation BEFORE UPDATE OF generation ON improvement_trials '
    'BEGIN SELECT RAISE(IGNORE); END'
)
VERDICT_CYCLE = ('pass', 'fail', 'unknown')


class OwnerRulingTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            decisions_module, 'Protected owner decision history is not implemented'
        )
        self.base = fixtures.TrialStoreTests()
        self.base.setUp()
        self.trials = self.base.trials
        self.rs = self.base.rs
        self.owner = self.base.owner
        self.decisions = decisions_module.OwnerDecisionStore(self.trials)

    # -- building a judged trial ---------------------------------------------------------

    def complete_trial(self):
        """Drive a trial until it holds a product, then flip it to completed with plain SQL.

        The finish step is not wired yet, so the test plays the host's part. No model runs.
        """
        trial, lease_token, product, _ = self.base.product_trace()
        trial_id = trial['trial_id']
        staged = self.trials.stage_evaluation(
            self.owner,
            trial_id,
            expected_generation=trial['generation'],
            lease_token=lease_token,
        )
        self.base.ledger.settle(staged['attempts'][0]['call_id'], 'ok')
        with self.rs._Tx(self.rs) as conn:
            conn.execute(MARK_TRIAL_COMPLETED, (trial_id,))
            conn.execute(MARK_ATTEMPT_COMPLETED, (trial_id,))
        self.trial = self.trials.get(self.owner, trial_id)
        self.output_hash = fixtures.fixtures.digest(product.decode('utf-8'))
        return self.trial

    def pinned_contract(self):
        return self.base.request['pins']['contract_hash']

    def decide(self, *, principal=None, key='owner-decision-0001', **changes):
        """Record one verdict; by default a passing one on the current product."""
        payload = dict(
            attempt=1,
            criterion_id='content',
            verdict='pass',
            output_hash=self.output_hash,
            contract_hash=self.pinned_contract(),
            expected_generation=self.trial['generation'],
        )
        payload.update(changes)
        who = principal if principal is not None else self.owner
        return self.decisions.record(who, self.trial['trial_id'], event_key=key, **payload)

    # -- reading state back ------------------------------------------------------------

    def history(self):
        return self.decisions.decisions(self.owner, self.trial['trial_id'], 1)

    def stored_decisions(self):
        with self.rs._conn() as conn:
            return conn.execute(f'SELECT COUNT(*) FROM {DECISIONS_TABLE}').fetchone()[0]

    def live_generation(self):
        return self.trials.get(self.owner, self.trial['trial_id'])['generation']

    def force_status(self, table, status):
        sql = f'UPDATE {table} SET status=? WHERE {ROW_KEY_COLUMN[table]}=?'
        with self.rs._Tx(self.rs) as conn:
            conn.execute(sql, (status, self.trial['trial_id']))

    def install_trigger(self, ddl):
        with self.rs._conn() as conn:
            conn.execute(ddl)

    def blob_path(self, content_hash):
        return self.trials.blobs._path(self.owner.brain_id, content_hash)

    # -- tests -------------------------------------------------------------------------

    def test_verdict_on_exact_product_is_typed_and_leaves_run_and_ledger_alone(self):
        trial = self.complete_trial()
        ledger_snapshot = self.base.ledger.rows()
        targets_snapshot = self.base.assets.targets(self.owner)

        decision = self.decide()
        contract = self.pinned_contract()
        self.assertEqual(decision['actor'], self.owner.by)
        self.assertEqual(decision['generation'], trial['generation'] + 1)
        self.assertEqual(decision['case_id'], 'case-1')
        expected_entry = IE.OwnerDecision('case-1', 'content', self.output_hash, contract, 'pass')
        self.assertEqual(self.history(), (expected_entry,))
        self.assertEqual(decision['contract_hash'], contract)

        # The verdict is bookkeeping only: run state, ledger and targets stay put.
        after = self.trials.get(self.owner, trial['trial_id'])
        self.assertEqual(after['status'], 'completed')
        self.assertEqual(after['attempts'], trial['attempts'])
        self.assertEqual(self.base.ledger.rows(), ledger_snapshot)
        self.assertEqual(self.base.assets.targets(self.owner), targets_snapshot)

    def test_other_brain_agent_and_lookalike_owner_are_refused_both_ways(self):
        self.complete_trial()
        brain = self.owner.brain_id
        lookalike = SimpleNamespace(kind='owner', id='owner', brain_id=brain, by='owner:forged')
        intruders = (self.base.other, Principal('agent', 'owner', brain), lookalike)
        for intruder in intruders:
            with (
                self.subTest(principal=type(intruder).__name__),
                self.assertRaises(PermissionError),
            ):
                self.decide(principal=intruder)
            with self.assertRaises(PermissionError):
                self.decisions.decisions(intruder, self.trial['trial_id'], 1)
        self.assertEqual(self.stored_decisions(), 0)

    def test_bad_pins_criteria_or_identity_write_nothing(self):
        self.complete_trial()
        bad_changes = [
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
        ]
        for number, change in enumerate(bad_changes):
            with self.subTest(changed=change), self.assertRaises((ValueError, PermissionError)):
                self.decide(key=f'invalid-decision-{number:04d}', **change)
        self.assertEqual(self.stored_decisions(), 0)
        self.assertEqual(self.live_generation(), self.trial['generation'])

    def test_verdicts_wait_until_evaluation_and_attempt_are_finished(self):
        self.complete_trial()
        for table, busy_status in (
            ('improvement_trials', 'evaluating'),
            ('improvement_trial_attempts', 'running'),
        ):
            self.force_status(table, busy_status)
            with self.assertRaises(IM.ConflictError):
                self.decide()
            self.force_status(table, 'completed')
        self.assertEqual(self.stored_decisions(), 0)

    def test_cancelled_trial_without_product_cannot_be_judged(self):
        pending = self.base.reserve()
        self.trial = self.trials.cancel(
            self.owner,
            pending['trial_id'],
            expected_generation=pending['generation'],
            event_key='cancel-without-product',
        )
        self.output_hash = ZERO_HASH
        with self.assertRaises(PermissionError):
            self.decide()

    def test_tampered_blob_bytes_block_a_verdict_despite_matching_hash_row(self):
        self.complete_trial()
        # Swap the stored product bytes for those of another product; the hash row stays.
        other_hash = self.trials.blobs.write(self.owner.brain_id, b'Synthetic different product')
        self.blob_path(self.output_hash).write_bytes(self.blob_path(other_hash).read_bytes())
        with self.assertRaises(AssetUnavailable):
            self.decide()
        self.assertEqual(self.stored_decisions(), 0)

    def test_log_only_grows_and_its_order_decides_the_latest_verdict(self):
        self.complete_trial()
        start = self.trial['generation']
        given = []
        for step in range(12):
            verdict = VERDICT_CYCLE[step % len(VERDICT_CYCLE)]
            outcome = self.decide(
                key=f'decision-history-{step:04d}',
                verdict=verdict,
                expected_generation=start + step,
            )
            given.append(verdict)
            self.assertEqual(outcome['generation'], start + step + 1)
        self.assertEqual([entry.verdict for entry in self.history()], given)

        # Rows in the log can be neither rewritten nor removed.
        tamper_statements = (
            f"UPDATE {DECISIONS_TABLE} SET verdict='pass' WHERE id=1",
            f'DELETE FROM {DECISIONS_TABLE} WHERE id=1',
        )
        with self.rs._Tx(self.rs) as conn:
            for statement in tamper_statements:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)

    def test_same_key_replays_after_newer_verdicts_and_refuses_a_changed_payload(self):
        self.complete_trial()
        original = self.decide()
        self.decide(
            key='later-owner-decision', verdict='fail', expected_generation=original['generation']
        )
        self.assertEqual(self.decide(), original)
        with self.assertRaises(IM.ConflictError):
            self.decide(verdict='fail')
        self.assertEqual(self.stored_decisions(), 2)

    def run_twice_in_parallel(self, job):
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(job, range(2)))

    def test_two_identical_calls_at_once_store_a_single_row(self):
        self.complete_trial()
        first, second = self.run_twice_in_parallel(lambda _: self.decide())
        self.assertEqual(first, second)
        self.assertEqual(self.stored_decisions(), 1)

    def test_two_different_calls_on_one_generation_let_only_one_win(self):
        self.complete_trial()

        def attempt(number):
            try:
                return self.decide(key=f'parallel-decision-{number:04d}')
            except IM.ConflictError:
                return 'stale'

        outcomes = self.run_twice_in_parallel(attempt)
        self.assertEqual(outcomes.count('stale'), 1)
        self.assertEqual(self.stored_decisions(), 1)

    def test_failed_event_insert_undoes_row_and_generation_bump(self):
        self.complete_trial()
        self.install_trigger(ABORT_DECISION_EVENT)
        with self.assertRaises(sqlite3.IntegrityError):
            self.decide()
        self.assertEqual(self.stored_decisions(), 0)
        self.assertEqual(self.live_generation(), self.trial['generation'])

    def test_generation_bump_that_hits_no_row_aborts_the_verdict(self):
        self.complete_trial()
        self.install_trigger(SWALLOW_GENERATION_BUMP)
        with self.assertRaises(IM.ConflictError):
            self.decide()
        self.assertEqual(self.stored_decisions(), 0)

    def test_deleted_blob_keeps_log_and_replay_but_blocks_new_verdicts(
        self,
    ):
        self.complete_trial()
        original = self.decide()
        self.blob_path(self.output_hash).unlink()

        # Replaying is answered from the log, so the missing blob does not matter here.
        self.assertEqual(self.decide(), original)
        latest = self.history()[0]
        self.assertEqual((latest.output_hash, latest.verdict), (self.output_hash, 'pass'))

        # A fresh verdict must see the product itself, and it is gone.
        with self.assertRaises(AssetUnavailable):
            self.decide(key='new-decision-no-blob', expected_generation=original['generation'])
        self.assertEqual(self.stored_decisions(), 1)

    def test_store_without_schema_refuses_and_does_not_create_one(self):
        from improvement_blobs import RevisionBlobs
        from resonance_store import GoalStore

        empty_goals = GoalStore(self.base.root / 'fresh.sqlite3')
        empty_assets = IM.ImprovementStore(
            empty_goals, RevisionBlobs(self.base.root / 'fresh-assets')
        )
        empty_decisions = decisions_module.OwnerDecisionStore(type(self.trials)(empty_assets))

        with self.assertRaises(PermissionError):
            empty_decisions.decisions(self.owner, 'missing-trial', 1)
        with self.assertRaises(PermissionError):
            empty_decisions.record(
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
        # Neither call may have created the schema as a side effect.
        self.assertEqual(IM._schema_version(empty_goals), 0)

    def test_actor_column_names_whichever_owner_actually_signed_in(self):
        self.complete_trial()
        co_owner = Principal('owner', 'second-owner', self.owner.brain_id)
        decision = self.decide(principal=co_owner)
        self.assertEqual(decision['actor'], 'owner:second-owner')
        with self.rs._conn() as conn:
            row_actor = conn.execute(f'SELECT actor FROM {DECISIONS_TABLE}').fetchone()
            event_row = conn.execute(
                "SELECT actor FROM improvement_events WHERE operation='trial_owner_decision'"
            ).fetchone()
        self.assertEqual(row_actor[0], co_owner.by)
        self.assertEqual(event_row[0], co_owner.by)

    def test_verdicts_planted_in_answer_or_result_are_ignored(self):
        cases = self.base.cases
        request = self.base.request
        with self.rs._conn() as conn:
            seed_case = cases._case(
                conn, self.owner.brain_id, request['case_set_id'], request['case_id']
            )
        fake_verdict = {
            'case_id': 'forged-case',
            'criterion_id': 'content',
            'output_hash': ZERO_HASH,
            'contract_hash': request['pins']['contract_hash'],
            'verdict': 'pass',
            'actor': 'owner',
        }
        planted_case = {
            'id': 'forged-case',
            'family_key': 'forged-family',
            'split': 'tuning',
            'task': 'Synthetic untrusted owner claim',
            'snapshot_ids': [seed_case['snapshot_ids'][0]],
            'answer': {'owner_decisions': [fake_verdict]},
            'evaluator_refs': [],
        }
        # First hiding place: the expected answer of the case the trial runs on.
        planted_set = cases.put_case_set(
            self.owner, [planted_case], 9, event_key='forged-answer-case-set'
        )
        request['case_set_id'] = planted_set['case_set_id']
        request['case_id'] = 'forged-case'
        request['pins']['case_set_hash'] = planted_set['manifest_hash']
        self.complete_trial()

        # Second hiding place: the attempt's stored result.
        planted_result = json.dumps({'owner_decisions': [fake_verdict], 'actor': 'owner'})
        with self.rs._Tx(self.rs) as conn:
            conn.execute(
                'UPDATE improvement_trial_attempts SET result_json=? WHERE trial_id=?',
                (planted_result, self.trial['trial_id']),
            )

        self.assertEqual(self.history(), ())
        self.decide()
        self.assertEqual(self.history()[0].case_id, 'forged-case')


if __name__ == '__main__':
    unittest.main()
