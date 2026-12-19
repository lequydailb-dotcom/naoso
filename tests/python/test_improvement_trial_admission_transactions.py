"""One owner admission writes qualification, trial, ledger row and events in a single transaction.

The private `_*_in` helpers take an open connection, so a caller can wrap them together with
its own writes. These tests prove that a rollback undoes every piece, that a committed run is
replayed unchanged by the public APIs, and that the helpers refuse connections they do not own.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

SANDBOX = Path(tempfile.mkdtemp(prefix='at-'))
SANDBOX_LAYOUT = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAIN_PATH', 'brain'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
)
for env_name, child in SANDBOX_LAYOUT:
    os.environ[env_name] = str(SANDBOX / child)

import test_improvement_trials as fixtures
import improvement_store as IM
from resonance_store import GoalStore

# Every table an admission may touch; a rollback must leave all of them unchanged.
WATCHED_TABLES = (
    'improvement_qualification',
    'improvement_qualification_claims',
    'improvement_trials',
    'improvement_trial_attempts',
    'agent_calls',
    'improvement_events',
)
NO_SUBPROCESS = 'No native/model calls permitted'


class OwnerAdmissionTransactionTests(unittest.TestCase):
    def setUp(self):
        self.base = fixtures.TrialStoreTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.store = self.base.rs
        self.owner = self.base.owner
        self.cases = self.base.cases
        self.trials = self.base.trials

        self.require_helper(self.cases, '_reserve_qualification_in', 'Qualification')
        self.require_helper(self.trials, '_reserve_in', 'Trial')
        self.require_helper(self.trials, '_recover_in', 'Recovery')

        self.request = copy.deepcopy(self.base.request)
        self.request['case_id'] = 'case-2'

        # Admission is pure bookkeeping: any process spawn would be a bug.
        self.addCleanup(patch.stopall)
        for target in ('subprocess.Popen', 'subprocess.run'):
            patch(target, side_effect=AssertionError(NO_SUBPROCESS)).start()

    def require_helper(self, service, attribute, label):
        self.assertTrue(
            callable(getattr(service, attribute, None)),
            f'{label} transaction helper is missing',
        )

    def table_counts(self):
        with closing(self.store._conn()) as conn:
            counts = {}
            for table in WATCHED_TABLES:
                counts[table] = conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
            return counts

    def reserve_qualification(self, conn, case_set_id, pins, key):
        return self.cases._reserve_qualification_in(
            conn, self.owner, case_set_id, pins, event_key=key
        )

    def admit_both(self, conn):
        """Reserve a qualification and then a trial bound to it, on one connection."""
        request = copy.deepcopy(self.request)
        qualification = self.reserve_qualification(
            conn, request['case_set_id'], request['pins'], 'admission-qualification'
        )
        request['qualification_id'] = qualification['reservation_id']
        trial = self.trials._reserve_in(conn, self.owner, request, event_key='admission-trial')
        return qualification, trial, request

    def record_recovery_event(self, conn, result):
        self.base.assets._event(
            conn, self.owner, 'owner-recovery-atomic', 'owner_trial_recover', {}, result
        )

    def ledger_status(self, call_id):
        return self.base.ledger.get(call_id)['status']

    def test_outer_rollback_removes_qualification_trial_ledger_and_both_events(self):
        snapshot = self.table_counts()
        with self.assertRaisesRegex(RuntimeError, 'owner admission rollback'):
            with self.store._Tx(self.store) as conn:
                qualification, trial, _ = self.admit_both(conn)
                self.assertEqual(qualification['status'], 'reserved')
                self.assertEqual(trial['status'], 'reserved')
                ledger_rows = conn.execute('SELECT COUNT(*) FROM agent_calls').fetchone()[0]
                self.assertEqual(ledger_rows, 1)
                raise RuntimeError('owner admission rollback')
        self.assertEqual(self.table_counts(), snapshot)

    def test_committed_helpers_replay_through_unchanged_public_apis(self):
        with self.store._Tx(self.store) as conn:
            qualification, trial, request = self.admit_both(conn)

        replayed_qualification = self.cases.reserve_qualification(
            self.owner,
            request['case_set_id'],
            request['pins'],
            event_key='admission-qualification',
        )
        self.assertEqual(replayed_qualification, qualification)
        replayed_trial = self.trials.reserve(self.owner, request, event_key='admission-trial')
        self.assertEqual(replayed_trial, trial)

        attempt = trial['attempts'][0]
        self.assertEqual(self.ledger_status(attempt['call_id']), 'reserved')
        self.assertIsNone(attempt['engine_at'])
        self.assertEqual(self.table_counts()['improvement_trials'], 1)
        self.assertEqual(self.table_counts()['agent_calls'], 1)
        self.assertEqual(self.table_counts()['improvement_qualification'], 1)

    def test_capacity_rejection_rolls_back_new_qualification_claims_too(self):
        snapshot = self.table_counts()
        with patch.object(fixtures.fixtures.RS, '_under_ceiling', return_value=False):
            with self.assertRaisesRegex(IM.ConflictError, 'capacity_unavailable'):
                with self.store._Tx(self.store) as conn:
                    self.admit_both(conn)
        self.assertEqual(self.table_counts(), snapshot)

    def assert_helpers_refuse(self, conn, reason):
        with self.assertRaisesRegex(ValueError, reason):
            self.reserve_qualification(
                conn,
                self.request['case_set_id'],
                self.request['pins'],
                'wrong-transaction-qualification',
            )
        with self.assertRaisesRegex(ValueError, reason):
            self.trials._reserve_in(
                conn, self.owner, self.base.request, event_key='wrong-transaction-trial'
            )
        with self.assertRaisesRegex(ValueError, reason):
            self.trials._recover_in(conn, self.owner)

    def test_inactive_foreign_and_attached_transactions_cannot_call_either_helper(self):
        snapshot = self.table_counts()

        # A plain connection has no transaction open at all.
        with closing(self.store._conn()) as conn:
            self.assert_helpers_refuse(conn, 'transaction_required')

        # A transaction on some other database file is not ours.
        other_store = GoalStore(self.base.root / 'foreign-admission.sqlite3')
        with other_store._Tx(other_store) as conn:
            self.assert_helpers_refuse(conn, 'transaction_mismatch')

        # Our own transaction stops counting once a second database is attached to it.
        attached_path = str(self.base.root / 'attached.sqlite3')
        with self.store._Tx(self.store) as conn:
            conn.execute('ATTACH DATABASE ? AS extra', (attached_path,))
            self.assert_helpers_refuse(conn, 'transaction_mismatch')

        self.assertEqual(self.table_counts(), snapshot)

    def load_manifest(self, case_set_id):
        with closing(self.store._conn()) as conn:
            row = conn.execute(
                'SELECT manifest_json FROM improvement_case_sets WHERE id=?', (case_set_id,)
            ).fetchone()
        return json.loads(row[0])

    @staticmethod
    def items_from_manifest(manifest):
        """Turn stored cases back into upload items, restoring the private answer."""
        items = []
        for case in manifest['cases']:
            item = {k: v for k, v in case.items() if k not in ('answer_hash', 'fingerprints')}
            suffix = case['id'].split('-')[-1]
            items.append(item | {'answer': {'expected': 'private-answer-' + suffix}})
        return items

    def test_repeated_and_consumed_qualification_keep_existing_fingerprint_claims(self):
        with self.store._Tx(self.store) as conn:
            qualification, _, request = self.admit_both(conn)
        consumed = self.cases.consume_qualification(
            self.owner,
            qualification['reservation_id'],
            request['pins'],
            event_key='consume-admitted-qualification',
        )

        # Reserving the same thing again after consumption replays the consumed record.
        with self.store._Tx(self.store) as conn:
            again = self.reserve_qualification(
                conn, request['case_set_id'], request['pins'], 'repeat-consumed-admission'
            )
        self.assertEqual(again, consumed)

        # A cloned case set carries the same fingerprints, so its family is already claimed.
        items = self.items_from_manifest(self.load_manifest(request['case_set_id']))
        clone = self.cases.put_case_set(self.owner, items, 99, event_key='cloned-admitted-case-set')
        clone_pins = dict(request['pins'])
        clone_pins['case_set_hash'] = clone['manifest_hash']
        clone_pins['experiment_id'] = 'another-experiment'

        claims_before = self.table_counts()['improvement_qualification_claims']
        with self.assertRaisesRegex(IM.ConflictError, 'family_unavailable'):
            with self.store._Tx(self.store) as conn:
                self.reserve_qualification(
                    conn, clone['case_set_id'], clone_pins, 'clone-qualification-admission'
                )
        self.assertEqual(self.table_counts()['improvement_qualification_claims'], claims_before)
        self.assertEqual(self.table_counts()['improvement_qualification'], 1)

    def test_outer_recovery_and_owner_event_roll_back_together_without_resuming(self):
        trial = self.base.reserve()
        snapshot = self.table_counts()
        past_deadline = self.base.request['deadline_at'] + 1

        with self.assertRaisesRegex(RuntimeError, 'owner recovery rollback'):
            with self.store._Tx(self.store) as conn:
                outcome = self.trials._recover_in(conn, self.owner, now=past_deadline)
                self.assertEqual(outcome, {'not_run': 1, 'unknown': 0})
                self.record_recovery_event(conn, outcome)
                raise RuntimeError('owner recovery rollback')

        # Nothing from the aborted recovery survived.
        self.assertEqual(self.table_counts(), snapshot)
        current = self.trials.get(self.owner, trial['trial_id'])
        self.assertEqual(current['status'], 'reserved')
        call_id = current['attempts'][0]['call_id']
        self.assertEqual(self.ledger_status(call_id), 'reserved')

        # Run it for real this time and check the trial settles once.
        with self.store._Tx(self.store) as conn:
            outcome = self.trials._recover_in(conn, self.owner, now=past_deadline)
            self.record_recovery_event(conn, outcome)
        self.assertEqual(self.trials.get(self.owner, trial['trial_id'])['status'], 'not_run')
        self.assertEqual(self.ledger_status(call_id), 'refunded')
        self.assertEqual(
            self.trials.recover(self.owner, now=past_deadline), {'not_run': 0, 'unknown': 0}
        )


if __name__ == '__main__':
    unittest.main()
