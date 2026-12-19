"""Stopping an experiment drains the real local trial tasks it owns.

That includes workers whose database row already says terminal, reservations still
being committed, and cleanup that the caller tries to cancel.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import threading
import unittest
from unittest.mock import patch

from improvement_trial_tasks import TrialTasks
import test_improvement_trial_runner as runner_fixture


class HeldCall:
    """Wraps a blocking call: run it, signal 'entered', then wait to be let go."""

    def __init__(self, real_call, timeout_message, *, keep_result=True):
        self.real_call = real_call
        self.timeout_message = timeout_message
        self.keep_result = keep_result
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, *args, **kwargs):
        result = self.real_call(*args, **kwargs)
        self.entered.set()
        if not self.release.wait(10):
            raise AssertionError(self.timeout_message)
        return result if self.keep_result else None

    async def wait_entered(self, timeout=10):
        return await asyncio.to_thread(self.entered.wait, timeout)


class ExperimentTaskDrainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runner = runner_fixture.TrialRunnerTests()
        self.runner.setUp()
        self.addCleanup(self.runner.usage_patch.stop)
        self.trials = self.runner.f.trials
        self.owner = self.runner.f.owner
        self.tasks = TrialTasks(self.trials, self.runner.runner())
        self.addAsyncCleanup(self.tasks.close)
        self.request = copy.deepcopy(self.runner.f.request)

    def drain_method(self):
        drain = getattr(self.tasks, 'drain_owned', None)
        self.assertTrue(callable(drain), 'Scoped owned-task drain is absent')
        return drain

    async def running(self):
        """Start a trial whose synthetic worker hangs at its third observation."""
        self.runner.hang = True
        record = await self.tasks.start(self.owner, self.request, event_key='drain-owned-start')
        await asyncio.wait_for(self.runner.acked.wait(), 10)
        for _ in range(1000):
            if 'observe:3' in self.runner.log:
                return record
            await asyncio.sleep(0.005)
        self.fail('Synthetic worker did not reach its actual blocking yield')

    async def cancel_row(self, trial_id, event_key):
        """Mark the trial cancelled in the database; any live worker is left alone."""
        current = await asyncio.to_thread(self.trials.get, self.owner, trial_id)
        await asyncio.to_thread(
            self.trials.cancel,
            self.owner,
            trial_id,
            expected_generation=current['generation'],
            event_key=event_key,
        )
        return current

    async def test_db_terminal_record_does_not_hide_a_still_owned_worker(self):
        drain = self.drain_method()
        record = await self.running()
        trial_id = record['trial_id']
        await self.cancel_row(trial_id, 'db-terminal-before-task-drain')
        self.assertFalse(self.runner.closed.is_set())

        await drain(self.owner, [trial_id])
        self.assertTrue(self.runner.closed.is_set())
        self.assertNotIn((self.owner.brain_id, trial_id), self.tasks._tasks)
        attempt_dir, _ = self.trials.workspace._paths(trial_id, 1)
        self.assertFalse(attempt_dir.exists())

    async def test_drain_waits_for_matching_committed_reservation_before_task_snapshot(self):
        drain = self.drain_method()
        held_reserve = HeldCall(self.trials.reserve, 'Technical reservation wait was not released')
        with patch.object(self.trials, 'reserve', side_effect=held_reserve):
            start_task = asyncio.create_task(
                self.tasks.start(self.owner, self.request, event_key='committing-before-drain')
            )
            try:
                self.assertTrue(await held_reserve.wait_entered())
                # The reservation is committed but not yet handed to the task table.
                current = await self.cancel_row(
                    self.runner.trial['trial_id'], 'stop-committed-before-register'
                )
                drain_task = asyncio.create_task(drain(self.owner, [current['trial_id']]))
                await asyncio.sleep(0.02)
                self.assertFalse(
                    drain_task.done(),
                    'Drain took its task snapshot before the reservation handed off',
                )
                held_reserve.release.set()
                await start_task
                await drain_task
            finally:
                held_reserve.release.set()
                await asyncio.gather(start_task, return_exceptions=True)
        self.assertEqual(self.runner.adapters, [])
        self.assertEqual(self.tasks._tasks, {})

    async def test_foreign_brain_cannot_drain_a_local_account_owner_worker(self):
        drain = self.drain_method()
        record = await self.running()
        with self.assertRaises(PermissionError):
            await drain(self.runner.f.other, [record['trial_id']])
        self.assertFalse(self.runner.closed.is_set())

    async def test_repeated_caller_cancellation_cannot_abandon_owned_tidy(self):
        drain = self.drain_method()
        record = await self.running()
        trial_id = record['trial_id']
        await self.cancel_row(trial_id, 'terminal-before-slow-drain')
        held_cleanup = HeldCall(
            self.trials.workspace.cleanup,
            'Technical cleanup wait was not released',
            keep_result=False,
        )

        with patch.object(self.trials.workspace, 'cleanup', side_effect=held_cleanup):
            drain_task = asyncio.create_task(drain(self.owner, [trial_id]))
            try:
                self.assertTrue(await held_cleanup.wait_entered())
                # Two cancels in a row still must not abandon the cleanup in flight.
                drain_task.cancel()
                drain_task.cancel()
                await asyncio.sleep(0.02)
                self.assertFalse(drain_task.done())
                held_cleanup.release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await drain_task
            finally:
                held_cleanup.release.set()
                await asyncio.gather(drain_task, return_exceptions=True)
        self.assertTrue(self.runner.closed.is_set())
        self.assertEqual(self.tasks._tasks, {})

    async def test_owned_drain_remains_available_during_or_after_supervisor_close(self):
        drain = self.drain_method()
        record = await self.running()
        await self.tasks.close()
        await drain(self.owner, [record['trial_id']])
        self.assertEqual(self.tasks._tasks, {})
        self.assertTrue(self.runner.closed.is_set())

    async def test_empty_scope_never_joins_an_unrelated_same_brain_reservation(self):
        held_reserve = HeldCall(self.trials.reserve, 'Unrelated reservation was not released')
        with patch.object(self.trials, 'reserve', side_effect=held_reserve):
            start_task = asyncio.create_task(
                self.tasks.start(
                    self.owner, self.request, event_key='unrelated-same-brain-reservation'
                )
            )
            drain_task = None
            try:
                self.assertTrue(await held_reserve.wait_entered())
                drain_task = asyncio.create_task(self.tasks.drain_owned(self.owner, []))
                # The unrelated reservation stays blocked until the empty drain has really
                # returned; waiting a fixed time would prove nothing.
                await asyncio.wait_for(asyncio.shield(drain_task), 5)
                self.assertTrue(
                    drain_task.done(), 'An empty experiment scope waited for unrelated admission'
                )
                self.assertFalse(held_reserve.release.is_set())
                await drain_task
                self.assertFalse(start_task.done())
            finally:
                held_reserve.release.set()
                pending = [start_task] if drain_task is None else [start_task, drain_task]
                await asyncio.gather(*pending, return_exceptions=True)


if __name__ == '__main__':
    unittest.main()
