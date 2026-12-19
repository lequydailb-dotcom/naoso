"""Retry decisions read the infrastructure trail that was stored for the failed attempt.

Two paths are covered here:
- observation format 2: a transient engine failure earns exactly one extra attempt, and asking
  again with the same event key returns the saved answer instead of probing the engine again;
- the older format 1 proof: while building it, only engine records may be decrypted.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
from contextlib import closing
import unittest
from unittest.mock import patch

from improvement_operation_adapter import ClaudeOperationAdapter
import test_improvement_native_runner_evidence as runner_fixture
import test_improvement_operation_execution as format1_fixture

VERIFIED_ENGINE = {'supported': True, 'capability_hash': 'c' * 64}
RETRY_KEY = 'native-v2-bounded-retry'
# Receipt fields copied into every format 1 packet so the store can tie it to its attempt.
RECEIPT_FIELDS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
ENGINE_503 = {'type': 'error', 'status_code': 503, 'error_type': 'ConnectionError'}
TRACE_QUERY = (
    'SELECT * FROM improvement_operation_observations WHERE operation_id=? ORDER BY sequence'
)


class TransientRetryFromStoredTrail(unittest.IsolatedAsyncioTestCase):
    """Uses the runner evidence fixture by borrowing its methods (subclassing would rerun it)."""

    kind = 'operation'
    _source = runner_fixture.RunnerEvidenceCases
    setUp = _source.setUp
    guard = _source.guard
    recorder = _source.recorder
    adapter = _source.adapter
    run_attempt = _source.run_attempt
    rows = _source.rows
    call = _source.call

    def stored_format(self, row):
        import improvement_trial_evidence as trial_evidence

        packet = trial_evidence.decode_trace(self.execution.blobs, self.owner.brain_id, row)
        return packet['version']

    async def ask_for_retry(self, failed_row):
        return await asyncio.to_thread(
            self.execution.retry,
            self.owner,
            self.identifier,
            expected_generation=failed_row['generation'],
            event_key=RETRY_KEY,
        )

    async def test_transient_failure_on_format2_trail_gets_a_single_extra_attempt(self):
        self.mode = 'transient'
        failed = await self.run_attempt()
        last_attempt = failed['attempts'][-1]
        self.assertEqual(last_attempt['failure_reason'], 'native_transient_error')
        formats = [self.stored_format(row) for row in self.rows()]
        self.assertTrue(all(version == 2 for version in formats))
        interrupted_call = self.call()
        self.assertEqual(interrupted_call['status'], 'interrupted')
        self.assertIsNotNone(interrupted_call['engine_at'])

        with patch.object(ClaudeOperationAdapter, 'verify', return_value=VERIFIED_ENGINE):
            second = await self.ask_for_retry(failed)
        # Attempt 2 is reserved on a brand new call and keeps the first deadline.
        self.assertEqual((second['status'], second['attempt']), ('reserved', 2))
        self.assertEqual(second['deadline_at'], failed['deadline_at'])
        self.assertNotEqual(second['attempts'][-1]['call_id'], interrupted_call['id'])
        old_call = self.execution.ledger.get(interrupted_call['id'])
        self.assertEqual(old_call['status'], 'interrupted')

        # Same key again: the saved answer comes back and the engine is never probed.
        no_probe = AssertionError('retry replay probed')
        with patch.object(ClaudeOperationAdapter, 'verify', side_effect=no_probe):
            self.assertEqual(await self.ask_for_retry(failed), second)


class Format1ProofDecryptsOnlyEngineRecords(unittest.TestCase):
    def test_format1_transient_proof_leaves_non_engine_records_encrypted(self):
        import improvement_operation_evidence as operation_evidence
        import improvement_operation_retry as operation_retry

        case = format1_fixture.OperationExecutionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        execution = case.execution()
        row, lease_token, receipt = case.prepared(execution)
        operation_id = row['operation_id']
        writer = operation_evidence.OperationEvidence(execution)
        receipt_part = {name: receipt[name] for name in RECEIPT_FIELDS}

        def write_packet(sequence, packet_type, **payload):
            writer.append(
                case.owner,
                operation_id,
                {
                    'version': 1,
                    'sequence': sequence,
                    'type': packet_type,
                    **receipt_part,
                    **payload,
                },
                expected_generation=row['generation'],
                lease_token=lease_token,
            )

        write_packet(1, 'worker_ready', capability_hash='c' * 64)
        row = execution.start_engine(
            case.owner,
            operation_id,
            expected_generation=row['generation'],
            lease_token=lease_token,
        )
        write_packet(2, 'engine_start_requested')
        write_packet(3, 'engine_event', event=ENGINE_503)

        with closing(execution.store._conn()) as conn:
            stored_row = execution._row(conn, case.owner, operation_id)
            stored_attempt = execution._attempt(conn, stored_row)
            trail = conn.execute(TRACE_QUERY, (operation_id,)).fetchall()

        original_decode = operation_retry.decode_trace

        def decode_guard(blobs, brain, record):
            self.assertEqual(
                record['kind'], 'engine_event', 'legacy retry newly decrypted a non-engine record'
            )
            return original_decode(blobs, brain, record)

        retry_logic = operation_retry.OperationRetry(execution)
        with patch.object(operation_retry, 'decode_trace', side_effect=decode_guard):
            proof = retry_logic._native_proof(stored_row, stored_attempt, trail)
        # Packet 3 (the 503 from the engine) is the only evidence the proof cites.
        self.assertEqual(proof, [trail[2]['payload_hash']])


if __name__ == '__main__':
    unittest.main()
