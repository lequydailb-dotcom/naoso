"""The encrypted trail of evidence that a role worker keeps for its own operation.

What is checked: the lease holder can replay a packet byte for byte, nobody else can write,
a packet that arrives after the operation finished is kept but marked late, and a large packet
split across several blobs reads back exactly and refuses to replay once a piece is missing.
"""

from _paths import ROOT, SERVER  # noqa: F401

from contextlib import closing
import hashlib
import importlib.util
import json
import unittest
from unittest.mock import patch

import improvement_blobs
import improvement_store
import test_improvement_operation_execution as execution_tests

Conflict = improvement_store.ConflictError
# The receipt fields that tie a packet to the attempt it belongs to.
RECEIPT_FIELDS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
CHUNK_HASHES_SQL = (
    'SELECT blob_hashes_json FROM improvement_operation_observations WHERE operation_id=?'
)
# One override per field that a stranger might try to forge; each must be refused.
FORGED_FIELDS = (
    {'attempt': True},
    {'operation_id': 'foreign'},
    {'role': 'semantic_reviewer'},
    {'trial_id': 'fake-trial'},
    {'input_hash': 'f' * 64},
    {'sequence': 2},
)


def payload_digest(packet):
    return hashlib.sha256(improvement_store._json(packet).encode()).hexdigest()


class RoleWorkerTrail(unittest.TestCase):
    def setUp(self):
        base = execution_tests.OperationExecutionTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base = base
        self.owner = base.owner
        self.execution = base.execution()
        prepared = base.prepared(self.execution)
        self.row, self.lease, self.receipt = prepared
        self.operation_id = self.row['operation_id']

    def open_trail(self):
        module_present = importlib.util.find_spec('improvement_operation_evidence')
        self.assertIsNotNone(module_present, 'Real role trace is absent')
        import improvement_operation_evidence as operation_evidence

        return operation_evidence.OperationEvidence(self.execution)

    def ready_packet(self, sequence=1):
        """A worker_ready packet stamped with this attempt's receipt."""
        packet = {name: self.receipt[name] for name in RECEIPT_FIELDS}
        packet.update(version=1, sequence=sequence, type='worker_ready')
        packet['capability_hash'] = 'c' * 64
        return packet

    def engine_packet(self, sequence, event):
        """Same stamp as ready_packet, as an engine_event (those carry no capability hash)."""
        packet = self.ready_packet(sequence)
        packet.pop('capability_hash')
        packet.update(type='engine_event', event=event)
        return packet

    def write(self, trail, packet, *, lease=None, **flags):
        return trail.append(
            self.owner,
            self.operation_id,
            packet,
            lease_token=self.lease if lease is None else lease,
            expected_generation=self.row['generation'],
            **flags,
        )

    def stored_packet(self, trail, sequence):
        return trail.read(self.owner, self.operation_id, 1, sequence)

    def test_exact_replay_still_works_after_policy_off(self):
        trail = self.open_trail()
        ready = self.ready_packet()
        first = self.write(trail, ready)
        self.assertEqual(first['payload_hash'], payload_digest(ready))
        self.assertEqual(self.stored_packet(trail, 1), ready)

        # With the policy off, replaying the identical packet is answered from storage only.
        self.base.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-after-trace'
        )
        source_probe = AssertionError('Trace replay probed source')
        with patch.object(self.base.f.host, '_snapshot_observe', side_effect=source_probe):
            self.assertEqual(self.write(trail, ready), first)

        # Same sequence, different content: that is a conflict, never a replay.
        altered = dict(ready, capability_hash='f' * 64)
        with self.assertRaises(Conflict):
            self.write(trail, altered)

    def test_forged_identity_wrong_sequence_or_foreign_lease_cannot_write(self):
        trail = self.open_trail()
        for forged in FORGED_FIELDS:
            packet = {**self.ready_packet(), **forged}
            with self.subTest(change=forged), self.assertRaises((ValueError, Conflict)):
                self.write(trail, packet)
        with self.assertRaises(Conflict):
            self.write(trail, self.ready_packet(), lease='foreign')

    def test_late_packet_is_kept_but_does_not_reopen_the_aborted_operation(self):
        trail = self.open_trail()
        self.write(trail, self.ready_packet())
        lease_args = {'lease_token': self.lease}
        self.row = self.execution.start_engine(
            self.owner, self.operation_id, expected_generation=self.row['generation'], **lease_args
        )
        aborted = self.execution.abort(
            self.owner,
            self.operation_id,
            expected_generation=self.row['generation'],
            reason='cancelled',
            **lease_args,
        )
        usage = self.engine_packet(2, {'type': 'usage', 'usage': {'input_tokens': 7}})

        # Once aborted, a plain append is refused; only an explicit late one is stored.
        with self.assertRaises(Conflict):
            self.write(trail, usage)
        kept = self.write(trail, usage, late=True)
        self.assertTrue(kept['late'])
        self.assertEqual(self.stored_packet(trail, 2), usage)

        # The finished operation and its last call are left exactly as they were.
        current = self.execution.get(self.owner, self.operation_id)
        self.assertEqual(current['status'], aborted['status'])
        final_call_id = aborted['attempts'][-1]['call_id']
        self.assertEqual(self.execution.ledger.get(final_call_id)['status'], 'interrupted')

    def test_large_unicode_packet_spans_chunks_and_missing_chunk_blocks_replay(self):
        trail = self.open_trail()
        text = 'Đối soát\n' * 140000
        big = self.engine_packet(1, {'type': 'native_system', 'data': text})
        self.write(trail, big)
        self.assertEqual(self.stored_packet(trail, 1), big)

        with closing(self.base.store._conn()) as conn:
            hashes_json = conn.execute(CHUNK_HASHES_SQL, (self.operation_id,)).fetchone()[0]
        pieces = json.loads(hashes_json)
        self.assertGreater(len(pieces), 1)

        # Remove the final piece: the replay cannot be proven, so it must fail.
        blob_store = self.base.assets.blobs
        blob_store._path(self.owner.brain_id, pieces[-1]).unlink()
        with self.assertRaises(improvement_blobs.AssetUnavailable):
            self.write(trail, big)


if __name__ == '__main__':
    unittest.main()
