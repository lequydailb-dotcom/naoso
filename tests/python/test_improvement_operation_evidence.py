"""The encrypted evidence trace a role worker writes for its operation.

Covers exact replay by the writer that holds the lease, refusal of anyone else, late
observations after the operation ended, and a trace split over several blobs.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import json
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store
from improvement_blobs import AssetUnavailable
import test_improvement_operation_execution as execution_tests

RECEIPT_FIELDS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
CHUNK_HASHES_SQL = (
    'SELECT blob_hashes_json FROM improvement_operation_observations WHERE operation_id=?'
)


class OperationProofTests(unittest.TestCase):
    def setUp(self):
        self.f = execution_tests.OperationExecutionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.execution = self.f.execution()
        self.row, self.token, self.receipt = self.f.prepared(self.execution)
        self.owner = self.f.owner
        self.operation_id = self.row['operation_id']

    def evidence(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_operation_evidence'), 'Real role trace is absent'
        )
        from improvement_operation_evidence import OperationEvidence

        return OperationEvidence(self.execution)

    def packet(self, sequence=1):
        """A worker_ready packet carrying this attempt's receipt identity."""
        identity = {field: self.receipt[field] for field in RECEIPT_FIELDS}
        return {
            'version': 1,
            'sequence': sequence,
            'type': 'worker_ready',
            'capability_hash': 'c' * 64,
            **identity,
        }

    def engine_event(self, sequence, event):
        """Same identity as `packet`, but an engine_event, which has no capability hash."""
        packet = {**self.packet(sequence), 'type': 'engine_event', 'event': event}
        del packet['capability_hash']
        return packet

    def append(self, evidence, packet, **options):
        return evidence.append(
            self.owner,
            self.operation_id,
            packet,
            lease_token=self.token,
            expected_generation=self.row['generation'],
            **options,
        )

    def read_back(self, evidence, sequence):
        return evidence.read(self.owner, self.operation_id, 1, sequence)

    def test_exact_encrypted_trace_rerun_remains_fresh_after_off(self):
        evidence = self.evidence()
        ready = self.packet()
        stored = self.append(evidence, ready)
        expected_hash = hashlib.sha256(improvement_store._json(ready).encode()).hexdigest()
        self.assertEqual(stored['payload_hash'], expected_hash)
        self.assertEqual(self.read_back(evidence, 1), ready)
        # Turn the policy off: an exact replay must still succeed, from stored data alone.
        self.f.assets.set_policy(self.owner, 'off', expected_version=0, event_key='off-after-trace')
        no_source_probe = patch.object(
            self.f.f.host,
            '_snapshot_observe',
            side_effect=AssertionError('Trace replay probed source'),
        )
        with no_source_probe:
            self.assertEqual(self.append(evidence, ready), stored)
        # A different packet under the same sequence is a conflict, not a replay.
        with self.assertRaises(improvement_store.ConflictError):
            self.append(evidence, {**ready, 'capability_hash': 'f' * 64})

    def test_alien_writer_identity_and_sequence_may_not_append(self):
        evidence = self.evidence()
        for change in (
            {'attempt': True},
            {'operation_id': 'foreign'},
            {'role': 'semantic_reviewer'},
            {'trial_id': 'fake-trial'},
            {'input_hash': 'f' * 64},
            {'sequence': 2},
        ):
            with (
                self.subTest(change=change),
                self.assertRaises((ValueError, improvement_store.ConflictError)),
            ):
                self.append(evidence, {**self.packet(), **change})
        with self.assertRaises(improvement_store.ConflictError):
            evidence.append(
                self.owner,
                self.operation_id,
                self.packet(),
                lease_token='foreign',
                expected_generation=self.row['generation'],
            )

    def test_tardy_actual_writer_observation_is_preserved_without_reopening_terminal_operation(
        self,
    ):
        evidence = self.evidence()
        self.append(evidence, self.packet())
        self.row = self.execution.start_engine(
            self.owner,
            self.operation_id,
            expected_generation=self.row['generation'],
            lease_token=self.token,
        )
        aborted = self.execution.abort(
            self.owner,
            self.operation_id,
            expected_generation=self.row['generation'],
            lease_token=self.token,
            reason='cancelled',
        )
        usage = self.engine_event(2, {'type': 'usage', 'usage': {'input_tokens': 7}})
        # After the abort, only an explicit late append is accepted, and it is marked late.
        with self.assertRaises(improvement_store.ConflictError):
            self.append(evidence, usage)
        stored = self.append(evidence, usage, late=True)
        self.assertTrue(stored['late'])
        self.assertEqual(self.read_back(evidence, 2), usage)
        # Storing it changes nothing about the finished operation or its call.
        self.assertEqual(
            self.execution.get(self.owner, self.operation_id)['status'], aborted['status']
        )
        last_call = self.execution.ledger.get(aborted['attempts'][-1]['call_id'])
        self.assertEqual(last_call['status'], 'interrupted')

    def test_multichunk_unicode_trace_is_exact_and_absent_chunk_may_not_rerun_as_verified(self):
        evidence = self.evidence()
        large = self.engine_event(1, {'type': 'native_system', 'data': 'Đối soát\n' * 140000})
        self.append(evidence, large)
        self.assertEqual(self.read_back(evidence, 1), large)
        with closing(self.f.store._conn()) as conn:
            row = conn.execute(CHUNK_HASHES_SQL, (self.operation_id,)).fetchone()
        chunk_hashes = json.loads(row[0])
        self.assertGreater(len(chunk_hashes), 1)
        # Lose the last chunk: a replay can no longer be verified and must not pass as one.
        self.f.assets.blobs._path(self.owner.brain_id, chunk_hashes[-1]).unlink()
        with self.assertRaises(AssetUnavailable):
            self.append(evidence, large)


if __name__ == '__main__':
    unittest.main()
