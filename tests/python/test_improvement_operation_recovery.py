"""Crash recovery for one role operation.

Recovery may refund and clean up an expired attempt, but it must leave alone an owner whose
lease is still fresh or whose execution lock is still held, and it keeps the audit rows.
"""

from _paths import ROOT, SERVER  # noqa: F401

import contextlib
import importlib.util
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_improvement_operation_execution as execution_tests

# Far enough ahead that every lease from the fixture has expired.
EXPIRY_MARGIN = 600


class OperationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f = execution_tests.OperationExecutionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.execution = self.f.execution()
        self.owner = self.f.owner

    def prepare_operation(self):
        """Leave one operation in `prepared` and build the recovery service for it."""
        self.operation, self.lease_token, receipt = self.f.prepared(self.execution)
        self.operation_id = self.operation['operation_id']
        self.attempt_dir = Path(receipt['path'])
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_operation_recovery'),
            'Actual role crash recovery is absent',
        )
        from improvement_operation_recovery import OperationRecovery

        self.recovery = OperationRecovery(self.execution)

    def recover(self, *, expired=True):
        if expired:
            return self.recovery.recover(
                self.owner, self.operation_id, now=time.time() + EXPIRY_MARGIN
            )
        return self.recovery.recover(self.owner, self.operation_id)

    def current(self):
        return self.execution.get(self.owner, self.operation_id)

    def last_call(self, operation):
        return self.execution.ledger.get(operation['attempts'][-1]['call_id'])

    @contextlib.contextmanager
    def live_owner(self):
        """Hold the execution lock the way a still-running worker would."""
        lock = self.execution.workspace.acquire_execution(self.owner.brain_id, self.operation_id, 1)
        try:
            yield
        finally:
            self.execution.workspace.release_execution(lock)

    def test_expired_prepared_crash_refunds_and_cleans_without_live_source_or_native_query(self):
        self.prepare_operation()
        self.f.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-before-crash-recovery'
        )
        # Recovery works from stored state only; touching live sources is a bug.
        no_live_reads = patch.object(
            self.f.f.host,
            '_snapshot_observe',
            side_effect=AssertionError('Recovery observed live sources'),
        )
        with no_live_reads:
            summary = self.recover()
        self.assertEqual((summary['recovered'], summary['cleaned']), (1, 1))
        self.assertFalse(self.attempt_dir.exists())
        operation = self.current()
        self.assertEqual(operation['status'], 'not_run')
        self.assertEqual(self.last_call(operation)['status'], 'refunded')

    def test_live_lock_blocks_expired_recovery_until_actual_lifetime_closes(self):
        self.prepare_operation()
        with self.live_owner():
            summary = self.recover()
            self.assertEqual(summary['busy'], 1)
            self.assertEqual(self.current()['status'], 'prepared')
            self.assertTrue(self.attempt_dir.exists())
        self.assertEqual(self.recover()['cleaned'], 1)

    def test_terminal_database_does_not_allow_live_workspace_teardown(self):
        self.prepare_operation()
        with self.live_owner():
            # The row is already terminal, yet the worker still owns its folder.
            self.execution.cancel(
                self.owner,
                self.operation_id,
                expected_generation=self.operation['generation'],
                event_key='cancel-during-live-owner',
            )
            summary = self.recover()
            self.assertEqual(summary['busy'], 1)
            self.assertTrue(self.attempt_dir.exists())
        self.assertEqual(self.recover(expired=False)['cleaned'], 1)

    def test_fresh_alien_lease_is_not_stolen_and_marked_crash_is_counted(self):
        self.prepare_operation()
        self.assertEqual(self.recover(expired=False)['fresh'], 1)
        self.assertEqual(self.current()['status'], 'prepared')
        self.execution.start_engine(
            self.owner,
            self.operation_id,
            expected_generation=self.operation['generation'],
            lease_token=self.lease_token,
        )
        # Once the engine has started, an expired crash is interrupted and its call counted.
        self.assertEqual(self.recover()['recovered'], 1)
        operation = self.current()
        self.assertEqual(operation['status'], 'interrupted')
        call = self.last_call(operation)
        self.assertEqual((call['status'], call['counted']), ('interrupted', 1))


if __name__ == '__main__':
    unittest.main()
