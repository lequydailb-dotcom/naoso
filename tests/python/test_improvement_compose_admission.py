"""Real compose Records/Execution ownership; no claim about native or query readiness.

The permission fixture is real private two-arm SQL/Fernet/host history whose cells are explicitly
synthetic_storage_fixture. The declared verifier True/False controls below only exercise the real
reservation, lease and refund; the format2 selector seam tests storage and PREPARED ownership,
never source qualification, a native ACK or a model call. Positive operations and immutable
creation events are written by OperationRecords.
"""

from _paths import ROOT, SERVER  # noqa: F401

import inspect
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
import improvement_native_protocol as native_wire
from improvement_compose_inputs import ComposeInputs
from improvement_compose_permissions import ComposePermissions
from improvement_native_formats import input_version
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_operation_execution import OperationExecution
from improvement_operation_profile import operation_user_prompt
from improvement_operation_records import OperationRecords
from improvement_trial_service import OwnerTrialService
import test_improvement_compose_permissions as permissions
import test_improvement_operation_workspace as workspace


DENIED = (*permissions.DENIED, sqlite3.IntegrityError)
SUPPORTED = {'supported': True, 'capability_hash': 'c' * 64}
IDENTITY_KEYS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')


def acl_only(real):
    return lambda *args, **kwargs: workspace._acl_only(real, *args, **kwargs)


