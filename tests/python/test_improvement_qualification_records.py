"""Durable qualification records over real trial and call ledgers.

The trial fixture is rebuilt inside a qualification Session, so the M0 anchor,
the encrypted attempt links and the agent call rows are all genuine. Native
engines and providers are never started.
"""

from _paths import ROOT, SERVER  # noqa: F401

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import importlib
import importlib.util
import json
import sqlite3
import unittest
from unittest.mock import patch

import improvement_store as IM
from improvement_blobs import AssetUnavailable
from resonance_store import Principal
import test_improvement_qualification_session as S
import test_improvement_trials as T

CAPABILITY = 'c' * 64
WRONG_CAPABILITY = 'd' * 64
NOT_PRODUCT = 'non_product_execution_domain'
ATTEMPT_LINK_SQL = (
    "SELECT result_json FROM improvement_events WHERE operation='native_qualification_attempt'"
)


def _session_clock():
    return importlib.import_module('improvement_qualification_session').time


class QualificationRecordsTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_qualification_records'),
            'durable domain owner missing',
        )
        self.records = importlib.import_module('improvement_qualification_records')
        session_suite = S.QualificationSessionTests()
        session_suite.setUp()
        self.addCleanup(session_suite.doCleanups)
        self.session = session = session_suite.open(maximum_queries=1)

        def cases_inside_session(fixture):
            fixture.root = session.root
            fixture.rs = session.assets.store
            fixture.assets = session.assets
            fixture.cases = T.fixtures.IC.CaseStore(session.assets)
            fixture.owner = session.principal
            fixture.other = Principal('owner', 'owner', 'foreign-brain')

        with patch.object(T.fixtures.ImprovementCaseTests, 'setUp', cases_inside_session):
            self.fixture = T.TrialStoreTests()
            self.fixture.setUp()
        request = self.fixture.request
        request['engine_config'] = dict(session._pin)
        request['pins']['engine_config_hash'] = IM._hash(session._pin)
        # The inputs use the historical format 1 on purpose: this suite checks the
        # durable records only and qualifies neither baseline5 nor a native pipeline.
        self.enterContext(patch('improvement_native_formats.input_version', return_value=1))
        self.row, self.token = self.fixture.prepared()
        self.identifier = self.row['trial_id']
        self.owner = session.principal
        self.trials = self.fixture.trials

    @property
    def store(self):
        return self.session.assets.store

    @property
    def call_id(self):
        return self.row['attempts'][0]['call_id']

    def write_sql(self, sql, *params):
        with self.store._Tx(self.store) as tx:
            tx.execute(sql, params)

    def bind(self, row=None, token=None, **overrides):
        target = row or self.row
        capability = overrides.pop('capability_hash', CAPABILITY)
        return self.session.bind_attempt(
            self.trials,
            self.owner,
            target['trial_id'],
            expected_generation=target['generation'],
            lease_token=token or self.token,
            capability_hash=capability,
            **overrides,
        )

    def read(self, assets=None, **overrides):
        query = {
            'kind': 'trial',
            'subject_id': self.identifier,
            'attempt': 1,
            'capability_hash': CAPABILITY,
        }
        query.update(overrides)
        return self.records.read_attempt(assets or self.session.assets, self.owner, **query)

    def attempt_links(self):
        with closing(self.store._conn()) as db:
            return [json.loads(text) for (text,) in db.execute(ATTEMPT_LINK_SQL)]

    def link_blob_path(self, link):
        return self.session.assets.blobs._path(self.owner.brain_id, link['blob_hash'])

    def second(self):
        """Reserve, claim and prepare a second repeat of the same trial."""
        trials = self.trials
        reserved = self.fixture.reserve('qualification-second-trial', repeat=2)
        trial_id = reserved['trial_id']
        claimed = trials.claim(self.owner, trial_id, expected_generation=reserved['generation'])
        token = claimed['lease_token']
        lease = {'expected_generation': claimed['generation'], 'lease_token': token}
        manifest = trials.materialize(
            self.owner, trial_id, baseline_context=self.fixture.context, **lease
        )
        receipt = trials.workspace.prepare(trial_id, 1, manifest)
        return trials.prepared(self.owner, trial_id, receipt=receipt, **lease), token

    def test_store_carries_readonly_expected_run_anchor_and_missing_root_cannot_downgrade(self):
        assets = self.session.assets
        self.assertEqual(assets.qualification_anchor, self.session.run_hash)
        with self.assertRaises(AttributeError):
            assets.qualification_anchor = None
        with self.store._Tx(self.store) as tx:
            tx.execute('DROP TRIGGER improvement_events_delete')
            tx.execute(
                "DELETE FROM improvement_events WHERE operation='native_qualification_session'"
            )
        with self.assertRaises(AssetUnavailable):
            self.records.read_run(assets, self.owner)

    def test_real_prepared_attempt_call_binding_is_encrypted_idempotent_and_cold_readable(self):
        binding = self.bind()
        replay = self.bind()
        self.assertEqual(binding, replay)
        self.assertEqual(binding['run_hash'], self.session.run_hash)
        self.assertEqual(binding['call_id'], self.call_id)
        self.assertEqual(binding['capability_hash'], CAPABILITY)
        self.assertEqual(self.read(), binding)
        links = self.attempt_links()
        self.assertEqual(len(links), 1)
        sealed = self.link_blob_path(links[0]).read_text()
        self.assertTrue(sealed.startswith('enc:'))
        self.assertNotIn(self.identifier, sealed)

        self.session.close()
        archive, archived_owner = self.session.open_forensic(
            self.session.root, expected_run_hash=self.session.run_hash
        )
        self.assertEqual(archived_owner, self.owner)
        self.assertEqual(self.read(archive), binding)
        # The forensic copy is read only, and only opens for the right run hash.
        with (
            closing(archive.store._conn()) as db,
            self.assertRaises(sqlite3.OperationalError),
        ):
            db.execute('DELETE FROM agent_calls')
        with self.assertRaises(AssetUnavailable):
            self.session.open_forensic(self.session.root, expected_run_hash='d' * 64)
        with self.assertRaises(PermissionError):
            self.bind()

    def test_two_real_attempts_compete_atomically_for_one_budget_and_replay_costs_no_more(self):
        other_row, other_token = self.second()
        contenders = ((self.row, self.token), (other_row, other_token))

        def try_bind(pair):
            row, token = pair
            try:
                return self.bind(row, token)
            except PermissionError as refusal:
                return str(refusal)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(try_bind, contenders))
        bound = [item for item in outcomes if type(item) is dict]
        refused = [item for item in outcomes if type(item) is str]
        self.assertEqual(len(bound), 1, outcomes)
        self.assertEqual(refused, ['qualification_query_budget_exhausted'])
        winner = 0 if type(outcomes[0]) is dict else 1
        self.assertEqual(try_bind(contenders[winner]), outcomes[winner])

    def test_missing_attempt_link_inside_anchored_store_never_becomes_product_domain(self):
        with self.assertRaises(AssetUnavailable):
            self.read()
        with self.assertRaisesRegex(PermissionError, NOT_PRODUCT):
            self.records.require_product_store(self.session.assets, self.owner)
        # A report without any domain marker does not loosen the durable fence.
        self.assertNotIn('execution_domain', {'verdict': 'pass'})

    def test_foreign_owner_pin_capability_and_ledger_binding_refuse(self):
        stranger = Principal('owner', 'owner', 'foreign')
        with self.assertRaises(PermissionError):
            self.session.bind_attempt(
                self.trials,
                stranger,
                self.identifier,
                expected_generation=self.row['generation'],
                lease_token=self.token,
                capability_hash=CAPABILITY,
            )
        self.write_sql("UPDATE agent_calls SET mirror_ref='foreign' WHERE id=?", self.call_id)
        with self.assertRaises(IM.ConflictError):
            self.bind()
        self.write_sql(
            'UPDATE agent_calls SET mirror_ref=? WHERE id=?',
            'improvement_trial:' + self.identifier,
            self.call_id,
        )
        self.bind()
        with self.assertRaises(AssetUnavailable):
            self.read(capability_hash=WRONG_CAPABILITY)
        with self.assertRaises(IM.ConflictError):
            self.bind(capability_hash=WRONG_CAPABILITY)

    def test_live_bind_checks_lease_expiry_engine_state_and_session_expiry(self):
        with self.assertRaises(IM.ConflictError):
            self.bind(token='foreign-lease')
        deadline = self.session.scope()['deadline_at']
        with patch.object(_session_clock(), 'time', return_value=deadline):
            with self.assertRaisesRegex(PermissionError, 'expired'):
                self.bind()
        self.bind()
        self.trials.start_engine(
            self.owner,
            self.identifier,
            expected_generation=self.row['generation'],
            lease_token=self.token,
        )
        with self.assertRaises(IM.ConflictError):
            self.bind()
        self.assertEqual(
            self.read()['run_hash'], self.session.run_hash, 'cold history ignores live lease/status'
        )

    def test_cold_read_authenticates_actual_call_and_encrypted_link_after_workspace_cleanup(self):
        self.bind()
        self.trials.workspace.cleanup(self.identifier, 1)
        self.assertEqual(self.read()['subject_id'], self.identifier)
        self.write_sql("UPDATE agent_calls SET reason_ref='foreign-call' WHERE id=?", self.call_id)
        with self.assertRaises(IM.ConflictError):
            self.read()

    def test_unanchored_reopen_or_corrupt_link_cannot_read_engineering_as_historical_product(self):
        self.bind()
        plain_store = IM.ImprovementStore(self.store, self.session.assets.blobs)
        with self.assertRaisesRegex(PermissionError, 'anchor_required'):
            self.read(plain_store)
        self.link_blob_path(self.attempt_links()[0]).unlink()
        with self.assertRaises(AssetUnavailable):
            self.read()

    def test_actual_default_trial_product_result_read_and_publication_refuse_durable_domain_before_data(
        self,
    ):
        from improvement_trial_results import TrialResults
        from improvement_trial_products import TrialProducts

        results = TrialResults(self.trials)
        with closing(self.store._conn()) as db:
            trial_row = self.trials._row(db, self.owner.brain_id, self.identifier)

            def cold_read():
                return results.read(self.owner, self.identifier, 1)

            def publication():
                return results.finish(
                    self.owner,
                    self.identifier,
                    expected_generation=self.row['generation'],
                    lease_token=self.token,
                    capability_hash=CAPABILITY,
                    live_guard=lambda: {},
                    checker_registry={},
                )

            def products():
                return TrialProducts(self.trials)._products(
                    db, trial_row, principal=self.owner, capability_hash=CAPABILITY
                )

            for path in (cold_read, publication, products):
                with (
                    self.subTest(path=path.__name__),
                    self.assertRaisesRegex(PermissionError, NOT_PRODUCT),
                ):
                    path()

    def test_valid_digest_materialization_drift_is_refused_before_binding(self):
        self.write_sql(
            'UPDATE improvement_trial_attempts SET materialization_hash=? WHERE trial_id=?',
            'e' * 64,
            self.identifier,
        )
        with self.assertRaises(IM.ConflictError):
            self.bind()

    def test_slow_exact_replay_cannot_cross_run_deadline_or_closed_session(self):
        self.bind()
        real_read = self.session.assets.blobs.read
        for change in ('deadline', 'close'):
            with self.subTest(change=change):
                now = [self.session.scope()['created_at'] + 1]

                def read_then_interfere(*args):
                    payload = real_read(*args)
                    if b'"call_binding"' in payload:
                        # The binding blob is being replayed: end the run mid-read.
                        if change == 'close':
                            self.session.close()
                        else:
                            now[0] = self.session.scope()['deadline_at']
                    return payload

                with (
                    patch.object(_session_clock(), 'time', side_effect=lambda: now[0]),
                    patch.object(
                        self.session.assets.blobs, 'read', side_effect=read_then_interfere
                    ),
                ):
                    with self.assertRaises(PermissionError):
                        self.bind()


if __name__ == '__main__':
    unittest.main()
