"""Who owns a compose operation: the real OperationRecords and OperationExecution.

Nothing here claims native or query readiness. The permission fixture is genuine private
two-arm SQL, Fernet and host history, with cells openly marked synthetic_storage_fixture. The
verifier answers True/False below only to exercise reservation, lease and refund; the format-2
selector seam covers storage and PREPARED ownership, and never source qualification, a native ACK
or a model call. Every positive operation and its immutable creation event is written by
OperationRecords itself.

Several other test modules build on ComposeAdmissionTests and DENIED, so the names of the class,
its helpers and attributes stay as they are.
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
SUPPORTED_ENGINE = {'supported': True, 'capability_hash': 'c' * 64}


class RollbackControl(Exception):
    """Raised on purpose to roll back the transaction around a negative control."""


def acl_only(real):
    """Let only the workspace ACL commands through to the real subprocess call."""
    return lambda *a, **kw: workspace._acl_only(real, *a, **kw)


class ComposeAdmissionTests(unittest.TestCase):
    def setUp(self):
        operation_param = inspect.signature(ComposePermissions.current).parameters.get('operation')
        self.assertIsNotNone(
            operation_param,
            'Compose current cannot authenticate its actual owned operation mutation',
        )
        self.assertIsNone(
            operation_param.default, 'Operation normalization must be an explicit optional argument'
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
        self.execution = OperationExecution(
            self.f.f.plans, OwnerTrialService(self.f.f.plan_fixture.host)
        )
        self.prior_tallies = self.f.counts_without_exposures()

    def request(self, **changes):
        return {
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
            **changes,
        }

    def creation_payload(self):
        return {
            'request': self.request(),
            'input_blob_hash': self.saved['input_hash'],
            'expected_generation': self.saved['experiment_generation'],
        }

    def create(self, *, request=None, key='actual-owner-compose-operation', owner=None):
        principal = self.owner if owner is None else owner
        body = self.request() if request is None else request
        with self.store._Tx(self.store) as connection:
            # The concrete host checks the full source permission first; then the real Records
            # writes the metadata and event inside this same transaction (no caller-made row).
            self.f.service.current(connection, principal, body['compose_authorization_id'])
            return self.records._create_in(
                connection,
                principal,
                body,
                body['input_hash'],
                expected_generation=self.saved['experiment_generation'],
                event_key=key,
            )

    def raw_operation(self, connection, identifier):
        return self.execution._row(connection, self.owner, identifier)

    def reserve_and_claim(self, operation):
        with patch.object(ClaudeOperationAdapter, 'verify', return_value=SUPPORTED_ENGINE):
            reserved = self.execution.reserve(
                self.owner,
                operation['operation_id'],
                expected_generation=operation['generation'],
                event_key='declared-synthetic-compose-reserve',
            )
        claim = self.execution.claim(
            self.owner,
            operation['operation_id'],
            expected_generation=reserved['generation'],
            lease_seconds=300,
        )
        return reserved, claim

    def assert_no_new_call(self):
        self.assertEqual(self.f.counts_without_exposures(), self.prior_tallies)
        with closing(self.store._conn()) as connection:
            compose_calls = connection.execute(
                "SELECT count(*) FROM agent_calls WHERE purpose='improve_compose'"
            ).fetchone()[0]
            self.assertEqual(compose_calls, 0)

    def revoke_consent(self, event_key):
        return self.f.service.revoke(
            self.owner, self.saved['authorization_id'], expected_generation=1, event_key=event_key
        )

    def assert_current_refuses(self, connection, operation_id):
        """Both the permission service and execution refuse the stored operation row."""
        raw = self.raw_operation(connection, operation_id)
        with self.assertRaises(DENIED):
            self.f.service.current(
                connection, self.owner, self.saved['authorization_id'], operation=raw
            )
        with self.assertRaises(DENIED):
            self.execution._current(connection, self.owner, raw)

    def test_actual_pending_records_event_and_only_owned_experiment_mutation_are_accepted(self):
        experiment_query = 'SELECT * FROM improvement_experiments'
        with closing(self.store._conn()) as connection:
            experiment_before = dict(connection.execute(experiment_query).fetchone())
        operation = self.create()
        self.assertEqual(
            (
                operation['kind'],
                operation['role'],
                operation['purpose'],
                operation['status'],
                operation['attempt'],
            ),
            ('compose', 'composer', 'improve_compose', 'pending', 0),
        )
        with closing(self.store._conn()) as connection:
            raw = self.raw_operation(connection, operation['operation_id'])
            experiment_after = dict(connection.execute(experiment_query).fetchone())
            # The only change to the experiment is the bump that creating the operation made.
            self.assertEqual(
                experiment_after,
                {
                    **experiment_before,
                    'generation': experiment_before['generation'] + 1,
                    'updated_at': raw['created_at'],
                },
            )
            creation_events = [
                dict(record)
                for record in connection.execute(
                    "SELECT * FROM improvement_events WHERE operation='operation_create'"
                )
            ]
            self.assertEqual(len(creation_events), 1)
            self.assertEqual(creation_events[0]['request_hash'], IM._hash(self.creation_payload()))
            self.assertEqual(json.loads(creation_events[0]['result_json']), operation)
            events_before = self.f.rows('improvement_events')
            with patch.object(
                ComposeInputs,
                'build',
                side_effect=AssertionError('Own operation guard cannot rebuild input'),
            ):
                present = self.f.service.current(
                    connection, self.owner, self.saved['authorization_id'], operation=raw
                )
                self.assertEqual(present['data']['kind'], 'body_compose_projection')
                self.assertEqual(IM._hash(present['data']), self.saved['input_hash'])
                self.execution.guard(self.owner, operation['operation_id'])
            self.assertEqual(self.f.rows('improvement_events'), events_before)
        # A second ordinary compose on the same consent is refused.
        with self.assertRaises(DENIED), self.store._Tx(self.store) as connection:
            self.records._create_in(
                connection,
                self.owner,
                self.request(),
                self.saved['input_hash'],
                expected_generation=experiment_before['generation'] + 1,
                event_key='ordinary-second-compose-refused',
            )
        self.assertEqual(len(self.f.rows('improvement_operations')), 1)
        self.assert_no_new_call()

    def test_foreign_revoked_or_input_mismatched_creation_has_no_partial_operation_or_call(self):
        refused = (
            (self.request(compose_authorization_id='icpa_foreign'), self.owner),
            (self.request(input_hash='f' * 64), self.owner),
            (self.request(), self.f.f.host_files.other),
        )
        for body, principal in refused:
            with self.subTest(request=body, principal=principal), self.assertRaises(DENIED):
                self.create(request=body, owner=principal)
        self.revoke_consent('revoke-before-compose-creation')
        with self.assertRaises(DENIED):
            self.create()
        self.assertEqual(self.f.rows('improvement_operations'), [])
        event_operations = [record['operation'] for record in self.f.rows('improvement_events')]
        self.assertFalse(any(name == 'operation_create' for name in event_operations))
        self.assert_no_new_call()

    def test_extra_generation_and_duplicate_creation_history_cannot_be_normalized(self):
        operation = self.create()
        identifier = operation['operation_id']
        # An extra generation bump that no operation explains.
        with self.assertRaises(RollbackControl), self.store._Tx(self.store) as connection:
            connection.execute('UPDATE improvement_experiments SET generation=generation+1')
            self.assert_current_refuses(connection, identifier)
            raise RollbackControl()
        # A deliberately duplicated immutable history row; this is only a refusal check. The
        # real operation and its first event were written by Records.
        with self.assertRaises(RollbackControl), self.store._Tx(self.store) as connection:
            self.assets._event(
                connection,
                self.owner,
                'duplicate-operation-create-invalid-history',
                'operation_create',
                self.creation_payload(),
                operation,
            )
            self.assert_current_refuses(connection, identifier)
            raise RollbackControl()
        self.execution.guard(self.owner, identifier)
        self.assert_no_new_call()

    def test_revoke_pending_denies_reserve_before_verifier_but_cold_metadata_and_cancel_remain(
        self,
    ):
        operation = self.create()
        identifier = operation['operation_id']
        revoked = self.revoke_consent('revoke-pending-compose')
        with patch.object(
            ClaudeOperationAdapter,
            'verify',
            side_effect=AssertionError('Revoked consent reached native verifier'),
        ) as verifier:
            with self.assertRaises(DENIED):
                self.execution.reserve(
                    self.owner,
                    identifier,
                    expected_generation=operation['generation'],
                    event_key='refuse-revoked-compose-reserve',
                )
        verifier.assert_not_called()
        # Reading metadata and cancelling stay possible without decrypting anything.
        with patch.object(
            self.assets.blobs,
            'read',
            side_effect=AssertionError('Cold metadata/cancel cannot decrypt'),
        ):
            self.assertEqual(
                self.f.service.get(self.owner, self.saved['authorization_id']), revoked
            )
            self.assertEqual(self.records.get(self.owner, identifier)['status'], 'pending')
            cancelled = self.execution.cancel(
                self.owner,
                identifier,
                expected_generation=operation['generation'],
                event_key='cancel-revoked-pending-compose',
            )
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assert_no_new_call()

    def test_unsupported_reserve_has_no_call_then_real_lease_default_format_refuses_and_abort_refunds(
        self,
    ):
        operation = self.create()
        identifier = operation['operation_id']
        with patch.object(ClaudeOperationAdapter, 'verify', return_value={'supported': False}):
            with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                self.execution.reserve(
                    self.owner,
                    identifier,
                    expected_generation=operation['generation'],
                    event_key='unsupported-compose-no-call',
                )
        self.assert_no_new_call()
        reserved, claim = self.reserve_and_claim(operation)
        call_id = reserved['attempts'][-1]['call_id']
        self.assertEqual(
            (self.execution.ledger.get(call_id)['purpose'], claim['status']),
            ('improve_compose', 'reserved'),
        )
        self.assertEqual(
            input_version(self.f.f.host_files.engine, 'operation'),
            1,
            'actual legacy-profile selector stays unchanged',
        )
        lease = {'expected_generation': claim['generation'], 'lease_token': claim['lease_token']}
        # The default (format 1) selector cannot materialize a compose input.
        with self.assertRaisesRegex(ValueError, 'compose_native_input2_required'):
            self.execution.materialize(self.owner, identifier, **lease)
        aborted = self.execution.abort(
            self.owner, identifier, **lease, reason='unsupported_configuration'
        )
        self.assertEqual(aborted['status'], 'not_run')
        call = self.execution.ledger.get(call_id)
        self.assertEqual(call['status'], 'refunded')
        self.assertIsNone(call['engine_at'])
        self.assertIsNone(aborted['attempts'][-1]['workspace_json'])

    def test_declared_native2_storage_prepared_grammar_and_upstream_prompt_revoke_blocks_engine_marker(
        self,
    ):
        operation = self.create()
        _reserved, claim = self.reserve_and_claim(operation)
        identifier = operation['operation_id']
        token = claim['lease_token']
        # The fixture only injects the input format; registration, model and native ACK stay real.
        with patch('improvement_native_formats.input_version', return_value=2):
            manifest = self.execution.materialize(
                self.owner, identifier, expected_generation=claim['generation'], lease_token=token
            )
            receipt = self.execution.workspace.prepare(identifier, 1, manifest)
            self.addCleanup(
                lambda: self.assertTrue(
                    self.execution.workspace.cleanup_proven(identifier, 1, receipt)
                )
            )
            prepared = self.execution.prepared(
                self.owner,
                identifier,
                expected_generation=claim['generation'],
                lease_token=token,
                receipt=receipt,
            )
        self.assertEqual((manifest['version'], prepared['status']), (2, 'prepared'))
        self.assertEqual(self.execution.workspace.validate(receipt), manifest)
        compose_task = json.loads(operation_user_prompt(manifest))['compose_task']
        self.assertEqual(compose_task['evidence_projection'], manifest['data'])
        self.assertIn('checkpoint 1 of 1', compose_task['upstream_method'])
        identity_fields = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
        self.assertEqual(
            native_wire._identity('operation', receipt),
            {key: receipt[key] for key in identity_fields},
        )
        with self.assertRaises(ValueError):
            native_wire._identity('operation', {**receipt, 'purpose': 'improve_propose'})
        self.revoke_consent('revoke-prepared-compose')
        lease = {'expected_generation': prepared['generation'], 'lease_token': token}
        with self.assertRaises(DENIED):
            self.execution.start_engine(self.owner, identifier, **lease)
        aborted = self.execution.abort(self.owner, identifier, **lease, reason='authority_changed')
        call = self.execution.ledger.get(aborted['attempts'][-1]['call_id'])
        self.assertEqual((aborted['status'], call['status']), ('not_run', 'refunded'))
        self.assertIsNone(call['engine_at'])


if __name__ == '__main__':
    unittest.main()
