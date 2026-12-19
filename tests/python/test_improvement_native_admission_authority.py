"""Trial admission and operation reservation bind the live grant before native verification.

Real admission SQL and source checks run; only the verifier is a stand-in, so no CLI or
model starts. A replay of an earlier admission must come from history without probing.
"""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_operation_adapter import ClaudeOperationAdapter
import test_improvement_trial_admission as trial_fixture
import test_improvement_operation_execution as operation_fixture

FAKE_CAPABILITY = {'supported': True, 'capability_hash': 'c' * 64}


class _BoundAuthorityProbe:
    """Builds a verify() stand-in that inspects the authority bound to the adapter.

    The concrete class supplies self.base (the borrowed fixture), boundary_of(adapter)
    and assert_nothing_reserved().
    """

    def probing_verifier(self, *, failure_message, revoke, event_key, result):
        scopes_seen = []

        def verify(adapter):
            boundary = self.boundary_of(adapter)
            self.assertIsNotNone(boundary, failure_message)
            self.assertIs(boundary.assets, self.base.assets)
            self.assertIs(boundary.principal, self.base.owner)
            self.assert_nothing_reserved()
            self.assert_still_allowed(boundary)
            if revoke:
                self.base.assets.set_policy(
                    self.base.owner, 'off', expected_version=0, event_key=event_key
                )
            # The bound snapshot keeps answering 'allow'; the revocation is caught later
            # when the admission re-reads the policy.
            self.assert_still_allowed(boundary)
            scopes_seen.append(boundary.scope_hash)
            return result()

        return verify, scopes_seen

    def assert_still_allowed(self, boundary):
        with self.base.store._Tx(self.base.store) as connection:
            self.assertEqual(boundary.current(connection, None), 'allow')


class TrialAdmissionAuthorityTests(_BoundAuthorityProbe, unittest.TestCase):
    def setUp(self):
        self.base = trial_fixture.AdmissionTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        # The fixture stubs verify() itself; this test installs its own.
        self.base.verify_patch.stop()

    def boundary_of(self, adapter):
        return adapter._native_boundary

    def assert_nothing_reserved(self):
        self.base.assert_no_admission()

    def check(self, *, revoke=False):
        verify, scopes_seen = self.probing_verifier(
            failure_message='actual owner admission must bind before native verification',
            revoke=revoke,
            event_key='native-admission-revoke',
            result=lambda: self.base.verified,
        )
        with patch.object(ClaudeTrialAdapter, 'verify', verify):
            if revoke:
                with self.assertRaisesRegex(ValueError, 'trial_native_unavailable'):
                    self.base.admit()
                self.base.assert_no_admission()
                return scopes_seen

            admitted = self.base.admit()
            self.assertEqual(self.base.count('agent_calls'), 1)
            replay_probe = AssertionError('historical replay probed')
            with patch.object(ClaudeTrialAdapter, 'verify', side_effect=replay_probe):
                self.assertEqual(self.base.admit(), admitted)
        return scopes_seen

    def test_actual_account_owner_admission_binds_fresh_authority_before_reservation_and_replay_stays_historical(
        self,
    ):
        self.assertEqual(len(self.check()), 1)

    def test_policy_revocation_between_preflight_image_decisions_cannot_reserve_attempt_run_or_call(
        self,
    ):
        self.assertEqual(self.check(revoke=True), [])


class OperationAdmissionAuthorityTests(_BoundAuthorityProbe, unittest.TestCase):
    def setUp(self):
        self.base = operation_fixture.OperationExecutionTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.execution = self.base.execution()

    def boundary_of(self, adapter):
        return adapter._native._native_boundary

    def reserve(self, generation=1):
        return self.execution.reserve(
            self.base.owner,
            self.base.operation['operation_id'],
            expected_generation=generation,
            event_key='native-operation-admission',
        )

    def count_rows(self, connection, table):
        return connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]

    def assert_nothing_reserved(self):
        with closing(self.base.store._conn()) as connection:
            self.assertEqual(self.count_rows(connection, 'improvement_operation_attempts'), 0)
            self.assertEqual(self.count_rows(connection, 'agent_calls'), 0)

    def check(self, *, revoke=False):
        verify, scopes_seen = self.probing_verifier(
            failure_message='actual operation reserve must bind before native verification',
            revoke=revoke,
            event_key='native-operation-revoke',
            result=lambda: FAKE_CAPABILITY,
        )
        with patch.object(ClaudeOperationAdapter, 'verify', verify):
            if revoke:
                with self.assertRaises(PermissionError):
                    self.reserve()
                self.assert_nothing_reserved()
                return scopes_seen

            reserved = self.reserve()
            self.assertEqual(len(reserved['attempts']), 1)
            replay_probe = AssertionError('historical replay probed')
            with patch.object(ClaudeOperationAdapter, 'verify', side_effect=replay_probe):
                self.assertEqual(self.reserve(), reserved)
        return scopes_seen

    def test_actual_operation_reservation_binds_fresh_authority_before_attempt_and_call(self):
        self.assertEqual(len(self.check()), 1)

    def test_policy_revocation_between_operation_preflight_images_cannot_reserve(self):
        self.assertEqual(self.check(revoke=True), [])

    def test_stale_operation_generation_refuses_before_any_native_preflight(self):
        stale_probe = AssertionError('stale generation probed native')
        with patch.object(ClaudeOperationAdapter, 'verify', side_effect=stale_probe):
            with self.assertRaisesRegex(IM.ConflictError, 'operation_state_stale'):
                self.reserve(generation=2)
        self.assert_nothing_reserved()


if __name__ == '__main__':
    unittest.main()
