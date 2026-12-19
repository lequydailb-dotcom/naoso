"""Reading an old image decision goes to the stored SQLite row and its encrypted blob.

The live grant may have changed since; the read must not consult it or write anything.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import unittest
from contextlib import closing
from unittest.mock import patch

import test_improvement_native_decision_store as store_fixture
import improvement_store as IM
from improvement_blobs import AssetUnavailable

FOREIGN_SCOPE = '8' * 64


def _read_should_not_write(*_args, **_kwargs):
    raise AssertionError('read wrote blob')


class DecisionReadTests(unittest.TestCase):
    # Same temporary store, owner and decision helpers as the store tests. They are
    # borrowed one by one: subclassing would run the store tests a second time here.
    _store_tests = store_fixture.DecisionStoreTests
    setUp = _store_tests.setUp
    current = _store_tests.current
    persist = _store_tests.persist
    rows = _store_tests.rows
    record = _store_tests.record

    def read_back(self, principal=None, observation=None, **kwargs):
        return self.decisions.read(
            self.owner if principal is None else principal,
            store_fixture.joined() if observation is None else observation,
            scope_hash=kwargs.pop('scope_hash', self.scope),
            **kwargs,
        )

    def test_actual_historical_read_is_cold_after_policy_change_and_writes_nothing(self):
        saved = self.persist()
        self.store.set_policy(self.owner, 'off', expected_version=0, event_key='policy-change-1')
        rows_before_reads = self.rows()

        with patch.object(self.blobs, 'write', side_effect=_read_should_not_write):
            with closing(self.rs._conn()) as connection:
                first_copy = self.read_back(connection=connection)
            self.assertEqual(first_copy, saved)
            # Mutating a returned copy must not leak into the next read.
            first_copy['decision'] = 'deny'
            self.assertEqual(self.read_back(), saved)

        self.assertEqual(self.rows(), rows_before_reads)
        self.assertEqual(len(self.calls), 2, 'historical read must not call live authority')

    def test_absent_foreign_scope_modified_join_and_deleted_ciphertext_refuse(self):
        # Nothing stored yet.
        with self.assertRaises(PermissionError):
            self.read_back()

        self.persist()
        with self.assertRaises(PermissionError):
            self.read_back(scope_hash=FOREIGN_SCOPE)

        tampered = store_fixture.joined()
        tampered['native_pid'] = tampered['image']['native_pid'] = 999
        with self.assertRaises((ValueError, IM.ConflictError, AssetUnavailable)):
            self.read_back(observation=tampered)

        first_blob = self.record()['blob_hashes'][0]
        self.blobs._path('brain-a', first_blob).unlink()
        with self.assertRaises(AssetUnavailable):
            self.read_back()

    def test_denied_decision_stays_denied_and_reader_requires_account_owner(self):
        denied = self.persist(current=lambda connection, value: 'deny')
        self.assertEqual(self.read_back(), denied)

        agent = store_fixture.fixture.RS.Principal('agent', 'agent', 'brain-a')
        with self.assertRaises(PermissionError):
            self.read_back(principal=agent)

    def test_attempt_scope_binds_complete_work_area_config_identity_and_capability(self):
        attempt_scope = store_fixture.decisions.attempt_scope
        base_receipt = {
            'trial_id': 'real-trial',
            'attempt': 1,
            'input_hash': 'a' * 64,
            'path': 'synthetic-path',
        }
        base = {
            'kind': 'trial',
            'brain_id': 'brain-a',
            'receipt': base_receipt,
            'config_pin': {'profile_hash': 'b' * 64},
            'capability_hash': 'c' * 64,
        }

        def scope_with(**overrides):
            return attempt_scope(**{**base, **overrides})

        reference = attempt_scope(**base)
        self.assertEqual(reference, attempt_scope(**copy.deepcopy(base)))

        # Every one of these inputs is part of the scope, so changing it moves the hash.
        changed_inputs = [
            {'brain_id': 'brain-b'},
            {'capability_hash': 'd' * 64},
            {'config_pin': {'profile_hash': 'e' * 64}},
            {'receipt': {**base_receipt, 'path': 'other-workspace'}},
            {'receipt': {**base_receipt, 'attempt': 2}},
        ]
        for override in changed_inputs:
            self.assertNotEqual(reference, scope_with(**override))

        # A bool or zero is not a real attempt number.
        for bad_attempt in [True, 0]:
            with self.assertRaises(ValueError):
                scope_with(receipt={**base_receipt, 'attempt': bad_attempt})
        with self.assertRaises(ValueError):
            scope_with(kind='preflight')


if __name__ == '__main__':
    unittest.main()
