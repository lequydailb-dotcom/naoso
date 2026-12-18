"""Workspace preparation that runs slowly or is cancelled, against the real lease and runner.

The adapter is inert, so nothing here reaches a native worker or a model.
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

# Preparation sleeps a little past a 2 second lease, so only a working heartbeat keeps the
# claim alive until it returns.
SHORT_LEASE = 2
PREPARE_DELAY = 2.4


@contextlib.contextmanager
def short_lease():
    with (
        patch.object(runner_module, 'LEASE_SECONDS', SHORT_LEASE),
        patch.object(runner_module, 'HEARTBEAT_SECONDS', 0.05),
    ):
        yield


class PreparationHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    # Borrow the trial runner fixture wholesale: same store, guard, adapter and recorder.
    _borrowed = trial_runner_tests.TrialRunnerTests
    setUp = _borrowed.setUp
    guard = _borrowed.guard
    factory = _borrowed.factory
    recorder = _borrowed.recorder
    runner = _borrowed.runner
    run_trial = _borrowed.run_trial
    call = _borrowed.call

    @property
    def workspace(self):
        return self.f.trials.workspace

    def assert_refunded_before_engine(self):
        """The call never reached the engine, was refunded, and left no attempt folder."""
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call()['status'], 'refunded')
        attempt_dir, _ = self.workspace._paths(self.trial['trial_id'], 1)
        self.assertFalse(attempt_dir.exists())

    async def test_validating_heartbeat_renews_during_slow_workspace_preparation(self):
        real_prepare = self.workspace.prepare
        real_heartbeat = self.f.trials.heartbeat
        preparing = threading.Event()
        beats_while_preparing = []

        def slow_prepare(*args, **kwargs):
            preparing.set()
            try:
                time.sleep(PREPARE_DELAY)
                return real_prepare(*args, **kwargs)
            finally:
                preparing.clear()

        def counting_heartbeat(*args, **kwargs):
            beat = real_heartbeat(*args, **kwargs)
            if preparing.is_set():
                beats_while_preparing.append(beat)
            return beat

        original_deadline = self.trial['request']['deadline_at']
        with (
            short_lease(),
            patch.object(self.workspace, 'prepare', side_effect=slow_prepare),
            patch.object(self.f.trials, 'heartbeat', side_effect=counting_heartbeat),
        ):
            result = await self.run_trial()
        self.assertEqual(result['status'], 'completed', result['attempts'])
        self.assertTrue(
            beats_while_preparing, 'Filesystem preparation must not monopolize the heartbeat mutex'
        )
        # Renewing the lease must not stretch the deadline the owner asked for.
        self.assertEqual(result['request']['deadline_at'], original_deadline)
        self.assertEqual(self.call()['status'], 'ok')

    async def test_withdrawal_during_slow_preparation_refunds_without_engine_ack(self):
        real_prepare = self.workspace.prepare

        def revoke_then_prepare(*args, **kwargs):
            self.revoked = True
            time.sleep(PREPARE_DELAY)
            return real_prepare(*args, **kwargs)

        with (
            short_lease(),
            patch.object(self.workspace, 'prepare', side_effect=revoke_then_prepare),
        ):
            result = await self.run_trial()
        self.assertEqual(result['status'], 'not_run')
        self.assertNotIn('ack', self.log)
        self.assert_refunded_before_engine()

    async def test_repeated_cancellation_holds_ownership_until_preparation_thread_ends(self):
        real_prepare = self.workspace.prepare
        prepare_started, let_prepare_finish = threading.Event(), threading.Event()

        def gated_prepare(*args, **kwargs):
            prepare_started.set()
            if not let_prepare_finish.wait(5):
                raise TimeoutError('Test preparation gate was never released')
            return real_prepare(*args, **kwargs)

        with patch.object(self.workspace, 'prepare', side_effect=gated_prepare):
            run = asyncio.create_task(self.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(prepare_started.wait, 5))
                # Cancel twice: a second cancel must not shake the task loose either.
                for _ in range(2):
                    run.cancel()
                    await asyncio.sleep(0.02)
                self.assertFalse(run.done())
                # While the preparation thread still runs, nobody else may own the brain.
                rival = self.workspace.acquire_brain_execution(self.f.owner.brain_id)
                if rival is not None:
                    rival.close()
                self.assertIsNone(
                    rival, 'Cancellation cannot release ownership before filesystem work ends'
                )
            finally:
                let_prepare_finish.set()
                settled = await asyncio.gather(run, return_exceptions=True)
        self.assertIsInstance(settled[0], asyncio.CancelledError)
        self.assert_refunded_before_engine()


if __name__ == '__main__':
    unittest.main()
