"""Storing observation2 packets: real SQLite rows, payloads in encrypted blobs.

The same cases run once for trials and once for role operations. Nothing calls a native
worker or a provider.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import json
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store
from improvement_blobs import AssetUnavailable
import test_improvement_native_observation as observation_tests
import test_improvement_operation_execution as operation_execution_tests
import test_improvement_trials as trial_tests

STORE_ERRORS = (ValueError, improvement_store.ConflictError)
DRAINED_BODY = {
    'type': 'drained',
    'root_terminal': True,
    'debug_exit': True,
    'job_active': 0,
    'guards_closed': True,
    'reason': 'completed',
}


class StorageCases:
    """Shared cases. Each concrete class sets: kind, execution, evidence, owner, store, blobs,
    row, token, receipt, identifier, identity_keys, table, attempt_table and id_column."""

    def append(self, packet, **overrides):
        options = {'lease_token': self.token, 'expected_generation': self.row['generation']}
        options.update(overrides)
        return self.evidence.append(self.owner, self.identifier, packet, **options)

    def read(self, sequence):
        return self.evidence.read(self.owner, self.identifier, 1, sequence)

    def identity(self):
        return {field: self.receipt[field] for field in self.identity_keys}

    def worker_packet(self, sequence=2, source_sequence=1, kind='engine_event'):
        """A v2 worker packet of `kind`, with the extra body fields that kind requires."""
        body = {'type': kind, **self.identity()}
        if kind == 'engine_event':
            body['event'] = {'type': 'usage', 'usage': None, 'content': 'Đối soát 😀\r\n\x00'}
        if kind == 'worker_ready':
            body['capability_hash'] = 'd' * 64
        if kind == 'worker_complete':
            body['tool_denials'] = []
            if self.kind == 'trial':
                body['fixture_events'] = []
        return observation_tests.packet(
            body, sequence=sequence, source='worker', source_sequence=source_sequence
        )

    def v1_packet(self, sequence=1):
        return {
            'version': 1,
            'sequence': sequence,
            'type': 'worker_ready',
            'capability_hash': 'd' * 64,
            **self.identity(),
        }

    def stored_rows(self):
        query = (
            f'SELECT * FROM {self.table} WHERE {self.id_column}=? AND attempt=1 ORDER BY sequence'
        )
        with closing(self.store._conn()) as conn:
            return conn.execute(query, (self.identifier,)).fetchall()

    def first_blob(self, row_index):
        chunk_hashes = json.loads(self.stored_rows()[row_index]['blob_hashes_json'])
        return self.blobs._path(self.owner.brain_id, chunk_hashes[0])

    def end_attempt(self):
        """Start the engine, then end the attempt the way this kind ends it."""
        self.row = self.execution.start_engine(
            self.owner,
            self.identifier,
            expected_generation=self.row['generation'],
            lease_token=self.token,
        )
        if self.kind == 'trial':
            return self.execution.cancel(
                self.owner,
                self.identifier,
                expected_generation=self.row['generation'],
                event_key='storage-cancel',
            )
        return self.execution.abort(
            self.owner,
            self.identifier,
            expected_generation=self.row['generation'],
            lease_token=self.token,
            reason='cancelled',
        )

    def test_v2_encrypted_roundtrip_metadata_exact_hash_defensive_and_rerun(self):
        offer_stored = self.append(observation_tests.offer())
        event = self.worker_packet()
        event_stored = self.append(event)
        self.assertEqual(event_stored['kind'], 'engine_event')
        self.assertEqual(
            event_stored['payload_hash'],
            hashlib.sha256(observation_tests.canonical(event)).hexdigest(),
        )
        # Replaying either packet returns the row already stored.
        self.assertEqual(self.append(event), event_stored)
        self.assertEqual(self.append(observation_tests.offer()), offer_stored)
        read_copy = self.read(2)
        self.assertEqual(read_copy, event)
        read_copy['body']['event']['content'] = 'mutated'
        self.assertEqual(self.read(2), event)
        self.assertEqual(
            [row['kind'] for row in self.stored_rows()], ['launch_offer', 'engine_event']
        )
        # What sits on disk is not the plaintext packet.
        self.assertNotEqual(self.first_blob(1).read_bytes(), observation_tests.canonical(event))
        changed_usage = copy.deepcopy(event)
        changed_usage['body']['event']['usage'] = {'input_tokens': 9}
        with self.assertRaises(improvement_store.ConflictError):
            self.append(changed_usage)

    def test_v2_completion_permits_actual_flush_then_freezes_active_trace(self):
        self.append(observation_tests.offer())
        self.append(self.worker_packet(kind='worker_complete'))
        drained = observation_tests.packet(DRAINED_BODY, sequence=3, source_sequence=2)
        drained_stored = self.append(drained)
        self.assertEqual(drained_stored['kind'], 'drained')
        self.assertEqual(self.append(drained), drained_stored)
        # After `drained`, no further worker packet is accepted.
        with self.assertRaises(improvement_store.ConflictError):
            self.append(self.worker_packet(4, 2))

    def test_no_v1_packet_can_join_v2_attempt(self):
        self.append(observation_tests.offer())
        with self.assertRaises(STORE_ERRORS):
            self.append(self.v1_packet(2))
        self.assertEqual(len(self.stored_rows()), 1)

    def test_no_v2_rerun_or_append_can_join_v1_attempt(self):
        v1_stored = self.append(self.v1_packet())
        with self.assertRaises(STORE_ERRORS):
            self.append(observation_tests.offer())
        event = self.worker_packet()
        with self.assertRaises(STORE_ERRORS):
            self.append(event)
        self.assertEqual(self.append(self.v1_packet()), v1_stored)

    def test_v2_alien_incarnation_identity_and_global_source_gap_refuse(self):
        self.append(observation_tests.offer())
        foreign_input = self.worker_packet()
        foreign_input['body']['input_hash'] = 'f' * 64
        rejected = [
            self.worker_packet(3),  # skips global sequence 2
            self.worker_packet(2, 2),  # skips worker sequence 1
            {**self.worker_packet(), 'worker_birth': 401},
            {**self.worker_packet(), 'launch_nonce': '9' * 64},
            foreign_input,
        ]
        for packet in rejected:
            with self.subTest(value=packet), self.assertRaises(STORE_ERRORS):
                self.append(packet)
        self.assertEqual(len(self.stored_rows()), 1)

    def test_tardy_gapped_usage_requires_original_writer_and_never_reopens_authority(self):
        self.append(observation_tests.offer())
        ended = self.end_attempt()
        late_usage = self.worker_packet(9, 7)
        # Late packets need the explicit late flag and the lease of the original writer.
        with self.assertRaises(improvement_store.ConflictError):
            self.append(late_usage)
        with self.assertRaises(improvement_store.ConflictError):
            self.append(late_usage, late=True, attempt=1, lease_token='foreign')
        late_stored = self.append(late_usage, late=True, attempt=1)
        self.assertTrue(late_stored['late'])
        self.assertEqual(self.read(9), late_usage)
        # Gaps are allowed after the end, in any order, and replay still matches.
        self.append(self.worker_packet(5, 3), late=True, attempt=1)
        self.assertEqual(self.append(late_usage, late=True, attempt=1), late_stored)
        current = self.execution.get(self.owner, self.identifier)
        self.assertEqual(
            (current['status'], current['generation']), (ended['status'], ended['generation'])
        )
        first_call = self.execution.ledger.get(current['attempts'][0]['call_id'])
        self.assertEqual(first_call['status'], 'interrupted')

    def test_tardy_usage_without_first_binding_anchor_fails_explicitly(self):
        self.end_attempt()
        with self.assertRaisesRegex(STORE_ERRORS, 'binding_anchor_missing'):
            self.append(self.worker_packet(9, 7), late=True, attempt=1)
        self.assertEqual(self.stored_rows(), [])

    def test_prior_encrypted_anchor_must_confirm_for_read_append_and_rerun(self):
        self.append(observation_tests.offer())
        self.first_blob(0).unlink()
        for action in (
            lambda: self.read(1),
            lambda: self.append(self.worker_packet()),
            lambda: self.append(observation_tests.offer()),
        ):
            with self.subTest(action=action), self.assertRaises(AssetUnavailable):
                action()

    def test_v2_second_lease_check_after_actual_encrypted_write_stops_commit(self):
        self.append(observation_tests.offer())
        lease_query = (
            f'SELECT lease_until FROM {self.attempt_table} WHERE {self.id_column}=? AND attempt=1'
        )
        with closing(self.store._conn()) as conn:
            lease_until = conn.execute(lease_query, (self.identifier,)).fetchone()[0]
        # The clock reads just inside the lease until the blob is written, then just past it.
        now = [lease_until - 1]
        real_write = self.blobs.write

        def write_then_expire(*args, **kwargs):
            digest = real_write(*args, **kwargs)
            now[0] = lease_until + 1
            return digest

        with (
            patch.object(time, 'time', side_effect=lambda: now[0]),
            patch.object(self.blobs, 'write', side_effect=write_then_expire),
        ):
            with self.assertRaises(improvement_store.ConflictError):
                self.append(self.worker_packet())
        self.assertEqual(len(self.stored_rows()), 1)


class TrialObservationStorageTests(StorageCases, unittest.TestCase):
    kind = 'trial'
    id_column = 'trial_id'
    table = 'improvement_trial_observations'
    attempt_table = 'improvement_trial_attempts'
    identity_keys = ('trial_id', 'attempt', 'input_hash')

    def setUp(self):
        from improvement_trial_evidence import TrialEvidence

        self.fixture = trial_tests.TrialStoreTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.execution = self.fixture.trials
        self.row, self.token = self.fixture.prepared()
        self.owner = self.fixture.owner
        self.store = self.fixture.rs
        self.blobs = self.fixture.assets.blobs
        self.identifier = self.row['trial_id']
        self.evidence = TrialEvidence(self.execution)
        # Trials keep their receipt in the attempt row rather than handing it back.
        with closing(self.store._conn()) as conn:
            stored = conn.execute(
                'SELECT workspace_json FROM improvement_trial_attempts WHERE trial_id=? AND attempt=1',
                (self.identifier,),
            ).fetchone()[0]
        self.receipt = json.loads(stored)


class OperationObservationStorageTests(StorageCases, unittest.TestCase):
    kind = 'operation'
    id_column = 'operation_id'
    table = 'improvement_operation_observations'
    attempt_table = 'improvement_operation_attempts'
    identity_keys = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')

    def setUp(self):
        from improvement_operation_evidence import OperationEvidence

        self.fixture = operation_execution_tests.OperationExecutionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.execution = self.fixture.execution()
        self.row, self.token, self.receipt = self.fixture.prepared(self.execution)
        self.owner = self.fixture.owner
        self.store = self.fixture.store
        self.blobs = self.fixture.assets.blobs
        self.identifier = self.row['operation_id']
        self.evidence = OperationEvidence(self.execution)


if __name__ == '__main__':
    unittest.main()
