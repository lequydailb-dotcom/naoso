"""A bounded retry is decided from stored infrastructure evidence (observation format 2).

Also checks that the legacy (format 1) proof path decrypts only engine records.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
from contextlib import closing
import unittest
from unittest.mock import patch

from improvement_operation_adapter import ClaudeOperationAdapter
import test_improvement_native_runner_evidence as evidence_fixture
import test_improvement_operation_execution as legacy_fixture

FAKE_CAPABILITY = {'supported': True, 'capability_hash': 'c' * 64}
RETRY_EVENT_KEY = 'native-v2-bounded-retry'
IDENTITY_FIELDS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
TRANSIENT_ERROR = {'type': 'error', 'status_code': 503, 'error_type': 'ConnectionError'}


class NativeRetryHistoryTests(unittest.IsolatedAsyncioTestCase):
    kind = 'operation'
    # Borrowed helpers from the runner evidence cases; inheriting would re-run them.
    _runner_cases = evidence_fixture.RunnerEvidenceCases
    setUp = _runner_cases.setUp
    guard = _runner_cases.guard
    recorder = _runner_cases.recorder
    adapter = _runner_cases.adapter
    run_attempt = _runner_cases.run_attempt
    rows = _runner_cases.rows
    call = _runner_cases.call

    def read_raw(self, row):
        from improvement_trial_evidence import decode_trace

        return decode_trace(self.execution.blobs, self.owner.brain_id, row)

    async def retry_after(self, failed):
        return await asyncio.to_thread(
            self.execution.retry,
            self.owner,
            self.identifier,
            expected_generation=failed['generation'],
            event_key=RETRY_EVENT_KEY,
        )

    async def test_actual_observation2_transient_terminal_reserves_only_one_bounded_retry(self):
        self.mode = 'transient'
        failed = await self.run_attempt()
        self.assertEqual(failed['attempts'][-1]['failure_reason'], 'native_transient_error')
        self.assertTrue(all(self.read_raw(row)['version'] == 2 for row in self.rows()))
        first_call = self.call()
        self.assertEqual(first_call['status'], 'interrupted')
        self.assertIsNotNone(first_call['engine_at'])

        with patch.object(ClaudeOperationAdapter, 'verify', return_value=FAKE_CAPABILITY):
            retried = await self.retry_after(failed)
        # A second attempt on a fresh call, inside the original deadline.
        self.assertEqual((retried['status'], retried['attempt']), ('reserved', 2))
        self.assertEqual(retried['deadline_at'], failed['deadline_at'])
        self.assertNotEqual(retried['attempts'][-1]['call_id'], first_call['id'])
        self.assertEqual(self.execution.ledger.get(first_call['id'])['status'], 'interrupted')

        # Asking again with the same key replays the stored answer without probing.
        replay_probe = AssertionError('retry replay probed')
        with patch.object(ClaudeOperationAdapter, 'verify', side_effect=replay_probe):
            self.assertEqual(await self.retry_after(failed), retried)


class LegacyRetryHistoryTests(unittest.TestCase):
    def test_legacy_transient_proof_does_not_eagerly_decrypt_non_engine_records(self):
        from improvement_operation_evidence import OperationEvidence
        import improvement_operation_retry as retry

        operations = legacy_fixture.OperationExecutionTests()
        operations.setUp()
        self.addCleanup(operations.doCleanups)
        execution = operations.execution()
        row, lease_token, receipt = operations.prepared(execution)
        evidence = OperationEvidence(execution)
        identity = {field: receipt[field] for field in IDENTITY_FIELDS}
        operation_id = row['operation_id']

        def record(sequence, packet_type, **extra):
            packet = {'version': 1, 'sequence': sequence, 'type': packet_type, **identity, **extra}
            evidence.append(
                operations.owner,
                operation_id,
                packet,
                expected_generation=row['generation'],
                lease_token=lease_token,
            )

        record(1, 'worker_ready', capability_hash='c' * 64)
        row = execution.start_engine(
            operations.owner,
            operation_id,
            expected_generation=row['generation'],
            lease_token=lease_token,
        )
        record(2, 'engine_start_requested')
        record(3, 'engine_event', event=TRANSIENT_ERROR)

        with closing(execution.store._conn()) as connection:
            operation = execution._row(connection, operations.owner, operation_id)
            attempt = execution._attempt(connection, operation)
            trace = connection.execute(
                'SELECT * FROM improvement_operation_observations WHERE operation_id=? ORDER BY sequence',
                (operation_id,),
            ).fetchall()

        real_decode = retry.decode_trace

        def decode_engine_only(blobs, brain, item):
            self.assertEqual(
                item['kind'], 'engine_event', 'legacy retry newly decrypted a non-engine record'
            )
            return real_decode(blobs, brain, item)

        with patch.object(retry, 'decode_trace', side_effect=decode_engine_only):
            proof = retry.OperationRetry(execution)._native_proof(operation, attempt, trace)
        # The proof is the payload hash of the third record, the transient engine error.
        self.assertEqual(proof, [trace[2]['payload_hash']])


if __name__ == '__main__':
    unittest.main()
