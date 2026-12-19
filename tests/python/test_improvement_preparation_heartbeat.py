"""Slow or cancelled workspace preparation, run through the real lease and trial runner.

The adapter does nothing, so no native worker or model is ever reached.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import contextlib
import threading
import time
import unittest
from unittest.mock import patch

import improvement_trial_runner as runner_module
import test_improvement_trial_runner as trial_runner_tests

# The lease is cut to 2 seconds and preparation takes 2.4, so the claim survives only if
# the heartbeat keeps renewing it while the filesystem work is going on.
LEASE = 2
SLOW_PREPARE = 2.4
GATE_SECONDS = 5


@contextlib.contextmanager
def short_lease():
    with (
        patch.object(runner_module, 'LEASE_SECONDS', LEASE),
        patch.object(runner_module, 'HEARTBEAT_SECONDS', 0.05),
    ):
        yield


class PreparationHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the trial runner fixture as is: its store, guard, adapter and recorder.
    _fixture = trial_runner_tests.TrialRunnerTests
    setUp = _fixture.setUp
    guard = _fixture.guard
    factory = _fixture.factory
    recorder = _fixture.recorder
    runner = _fixture.runner
    run_trial = _fixture.run_trial
    call = _fixture.call

    @property
    def workspace(self):
        return self.f.trials.workspace

    def wrap_prepare(self, before):
        """Patch workspace.prepare so ``before()`` runs first, then the real prepare."""
        real = self.workspace.prepare

        def wrapped(*args, **kwargs):
            before()
            return real(*args, **kwargs)

        return patch.object(self.workspace, 'prepare', side_effect=wrapped)

    def assert_refunded_before_engine(self):
        """No engine contact, a refunded call, and no attempt folder left behind."""
        call = self.call()
        self.assertIsNone(call['engine_at'])
        self.assertEqual(self.call()['status'], 'refunded')
        folder = self.workspace._paths(self.trial['trial_id'], 1)[0]
        self.assertFalse(folder.exists())

    async def test_validating_heartbeat_renews_during_slow_workspace_preparation(self):
        trials = self.f.trials
        real_heartbeat = trials.heartbeat
        in_prepare = threading.Event()
        renewals = []
        real_prepare = self.workspace.prepare

        def slow_prepare(*args, **kwargs):
            in_prepare.set()
            try:
                time.sleep(SLOW_PREPARE)
                return real_prepare(*args, **kwargs)
            finally:
                in_prepare.clear()

        def heartbeat_spy(*args, **kwargs):
            renewed = real_heartbeat(*args, **kwargs)
            if in_prepare.is_set():
                renewals.append(renewed)
            return renewed

        requested_deadline = self.trial['request']['deadline_at']
        with (
            short_lease(),
            patch.object(self.workspace, 'prepare', side_effect=slow_prepare),
            patch.object(trials, 'heartbeat', side_effect=heartbeat_spy),
        ):
            outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'completed', outcome['attempts'])
        self.assertTrue(renewals, 'Filesystem preparation must not monopolize the heartbeat mutex')
        # A renewed lease leaves the owner's requested deadline untouched.
        self.assertEqual(outcome['request']['deadline_at'], requested_deadline)
        self.assertEqual(self.call()['status'], 'ok')

    async def test_withdrawal_during_slow_preparation_refunds_without_engine_ack(self):
        def withdraw_and_stall():
            self.revoked = True
            time.sleep(SLOW_PREPARE)

        with short_lease(), self.wrap_prepare(withdraw_and_stall):
            outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assertNotIn('ack', self.log)
        self.assert_refunded_before_engine()

    async def test_repeated_cancellation_holds_ownership_until_preparation_thread_ends(self):
        entered, release = threading.Event(), threading.Event()

        def wait_for_release():
            entered.set()
            if not release.wait(GATE_SECONDS):
                raise TimeoutError('Test preparation gate was never released')

        with self.wrap_prepare(wait_for_release):
            task = asyncio.create_task(self.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, GATE_SECONDS))
                # Two cancels in a row; neither may let the task finish early.
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0.02)
                self.assertFalse(task.done())
                # The preparation thread is still busy, so the brain must stay owned.
                other = self.workspace.acquire_brain_execution(self.f.owner.brain_id)
                if other is not None:
                    other.close()
                self.assertIsNone(
                    other, 'Cancellation cannot release ownership before filesystem work ends'
                )
            finally:
                release.set()
                outcomes = await asyncio.gather(task, return_exceptions=True)
        self.assertIsInstance(outcomes[0], asyncio.CancelledError)
        self.assert_refunded_before_engine()


if __name__ == '__main__':
    unittest.main()
