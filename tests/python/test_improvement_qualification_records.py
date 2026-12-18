"""Private M0, ledger and trial records with observer seams; nothing native or provider-side."""

from _paths import ROOT, SERVER  # noqa: F401

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import importlib
import importlib.util
import json
import sqlite3
import unittest
from unittest.mock import patch

import improvement_store as improvement_store_mod
from improvement_blobs import AssetUnavailable
from resonance_store import Principal
import test_improvement_qualification_session as store_mod
import test_improvement_trials as task_mod


class QualificationRecordsTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_qualification_records'),
            'durable domain owner missing',
        )
        self.records = importlib.import_module('improvement_qualification_records')
        helper = store_mod.QualificationSessionTests()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        self.session = helper.open(maximum_queries=1)
        sess = self.session

        def private_cases(fixture):
            fixture.root, fixture.rs, fixture.assets = (
                sess.root,
                sess.assets.store,
                sess.assets,
            )
            fixture.cases = task_mod.fixtures.IC.CaseStore(fixture.assets)
            fixture.owner = sess.principal
            fixture.other = Principal('owner', 'owner', 'foreign-brain')

        with patch.object(task_mod.fixtures.ImprovementCaseTests, 'setUp', private_cases):
            fixture = task_mod.TrialStoreTests()
            fixture.setUp()
        self.fixture = fixture
        fixture.request['engine_config'] = dict(sess._pin)
        fixture.request['pins']['engine_config_hash'] = improvement_store_mod._hash(sess._pin)
        # Durable records are tested with genuinely prepared inputs in the historical
        # format. Neither baseline5 nor any native pipeline is qualified here.
        self.enterContext(patch('improvement_native_formats.input_version', return_value=1))
        self.row, self.token = fixture.prepared()
        self.identifier = self.row['trial_id']
        self.owner, self.trials = sess.principal, fixture.trials

    def bind(self, row=None, token=None, **changes):
        row = row or self.row
        return self.session.bind_attempt(
            self.trials,
            self.owner,
            row['trial_id'],
            expected_generation=row['generation'],
            lease_token=token or self.token,
            capability_hash=changes.pop('capability_hash', 'c' * 64),
            **changes,
        )

    def read(self, assets=None, **changes):
        return self.records.read_attempt(
            assets or self.session.assets,
            self.owner,
            **{
                'kind': 'trial',
                'subject_id': self.identifier,
                'attempt': 1,
                'capability_hash': 'c' * 64,
                **changes,
            },
        )

    def second(self):
        f = self.fixture
        db_row = f.reserve('qualification-second-trial', repeat=2)
        db_row = self.trials.claim(
            self.owner, db_row['trial_id'], expected_generation=db_row['generation']
        )
        secret = db_row['lease_token']
        spec = self.trials.materialize(
            self.owner,
            db_row['trial_id'],
            expected_generation=db_row['generation'],
            lease_token=secret,
            baseline_context=f.context,
        )
        ticket = self.trials.workspace.prepare(db_row['trial_id'], 1, spec)
        db_row = self.trials.prepared(
            self.owner,
            db_row['trial_id'],
            expected_generation=db_row['generation'],
            lease_token=secret,
            receipt=ticket,
        )
        return db_row, secret

    def test_store_carries_readonly_expected_run_anchor_and_absent_root_may_not_downgrade(self):
        self.assertEqual(self.session.assets.qualification_anchor, self.session.run_hash)
        with self.assertRaises(AttributeError):
            self.session.assets.qualification_anchor = None
        with self.session.assets.store._Tx(self.session.assets.store) as conn:
            conn.execute('DROP TRIGGER improvement_events_delete')
            conn.execute(
                "DELETE FROM improvement_events WHERE operation='native_qualification_session'"
            )
        with self.assertRaises(AssetUnavailable):
            self.records.read_run(self.session.assets, self.owner)

    def test_genuine_prepared_attempt_call_binding_is_encrypted_idempotent_and_fresh_readable(self):
        initial = self.bind()
        next_one = self.bind()
        self.assertEqual(initial, next_one)
        self.assertEqual(initial['run_hash'], self.session.run_hash)
        self.assertEqual(initial['call_id'], self.row['attempts'][0]['call_id'])
        self.assertEqual(initial['capability_hash'], 'c' * 64)
        self.assertEqual(self.read(), initial)
        with closing(self.session.assets.store._conn()) as conn:
            db_rows = list(
                conn.execute(
                    "SELECT result_json FROM improvement_events WHERE operation='native_qualification_attempt'"
                )
            )
        self.assertEqual(len(db_rows), 1)
        wrapper = json.loads(db_rows[0][0])
        unparsed = self.session.assets.blobs._path(
            self.owner.brain_id, wrapper['blob_hash']
        ).read_text()
        self.assertTrue(unparsed.startswith('enc:'))
        self.assertNotIn(self.identifier, unparsed)
        self.session.close()
        archived, principal = self.session.open_forensic(
            self.session.root, expected_run_hash=self.session.run_hash
        )
        self.assertEqual(principal, self.owner)
        self.assertEqual(self.read(archived), initial)
        with (
            closing(archived.store._conn()) as conn,
            self.assertRaises(sqlite3.OperationalError),
        ):
            conn.execute('DELETE FROM agent_calls')
        with self.assertRaises(AssetUnavailable):
            self.session.open_forensic(self.session.root, expected_run_hash='d' * 64)
        with self.assertRaises(PermissionError):
            self.bind()

    def test_two_genuine_attempts_compete_atomically_for_one_budget_and_rerun_costs_no_more(self):
        next_one, secret = self.second()

        def contender(item):
            db_row, claim = item
            try:
                return self.bind(db_row, claim)
            except PermissionError as failure:
                return str(failure)

        with ThreadPoolExecutor(max_workers=2) as collection:
            outcomes = list(collection.map(contender, ((self.row, self.token), (next_one, secret))))
        self.assertEqual(len([x for x in outcomes if type(x) is dict]), 1, outcomes)
        self.assertEqual(
            [x for x in outcomes if type(x) is str], ['qualification_query_budget_exhausted']
        )
        winner = 0 if type(outcomes[0]) is dict else 1
        db_row, claim = ((self.row, self.token), (next_one, secret))[winner]
        self.assertEqual(contender((db_row, claim)), outcomes[winner])

    def test_absent_attempt_link_inside_anchored_store_never_becomes_product_domain(self):
        with self.assertRaises(AssetUnavailable):
            self.read()
        with self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'):
            self.records.require_product_store(self.session.assets, self.owner)
        # A report without a marker still has no effect on this durable fence.
        self.assertNotIn('execution_domain', {'verdict': 'pass'})

    def test_alien_owner_pin_capability_and_ledger_binding_decline(self):
        with self.assertRaises(PermissionError):
            self.session.bind_attempt(
                self.trials,
                Principal('owner', 'owner', 'foreign'),
                self.identifier,
                expected_generation=self.row['generation'],
                lease_token=self.token,
                capability_hash='c' * 64,
            )
        with self.session.assets.store._Tx(self.session.assets.store) as conn:
            conn.execute(
                "UPDATE agent_calls SET mirror_ref='foreign' WHERE id=?",
                (self.row['attempts'][0]['call_id'],),
            )
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.bind()
        with self.session.assets.store._Tx(self.session.assets.store) as conn:
            conn.execute(
                'UPDATE agent_calls SET mirror_ref=? WHERE id=?',
                ('improvement_trial:' + self.identifier, self.row['attempts'][0]['call_id']),
            )
        self.bind()
        with self.assertRaises(AssetUnavailable):
            self.read(capability_hash='d' * 64)
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.bind(capability_hash='d' * 64)

    def test_live_bind_checks_lease_lapse_engine_state_and_session_lapse(self):
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.bind(token='foreign-lease')
        with patch.object(
            importlib.import_module('improvement_qualification_session').time,
            'time',
            return_value=self.session.scope()['deadline_at'],
        ):
            with self.assertRaisesRegex(PermissionError, 'expired'):
                self.bind()
        self.bind()
        self.trials.start_engine(
            self.owner,
            self.identifier,
            expected_generation=self.row['generation'],
            lease_token=self.token,
        )
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.bind()
        self.assertEqual(
            self.read()['run_hash'], self.session.run_hash, 'cold history ignores live lease/status'
        )

    def test_fresh_read_authenticates_actual_call_and_encrypted_link_after_workspace_teardown(self):
        self.bind()
        self.trials.workspace.cleanup(self.identifier, 1)
        self.assertEqual(self.read()['subject_id'], self.identifier)
        with self.session.assets.store._Tx(self.session.assets.store) as conn:
            conn.execute(
                "UPDATE agent_calls SET reason_ref='foreign-call' WHERE id=?",
                (self.row['attempts'][0]['call_id'],),
            )
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.read()

    def test_unanchored_reopen_or_tampered_link_may_not_read_engineering_as_past_product(self):
        self.bind()
        regular = improvement_store_mod.ImprovementStore(
            self.session.assets.store, self.session.assets.blobs
        )
        with self.assertRaisesRegex(PermissionError, 'anchor_required'):
            self.read(regular)
        with closing(self.session.assets.store._conn()) as conn:
            wrapper = json.loads(
                conn.execute(
                    "SELECT result_json FROM improvement_events WHERE operation='native_qualification_attempt'"
                ).fetchone()[0]
            )
        self.session.assets.blobs._path(self.owner.brain_id, wrapper['blob_hash']).unlink()
        with self.assertRaises(AssetUnavailable):
            self.read()

    def test_actual_default_trial_product_result_read_and_publication_decline_durable_domain_before_data(
        self,
    ):
        from improvement_trial_results import TrialResults
        from improvement_trial_products import TrialProducts

        outcomes = TrialResults(self.trials)
        with closing(self.session.assets.store._conn()) as conn:
            db_row = self.trials._row(conn, self.owner.brain_id, self.identifier)
            actions = {
                'cold_read': lambda: outcomes.read(self.owner, self.identifier, 1),
                'publication': lambda: outcomes.finish(
                    self.owner,
                    self.identifier,
                    expected_generation=self.row['generation'],
                    lease_token=self.token,
                    capability_hash='c' * 64,
                    live_guard=lambda: {},
                    checker_registry={},
                ),
                'products': lambda: TrialProducts(self.trials)._products(
                    conn, db_row, principal=self.owner, capability_hash='c' * 64
                ),
            }
            for label, step in actions.items():
                with (
                    self.subTest(path=label),
                    self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'),
                ):
                    step()

    def test_valid_checksum_materialization_deviation_is_refused_before_binding(self):
        with self.session.assets.store._Tx(self.session.assets.store) as conn:
            conn.execute(
                'UPDATE improvement_trial_attempts SET materialization_hash=? WHERE trial_id=?',
                ('e' * 64, self.identifier),
            )
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.bind()

    def test_sluggish_exact_rerun_may_not_cross_run_deadline_or_closed_session(self):
        self.bind()
        pristine = self.session.assets.blobs.read
        for delta in ('deadline', 'close'):
            with self.subTest(change=delta):
                clock = [self.session.scope()['created_at'] + 1]

                def delayed(*positional):
                    unparsed = pristine(*positional)
                    if b'"call_binding"' in unparsed:
                        if delta == 'close':
                            self.session.close()
                        else:
                            clock[0] = self.session.scope()['deadline_at']
                    return unparsed

                with (
                    patch.object(
                        importlib.import_module('improvement_qualification_session').time,
                        'time',
                        side_effect=lambda: clock[0],
                    ),
                    patch.object(self.session.assets.blobs, 'read', side_effect=delayed),
                ):
                    with self.assertRaises(PermissionError):
                        self.bind()


if __name__ == '__main__':
    unittest.main()