class ComposeAdmissionTests(unittest.TestCase):
    def setUp(self):
        operation_parameter = inspect.signature(ComposePermissions.current).parameters.get(
            'operation'
        )
        self.assertIsNotNone(
            operation_parameter,
            'Compose current cannot authenticate its actual owned operation mutation',
        )
        self.assertIsNone(
            operation_parameter.default,
            'Operation normalization must be an explicit optional argument',
        )
        self.f = permissions.ComposePermissionTests()
        self.f.setUp()
        self.addCleanup(
            lambda: self.assertTrue(self.f.doCleanups(), 'Permission fixture cleanup failed')
        )
        self.owner = self.f.owner
        self.assets = self.f.assets
        self.store = self.f.store
        self.saved = self.f.authorize()
        self.records = OperationRecords(self.assets)
        self.enterContext(patch('subprocess.run', side_effect=acl_only(workspace._REAL_RUN)))
        self.enterContext(patch('subprocess.Popen', side_effect=acl_only(workspace._REAL_POPEN)))
        inputs = self.f.f
        self.execution = OperationExecution(
            inputs.plans, OwnerTrialService(inputs.plan_fixture.host)
        )
        self.before_counts = self.f.counts_without_exposures()

    def request(self, **changes):
        value = {
            'version': 2,
            'experiment_id': self.saved['experiment_id'],
            'context_id': self.saved['context_id'],
            'definition_hash': self.f.f.lineage.created['definition_hash'],
            'kind': 'compose',
            'role': 'composer',
            'purpose': 'improve_compose',
            'candidate_id': None,
            'parent_id': None,
            'input_hash': self.saved['input_hash'],
            'compose_authorization_id': self.saved['authorization_id'],
        }
        value.update(changes)
        return value

    def creation_payload(self):
        return {
            'request': self.request(),
            'input_blob_hash': self.saved['input_hash'],
            'expected_generation': self.saved['experiment_generation'],
        }

    def create(self, *, request=None, key='actual-owner-compose-operation', owner=None):
        principal = owner if owner is not None else self.owner
        value = request if request is not None else self.request()
        with self.store._Tx(self.store) as connection:
            # The concrete host checks full source permission first; then the real Records writes the
            # metadata and event in this same transaction, not an operation row from the caller.
            self.f.service.current(connection, principal, value['compose_authorization_id'])
            return self.records._create_in(
                connection,
                principal,
                value,
                value['input_hash'],
                expected_generation=self.saved['experiment_generation'],
                event_key=key,
            )

    def raw_operation(self, connection, identifier):
        return self.execution._row(connection, self.owner, identifier)

    def reserve_and_claim(self, operation):
        operation_id = operation['operation_id']
        with patch.object(ClaudeOperationAdapter, 'verify', return_value=SUPPORTED):
            reservation = self.execution.reserve(
                self.owner,
                operation_id,
                expected_generation=operation['generation'],
                event_key='declared-synthetic-compose-reserve',
            )
        lease_claim = self.execution.claim(
            self.owner,
            operation_id,
            expected_generation=reservation['generation'],
            lease_seconds=300,
        )
        return reservation, lease_claim

    def assert_no_new_call(self):
        self.assertEqual(self.f.counts_without_exposures(), self.before_counts)
        with closing(self.store._conn()) as connection:
            compose_calls = connection.execute(
                "SELECT count(*) FROM agent_calls WHERE purpose='improve_compose'"
            ).fetchone()[0]
            self.assertEqual(compose_calls, 0)

    def experiment_row(self, connection):
        return dict(connection.execute('SELECT * FROM improvement_experiments').fetchone())

    def assert_current_refused(self, connection, raw):
        with self.assertRaises(DENIED):
            self.f.service.current(
                connection, self.owner, self.saved['authorization_id'], operation=raw
            )
        with self.assertRaises(DENIED):
            self.execution._current(connection, self.owner, raw)

    def revoke(self, key):
        return self.f.service.revoke(
            self.owner, self.saved['authorization_id'], expected_generation=1, event_key=key
        )

    def test_actual_pending_records_event_and_only_owned_experiment_mutation_are_accepted(self):
        with closing(self.store._conn()) as db:
            experiment_before = self.experiment_row(db)
        pending = self.create()
        summary = (
            pending['kind'],
            pending['role'],
            pending['purpose'],
            pending['status'],
            pending['attempt'],
        )
        self.assertEqual(summary, ('compose', 'composer', 'improve_compose', 'pending', 0))
        with closing(self.store._conn()) as db:
            raw = self.raw_operation(db, pending['operation_id'])
            expected_experiment = {
                **experiment_before,
                'generation': experiment_before['generation'] + 1,
                'updated_at': raw['created_at'],
            }
            self.assertEqual(self.experiment_row(db), expected_experiment)
            creation_events = [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM improvement_events WHERE operation='operation_create'"
                )
            ]
            self.assertEqual(len(creation_events), 1)
            self.assertEqual(creation_events[0]['request_hash'], IM._hash(self.creation_payload()))
            self.assertEqual(json.loads(creation_events[0]['result_json']), pending)
            events_before = self.f.rows('improvement_events')
            no_rebuild = AssertionError('Own operation guard cannot rebuild input')
            with patch.object(ComposeInputs, 'build', side_effect=no_rebuild):
                current = self.f.service.current(
                    db, self.owner, self.saved['authorization_id'], operation=raw
                )
                self.assertEqual(current['data']['kind'], 'body_compose_projection')
                self.assertEqual(IM._hash(current['data']), self.saved['input_hash'])
                self.execution.guard(self.owner, pending['operation_id'])
            self.assertEqual(self.f.rows('improvement_events'), events_before)
        with self.assertRaises(DENIED), self.store._Tx(self.store) as db:
            self.records._create_in(
                db,
                self.owner,
                self.request(),
                self.saved['input_hash'],
                expected_generation=experiment_before['generation'] + 1,
                event_key='ordinary-second-compose-refused',
            )
        self.assertEqual(len(self.f.rows('improvement_operations')), 1)
        self.assert_no_new_call()

    def test_foreign_revoked_or_input_mismatched_creation_has_no_partial_operation_or_call(self):
        refused_attempts = (
            (self.request(compose_authorization_id='icpa_foreign'), self.owner),
            (self.request(input_hash='f' * 64), self.owner),
            (self.request(), self.f.f.host_files.other),
        )
        for value, principal in refused_attempts:
            with self.subTest(request=value, principal=principal), self.assertRaises(DENIED):
                self.create(request=value, owner=principal)
        self.revoke('revoke-before-compose-creation')
        with self.assertRaises(DENIED):
            self.create()
        self.assertEqual(self.f.rows('improvement_operations'), [])
        event_kinds = [row['operation'] for row in self.f.rows('improvement_events')]
        self.assertFalse(any(kind == 'operation_create' for kind in event_kinds))
        self.assert_no_new_call()

    def test_extra_generation_and_duplicate_creation_history_cannot_be_normalized(self):
        pending = self.create()

        class RollbackControl(Exception):
            pass

        with self.assertRaises(RollbackControl), self.store._Tx(self.store) as db:
            db.execute('UPDATE improvement_experiments SET generation=generation+1')
            self.assert_current_refused(db, self.raw_operation(db, pending['operation_id']))
            raise RollbackControl()
        # Deliberately duplicated immutable history is a refusal-only negative. The real positive
        # operation and its first event came from Records.
        with self.assertRaises(RollbackControl), self.store._Tx(self.store) as db:
            self.assets._event(
                db,
                self.owner,
                'duplicate-operation-create-invalid-history',
                'operation_create',
                self.creation_payload(),
                pending,
            )
            self.assert_current_refused(db, self.raw_operation(db, pending['operation_id']))
            raise RollbackControl()
        self.execution.guard(self.owner, pending['operation_id'])
        self.assert_no_new_call()

    def test_revoke_pending_denies_reserve_before_verifier_but_cold_metadata_and_cancel_remain(
        self,
    ):
        pending = self.create()
        operation_id = pending['operation_id']
        revoked = self.revoke('revoke-pending-compose')
        unreachable = AssertionError('Revoked consent reached native verifier')
        with patch.object(ClaudeOperationAdapter, 'verify', side_effect=unreachable) as verifier:
            with self.assertRaises(DENIED):
                self.execution.reserve(
                    self.owner,
                    operation_id,
                    expected_generation=pending['generation'],
                    event_key='refuse-revoked-compose-reserve',
                )
        verifier.assert_not_called()
        no_decrypt = AssertionError('Cold metadata/cancel cannot decrypt')
        with patch.object(self.assets.blobs, 'read', side_effect=no_decrypt):
            self.assertEqual(
                self.f.service.get(self.owner, self.saved['authorization_id']), revoked
            )
            self.assertEqual(self.records.get(self.owner, operation_id)['status'], 'pending')
            cancelled = self.execution.cancel(
                self.owner,
                operation_id,
                expected_generation=pending['generation'],
                event_key='cancel-revoked-pending-compose',
            )
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assert_no_new_call()

    def test_unsupported_reserve_has_no_call_then_real_lease_default_format_refuses_and_abort_refunds(
        self,
    ):
        pending = self.create()
        operation_id = pending['operation_id']
        with patch.object(ClaudeOperationAdapter, 'verify', return_value={'supported': False}):
            with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                self.execution.reserve(
                    self.owner,
                    operation_id,
                    expected_generation=pending['generation'],
                    event_key='unsupported-compose-no-call',
                )
        self.assert_no_new_call()
        reservation, lease_claim = self.reserve_and_claim(pending)
        call_id = reservation['attempts'][-1]['call_id']
        ledger = self.execution.ledger
        self.assertEqual(
            (ledger.get(call_id)['purpose'], lease_claim['status']), ('improve_compose', 'reserved')
        )
        self.assertEqual(
            input_version(self.f.f.host_files.engine, 'operation'),
            1,
            'actual legacy-profile selector stays unchanged',
        )
        lease = {
            'expected_generation': lease_claim['generation'],
            'lease_token': lease_claim['lease_token'],
        }
        with self.assertRaisesRegex(ValueError, 'compose_native_input2_required'):
            self.execution.materialize(self.owner, operation_id, **lease)
        aborted = self.execution.abort(
            self.owner, operation_id, reason='unsupported_configuration', **lease
        )
        self.assertEqual(aborted['status'], 'not_run')
        ledger_call = ledger.get(call_id)
        self.assertEqual(ledger_call['status'], 'refunded')
        self.assertIsNone(ledger_call['engine_at'])
        self.assertIsNone(aborted['attempts'][-1]['workspace_json'])

    def test_declared_native2_storage_prepared_grammar_and_upstream_prompt_revoke_blocks_engine_marker(
        self,
    ):
        pending = self.create()
        _reserved, lease_claim = self.reserve_and_claim(pending)
        operation_id = pending['operation_id']
        token = lease_claim['lease_token']
        workspace_store = self.execution.workspace
        # The fixture only injects the format, not registration, a model or a native ACK.
        with patch('improvement_native_formats.input_version', return_value=2):
            manifest = self.execution.materialize(
                self.owner,
                operation_id,
                expected_generation=lease_claim['generation'],
                lease_token=token,
            )
            receipt = workspace_store.prepare(operation_id, 1, manifest)
            self.addCleanup(
                lambda: self.assertTrue(workspace_store.cleanup_proven(operation_id, 1, receipt))
            )
            prepared = self.execution.prepared(
                self.owner,
                operation_id,
                expected_generation=lease_claim['generation'],
                lease_token=token,
                receipt=receipt,
            )
        self.assertEqual((manifest['version'], prepared['status']), (2, 'prepared'))
        self.assertEqual(workspace_store.validate(receipt), manifest)
        compose_task = json.loads(operation_user_prompt(manifest))['compose_task']
        self.assertEqual(compose_task['evidence_projection'], manifest['data'])
        self.assertIn('checkpoint 1 of 1', compose_task['upstream_method'])
        self.assertEqual(
            native_wire._identity('operation', receipt),
            {key: receipt[key] for key in IDENTITY_KEYS},
        )
        with self.assertRaises(ValueError):
            native_wire._identity('operation', {**receipt, 'purpose': 'improve_propose'})
        self.revoke('revoke-prepared-compose')
        prepared_lease = {'expected_generation': prepared['generation'], 'lease_token': token}
        with self.assertRaises(DENIED):
            self.execution.start_engine(self.owner, operation_id, **prepared_lease)
        aborted = self.execution.abort(
            self.owner, operation_id, reason='authority_changed', **prepared_lease
        )
        ledger_call = self.execution.ledger.get(aborted['attempts'][-1]['call_id'])
        self.assertEqual((aborted['status'], ledger_call['status']), ('not_run', 'refunded'))
        self.assertIsNone(ledger_call['engine_at'])


if __name__ == '__main__':
    unittest.main()
