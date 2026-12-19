"""Role leases, engine markers and settlement against the real SQL store.

All metadata is synthetic and no model is ever called. Many other test files build their
own fixture from OperationExecutionTests, so its setUp, its helpers (execution, reserve,
prepared) and its attributes (f, owner, assets, store, operation, data, trial_service) are a
shared interface; the module aliases US and UI are read from outside as well.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import json
import time
import unittest
from unittest.mock import patch

import improvement_store as IM
from improvement_operation_records import OperationRecords
from improvement_trial_service import OwnerTrialService
import test_improvement_operation_workspace as W
import test_improvement_preparation as F
import usage_store as US
import usage_index as UI

VERIFY_TARGET = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'
NATIVE_OK = {'supported': True, 'capability_hash': 'c' * 64}
OPERATION_EVENT = 'execution-test-operation'
RESERVE_EVENT = 'execution-reserve'
TO_PROPOSING_SQL = "UPDATE improvement_experiments SET phase='proposing',generation=generation+1"
SWAP_WORKSPACE_SQL = (
    'UPDATE improvement_operation_attempts SET workspace_json=?,materialization_hash=? '
    'WHERE operation_id=?'
)
BUMP_SCHEMA_SQL = 'UPDATE improvement_schema SET version=? WHERE id=1'


def native_verify(**behaviour):
    """Patch the operation adapter's verify() with the given return value or side effect."""
    return patch(VERIFY_TARGET, **behaviour)


def native_must_not_run(message):
    return native_verify(side_effect=AssertionError(message))


def acl_only(original):
    # Real subprocess calls go through only for the ACL commands the workspace needs.
    return lambda *args, **kwargs: W._acl_only(original, *args, **kwargs)


def usage_redirects(folder):
    """Where usage files and native session folders point during a test: all under `folder`."""
    events_file = folder / 'operation-events.jsonl'
    return (
        (US, '_PATH', folder / 'operation-usage.json'),
        (US, '_EVENTS_PATH', events_file),
        (US, '_TELEMETRY_ERRORS', {}),
        (UI, '_EVENTS_PATH', events_file),
        (UI, 'DB_PATH', folder / 'operation-usage-index.db'),
        (UI, '_claude_dir', lambda: str(folder / 'empty-native')),
        (UI, '_codex_dir', lambda: str(folder / 'empty-codex')),
    )


def proposal_request(definition, input_blob):
    return {
        'version': 1,
        'kind': 'propose',
        'role': 'improver',
        'purpose': 'improve_propose',
        'experiment_id': definition['experiment_id'],
        'context_id': definition['context_id'],
        'definition_hash': IM._hash(definition),
        'candidate_id': None,
        'parent_id': None,
        'input_hash': input_blob,
    }


class OperationExecutionTests(unittest.TestCase):
    def setUp(self):
        self.f = F.PreparationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.enterContext(patch('subprocess.run', side_effect=acl_only(W._REAL_RUN)))
        self.enterContext(patch('subprocess.Popen', side_effect=acl_only(W._REAL_POPEN)))
        self.owner = self.f.owner
        self.assets = self.f.assets
        self.store = self.f.store
        for module, attribute, replacement in usage_redirects(self.store.path.parent):
            self.enterContext(patch.object(module, attribute, replacement))
        self.trial_service = OwnerTrialService(self.f.host)
        self.operation = self._create_proposal_operation()

    def _create_proposal_operation(self):
        """Move the experiment into proposing, store the role input, then create the row."""
        with self.store._Tx(self.store) as tx:
            tx.execute(TO_PROPOSING_SQL)
            stored = tx.execute('SELECT definition_json FROM improvement_experiments').fetchone()
            definition = json.loads(stored[0])
        self.data = {'task': 'Return a synthetic bounded role artifact', 'evidence': []}
        input_blob = self.assets.blobs.write(self.owner.brain_id, IM._json(self.data).encode())
        records = OperationRecords(self.assets)
        with self.store._Tx(self.store) as tx:
            return records._create_in(
                tx,
                self.owner,
                proposal_request(definition, input_blob),
                input_blob,
                expected_generation=2,
                event_key=OPERATION_EVENT,
            )

    @property
    def _operation_id(self):
        return self.operation['operation_id']

    def execution(self):
        spec = importlib.util.find_spec('improvement_operation_execution')
        self.assertIsNotNone(spec, 'Actual role leases are absent')
        import improvement_operation_execution as operation_execution

        return operation_execution.OperationExecution(self.f.plans, self.trial_service)

    def _reserve_call(self, service, event_key=RESERVE_EVENT):
        return service.reserve(
            self.owner, self._operation_id, expected_generation=1, event_key=event_key
        )

    def reserve(self, service):
        with native_verify(return_value=NATIVE_OK):
            return self._reserve_call(service)

    def prepared(self, service):
        reserved = self.reserve(service)
        operation_id = reserved['operation_id']
        claim = service.claim(self.owner, operation_id, expected_generation=reserved['generation'])
        lease = {'expected_generation': claim['generation'], 'lease_token': claim['lease_token']}
        manifest = service.materialize(self.owner, operation_id, **lease)
        receipt = service.workspace.prepare(operation_id, 1, manifest)
        ready = service.prepared(self.owner, operation_id, receipt=receipt, **lease)
        return ready, claim['lease_token'], receipt

    def _leased(self):
        """A fresh service plus an attempt that is claimed, materialized and prepared."""
        service = self.execution()
        return (service, *self.prepared(service))

    def _start(self, service, row, token, **extra):
        return service.start_engine(
            self.owner,
            row['operation_id'],
            expected_generation=row['generation'],
            lease_token=token,
            **extra,
        )

    def _abort(self, service, row, token, reason):
        return service.abort(
            self.owner,
            row['operation_id'],
            expected_generation=row['generation'],
            lease_token=token,
            reason=reason,
        )

    def _last_call(self, service, row):
        return service.ledger.get(row['attempts'][-1]['call_id'])

    def _policy_off(self, event_key):
        self.assets.set_policy(self.owner, 'off', expected_version=0, event_key=event_key)

    def test_engine_marker_lands_on_the_same_call_as_the_lease_and_inputs(self):
        service = self.execution()
        self.assertIs(service.workspace.brain_barrier, self.trial_service.trials.workspace)
        lease_row, token, receipt = self.prepared(service)
        manifest = service.workspace.validate(receipt)
        self.assertEqual(manifest['data'], self.data)
        self.assertEqual(manifest['learning_origin'], 'compose')
        attempt = self._start(service, lease_row, token)['attempts'][-1]
        ledger_row = service.ledger.get(attempt['call_id'])
        self.assertEqual(
            (ledger_row['status'], ledger_row['purpose']), ('running', 'improve_propose')
        )
        self.assertEqual(ledger_row['engine_at'], attempt['engine_at'])
        self.assertIsNotNone(ledger_row['engine_at'])
        # A call that reached the engine can no longer be refunded.
        self.assertFalse(service.ledger.refund(ledger_row['id']))

    def test_abort_before_the_engine_marker_refunds_even_after_policy_off(self):
        service, lease_row, token, receipt = self._leased()
        self._policy_off('execution-off')
        with self.assertRaises(PermissionError):
            self._start(service, lease_row, token)
        settled = self._abort(service, lease_row, token, 'authority_changed')
        self.assertEqual(settled['status'], 'not_run')
        self.assertEqual(self._last_call(service, settled)['status'], 'refunded')
        self.assertTrue(service.workspace.cleanup_proven(lease_row['operation_id'], 1, receipt))

    def test_old_generation_foreign_writer_or_expired_lease_cannot_start(self):
        service, lease_row, token, _ = self._leased()
        current = lease_row['generation']
        refused = (
            (current - 1, token, None),
            (current, 'foreign-writer', None),
            (current, token, time.time() + 600),
        )
        for generation, writer, now in refused:
            context = self.subTest(generation=generation, writer=writer, now=now)
            with context, self.assertRaises(IM.ConflictError):
                service.start_engine(
                    self.owner,
                    lease_row['operation_id'],
                    expected_generation=generation,
                    lease_token=writer,
                    now=now,
                )
        self.assertIsNone(self._last_call(service, lease_row)['engine_at'])

    def test_abort_after_the_marker_keeps_the_counted_call_and_refuses_strangers(self):
        service, lease_row, token, _ = self._leased()
        lease_row = self._start(service, lease_row, token)
        self._policy_off('off-after-operation-marker')
        with self.assertRaises(IM.ConflictError):
            self._abort(service, lease_row, 'foreign-writer', 'cancelled')
        settled = self._abort(service, lease_row, token, 'cancelled')
        self.assertEqual(settled['status'], 'interrupted')
        ledger_row = self._last_call(service, settled)
        self.assertEqual((ledger_row['status'], ledger_row['counted']), ('interrupted', 1))
        self.assertIsNotNone(ledger_row['engine_at'])

    def test_attempt_pointing_at_another_operations_workspace_cannot_start(self):
        service, lease_row, token, receipt = self._leased()
        manifest = service.workspace.validate(receipt)
        manifest['operation_id'] = 'foreign-operation'
        foreign_receipt = service.workspace.prepare('foreign-operation', 1, manifest)
        swapped = (IM._json(foreign_receipt), IM._hash(manifest), lease_row['operation_id'])
        with self.store._Tx(self.store) as tx:
            tx.execute(SWAP_WORKSPACE_SQL, swapped)
        with self.assertRaisesRegex(IM.ConflictError, 'operation_materialization_changed'):
            self._start(service, lease_row, token)
        self.assertIsNone(self._last_call(service, lease_row)['engine_at'])

    def test_unsupported_native_reserves_nothing_and_later_replay_touches_nothing(self):
        service = self.execution()
        with native_verify(return_value={'supported': False}):
            with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                self._reserve_call(service, 'unsupported-operation')
        self.assertEqual(service.get(self.owner, self._operation_id)['attempts'], [])

        reserved = self.reserve(service)
        self._policy_off('off-after-reservation')
        # Replaying the same reservation must be answered from the stored row alone.
        with (
            patch.object(
                self.f.host,
                '_snapshot_observe',
                side_effect=AssertionError('Replay re-observed sources'),
            ),
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Replay decrypted input')
            ),
            native_must_not_run('Replay probed native'),
        ):
            self.assertEqual(self._reserve_call(service), reserved)

    def test_marker_present_only_on_the_call_still_blocks_a_refund(self):
        service, lease_row, token, _ = self._leased()
        call_id = lease_row['attempts'][-1]['call_id']
        # Partial or damaged history is no proof that the model went unused.
        marked = service.ledger.mark_engine(call_id, 'anthropic-cli', 'synthetic-selected-model')
        self.assertTrue(marked)
        engine_at = service.ledger.get(call_id)['engine_at']
        settled = self._abort(service, lease_row, token, 'worker_failed')
        self.assertEqual(settled['status'], 'interrupted')
        self.assertEqual(settled['attempts'][-1]['engine_at'], engine_at)
        self.assertEqual(service.ledger.get(call_id)['status'], 'interrupted')

    def test_heartbeat_needs_the_lease_holder_and_live_grant_and_keeps_generation(self):
        service, lease_row, token, _ = self._leased()
        heartbeat = getattr(service, 'heartbeat', None)
        self.assertTrue(callable(heartbeat), 'Actual operation heartbeat is absent')

        def beat(lease_token):
            return heartbeat(
                self.owner,
                lease_row['operation_id'],
                expected_generation=lease_row['generation'],
                lease_token=lease_token,
            )

        refreshed = beat(token)
        self.assertEqual(refreshed['generation'], lease_row['generation'])
        self.assertLessEqual(refreshed['attempts'][-1]['lease_until'], refreshed['deadline_at'])
        with self.assertRaises(IM.ConflictError):
            beat('foreign')
        self._policy_off('off-before-heartbeat')
        with self.assertRaises(PermissionError):
            beat(token)

    def test_unclaimed_cleanup_refuses_once_someone_holds_the_lease(self):
        service = self.execution()
        reserved = self.reserve(service)
        reject = getattr(service, 'reject_unclaimed', None)
        self.assertTrue(callable(reject), 'Actual unclaimed reservation cleanup is absent')
        claimed = service.claim(
            self.owner, reserved['operation_id'], expected_generation=reserved['generation']
        )
        with self.assertRaises(IM.ConflictError):
            reject(
                self.owner,
                reserved['operation_id'],
                expected_generation=claimed['generation'],
                reason='cancelled',
            )
        self.assertEqual(self._last_call(service, claimed)['status'], 'reserved')

    def test_cancel_before_claim_refunds_after_off_without_looking_at_sources(self):
        service = self.execution()
        reserved = self.reserve(service)
        reject = getattr(service, 'reject_unclaimed', None)
        self.assertTrue(callable(reject), 'Actual preclaim cancellation cleanup is absent')
        self._policy_off('off-before-unclaimed-refund')
        source_look = AssertionError('Cleanup re-observed source')
        with patch.object(self.f.host, '_snapshot_observe', side_effect=source_look):
            settled = reject(
                self.owner,
                reserved['operation_id'],
                expected_generation=reserved['generation'],
                reason='cancelled',
            )
        self.assertEqual(settled['status'], 'not_run')
        self.assertEqual(self._last_call(service, settled)['status'], 'refunded')

    def test_nan_infinite_or_boolean_clock_cannot_mark_the_call(self):
        service, lease_row, token, _ = self._leased()
        for bad_clock in (float('nan'), float('inf'), True):
            with self.subTest(now=bad_clock), self.assertRaises(ValueError):
                self._start(service, lease_row, token, now=bad_clock)
        self.assertIsNone(self._last_call(service, lease_row)['engine_at'])

    def test_current_schema_number_with_a_missing_role_trigger_is_not_trusted(self):
        service = self.execution()
        with self.store._Tx(self.store) as tx:
            tx.execute('DROP TRIGGER improvement_operation_attempt_scope')
        with (
            native_must_not_run('Stale schema probed native'),
            self.assertRaisesRegex(IM.ConflictError, 'operation_schema_changed'),
        ):
            self._reserve_call(service, 'forbidden-stale-schema-start')
        self.assertEqual(service.get(self.owner, self._operation_id)['attempts'], [])
        # The owner can still cancel the draft, even with the policy off.
        self._policy_off('off-despite-stale-draft-schema')
        cancelled = service.cancel(
            self.owner,
            self._operation_id,
            expected_generation=1,
            event_key='cancel-despite-stale-draft-schema',
        )
        self.assertEqual(cancelled['status'], 'cancelled')

    def test_newer_unknown_schema_is_never_trusted_even_with_old_triggers_present(self):
        service = self.execution()
        with self.store._Tx(self.store) as tx:
            tx.execute(BUMP_SCHEMA_SQL, (IM.SCHEMA_VERSION + 1,))
        with (
            native_must_not_run('Unknown schema probed native'),
            self.assertRaisesRegex(IM.SchemaError, 'unsupported_improvement_schema'),
        ):
            self._reserve_call(service, 'forbidden-future-schema-query')


if __name__ == '__main__':
    unittest.main()
