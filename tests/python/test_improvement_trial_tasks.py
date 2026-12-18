"""The process-owned trial supervisor, run against real trial storage and the real runner.

No native engine process is started and no model is queried: the runner fixture supplies a fake
adapter, so these tests only exercise who owns a dispatch and how start, cancel and close interact.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib.util
import threading
import unittest
from unittest.mock import patch

import improvement_store as IM
import test_improvement_trial_runner as fixtures

if importlib.util.find_spec('improvement_trial_tasks'):
    import improvement_trial_tasks as runtime
else:
    runtime = None

SHUTDOWN_INCOMPLETE = 'trial_shutdown_incomplete'
STORAGE_DOWN = 'synthetic storage unavailable'


async def _poll(condition, attempts, delay):
    """Re-check `condition` until it holds or the attempts run out; report whether it held."""
    for _ in range(attempts):
        if condition():
            return True
        await asyncio.sleep(delay)
    return condition()


def _paused_after(original):
    """Wrap a blocking storage call so it finishes its work, then parks until released.

    Returns the wrapper plus two events: `entered` fires once the real call has committed,
    `release` lets the parked thread return its result.
    """
    entered = threading.Event()
    release = threading.Event()

    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        release.wait(10)
        return result

    return wrapper, entered, release


def _offline(*args, **kwargs):
    raise OSError(STORAGE_DOWN)


class TrialJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(runtime, 'Process-owned trial task supervisor is missing')
        self.runner_case = fixtures.TrialRunnerTests()
        self.runner_case.setUp()
        self.addCleanup(self.runner_case.doCleanups)
        self.store_case = self.runner_case.f
        self.trials = self.store_case.trials
        self.owner = self.store_case.owner
        self.request = copy.deepcopy(self.store_case.request)
        self.trial_id = self.runner_case.trial['trial_id']
        self.tasks = runtime.TrialTasks(self.trials, self.runner_case.runner())
        # Tests that leave the supervisor broken on purpose flip this so teardown expects the error.
        self.expect_failed_close = False
        self.addAsyncCleanup(self._close_tasks)

    async def _close_tasks(self):
        if self.expect_failed_close:
            with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
                await self.tasks.close()
        else:
            await self.tasks.close()

    async def _start(self, event_key='supervisor-start-0001'):
        return await self.tasks.start(self.owner, self.request, event_key=event_key)

    async def _start_hanging_runner(self):
        """Start a trial whose adapter never finishes, and wait until it has acknowledged."""
        self.runner_case.hang = True
        record = await self._start()
        await asyncio.wait_for(self.runner_case.acked.wait(), 10)
        return record

    async def _cancel(self, principal, generation, event_key):
        return await self.tasks.cancel(
            principal, self.trial_id, expected_generation=generation, event_key=event_key
        )

    def _stored(self):
        return self.trials.get(self.owner, self.trial_id)

    def _ledger_status(self):
        return self.runner_case.call()['status']

    async def _wait_for_terminal_record(self):
        await asyncio.wait_for(self.runner_case.closed.wait(), 10)
        # The adapter closes before cleanup and the last evaluation run in its finally block,
        # so the stored status may lag a little behind the closed event.
        for _ in range(1000):
            record = await asyncio.to_thread(self.trials.get, self.owner, self.trial_id)
            if record['status'] in runtime.TERMINAL:
                return record
            await asyncio.sleep(0.005)
        self.fail('Owned trial did not settle')

    async def test_start_returns_after_reservation_and_keeps_exactly_one_owned_runner(self):
        first = await self._start_hanging_runner()
        repeat = await self._start('supervisor-start-0002')
        self.assertEqual(first['trial_id'], repeat['trial_id'])
        self.assertEqual(len(self.runner_case.adapters), 1)
        self.assertEqual(len(self.store_case.ledger.rows()), 1)
        generation = self._stored()['generation']
        result = await self._cancel(self.owner, generation, 'supervisor-cancel-0001')
        self.assertEqual(result['status'], 'cancelled')
        self.assertTrue(self.runner_case.closed.is_set())
        self.assertEqual(self._ledger_status(), 'interrupted')

    async def test_completed_replay_never_dispatches_another_runner(self):
        await self._start()
        settled = await self._wait_for_terminal_record()
        self.assertEqual(settled['status'], 'completed')
        replay = await self._start()
        self.assertEqual(replay['status'], 'completed')
        self.assertEqual(len(self.runner_case.adapters), 1)

    async def test_cancel_commits_before_worker_cancellation_and_preserves_known_usage(self):
        await self._start_hanging_runner()
        # The ACK is the only packet ahead of the usage packet. Wait for the adapter to reach its
        # real blocking point so a self-driven trace rejection cannot race the checks below.
        await _poll(lambda: 'observe:3' in self.runner_case.log, 1000, 0.01)
        self.assertIn('observe:3', self.runner_case.log)

        real_cancel = self.trials.cancel
        cancel_statuses = []

        def cancel_while_worker_alive(*args, **kwargs):
            self.assertFalse(self.runner_case.closed.is_set())
            result = real_cancel(*args, **kwargs)
            cancel_statuses.append(result['status'])
            self.assertFalse(self.runner_case.closed.is_set())
            return result

        generation = self._stored()['generation']
        with patch.object(self.trials, 'cancel', side_effect=cancel_while_worker_alive):
            await self._cancel(self.owner, generation, 'supervisor-ordered-cancel')
        self.assertEqual(cancel_statuses, ['cancelled'])
        self.assertTrue(self.runner_case.closed.is_set())
        self.assertEqual(self._ledger_status(), 'interrupted')
        self.assertIsNotNone(self.runner_case.call()['engine_at'])

    async def test_stale_or_cross_brain_cancel_cannot_stop_owned_worker(self):
        await self._start_hanging_runner()
        # One owner with a stale generation, one foreign brain with a plausible one.
        bad_callers = ((self.owner, 999), (self.store_case.other, 1))
        for principal, generation in bad_callers:
            with (
                self.subTest(principal=principal),
                self.assertRaises((IM.ConflictError, PermissionError)),
            ):
                await self._cancel(principal, generation, 'supervisor-invalid-cancel')
        self.assertFalse(self.runner_case.closed.is_set())

    async def test_caller_cancel_during_committing_reservation_retains_dispatch_ownership(self):
        slow_reserve, reserved, release = _paused_after(self.trials.reserve)
        with patch.object(self.trials, 'reserve', side_effect=slow_reserve):
            start_task = asyncio.create_task(self._start())
            self.assertTrue(await asyncio.to_thread(reserved.wait, 10))
            start_task.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(start_task.done(), 'Committed reservation thread was abandoned')
            start_task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await start_task
        settled = await self._wait_for_terminal_record()
        self.assertEqual(settled['status'], 'completed')
        self.assertEqual(len(self.runner_case.adapters), 1)

    async def test_shutdown_drains_committing_start_and_refunds_before_dispatch(self):
        slow_reserve, reserved, release = _paused_after(self.trials.reserve)
        with patch.object(self.trials, 'reserve', side_effect=slow_reserve):
            start_task = asyncio.create_task(self._start())
            self.assertTrue(await asyncio.to_thread(reserved.wait, 10))
            close_task = asyncio.create_task(self.tasks.close())
            await asyncio.sleep(0.02)
            self.assertFalse(close_task.done())
            release.set()
            await start_task
            await close_task
        self.assertIn(self._stored()['status'], {'cancelled', 'not_run'})
        self.assertIsNone(self.runner_case.call()['engine_at'])
        self.assertEqual(self._ledger_status(), 'refunded')
        self.assertEqual(self.runner_case.adapters, [])

    async def test_shutdown_revokes_then_waits_for_real_runner_cleanup_and_is_idempotent(self):
        await self._start_hanging_runner()
        await self.tasks.close()
        self.assertTrue(self.runner_case.closed.is_set())
        self.assertEqual(self._ledger_status(), 'interrupted')
        await self.tasks.close()
        with self.assertRaises(RuntimeError):
            await self._start('supervisor-after-close')
        self.assertEqual(len(self.store_case.ledger.rows()), 1)

    async def test_cancelling_shutdown_does_not_abandon_active_cleanup(self):
        await self._start_hanging_runner()
        slow_abort, aborted, release = _paused_after(self.trials.abort)
        with patch.object(self.trials, 'abort', side_effect=slow_abort):
            close_task = asyncio.create_task(self.tasks.close())
            self.assertTrue(await asyncio.to_thread(aborted.wait, 10))
            close_task.cancel()
            close_task.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(close_task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await close_task
        self.assertTrue(self.runner_case.closed.is_set())
        await self.tasks.close()

    async def test_start_and_status_never_resume_a_claim_from_another_host(self):
        foreign_claim = self.trials.claim(self.owner, self.trial_id, expected_generation=1)
        self.assertEqual(foreign_claim['status'], 'reserved')
        # The status still says reserved, yet a different host already holds the claim.
        await self._start()
        await asyncio.sleep(0.05)
        self.assertEqual(self.runner_case.adapters, [])
        self.assertIsNone(self.runner_case.call()['engine_at'])
        self.assertEqual(self._ledger_status(), 'reserved')

    async def test_shutdown_before_local_claim_cannot_cancel_a_foreign_owned_reservation(self):
        foreign_claim = self.trials.claim(self.owner, self.trial_id, expected_generation=1)
        run_entered = asyncio.Event()
        release_run = asyncio.Event()
        real_run = self.tasks.runner.run

        async def delayed_run(*args, **kwargs):
            run_entered.set()
            await release_run.wait()
            return await real_run(*args, **kwargs)

        with patch.object(self.tasks.runner, 'run', side_effect=delayed_run):
            await self._start()
            await asyncio.wait_for(run_entered.wait(), 10)
            await self.tasks.close()
        record = self._stored()
        self.assertEqual(record['generation'], foreign_claim['generation'])
        self.assertEqual(record['status'], 'reserved')
        self.assertEqual(self._ledger_status(), 'reserved')

    async def test_shutdown_cannot_hide_failed_cleanup_of_a_committed_start(self):
        slow_reserve, reserved, release = _paused_after(self.trials.reserve)
        with (
            patch.object(self.trials, 'reserve', side_effect=slow_reserve),
            patch.object(self.trials, 'cancel', side_effect=_offline),
            patch.object(self.trials, 'reject_unclaimed', side_effect=_offline),
        ):
            start_task = asyncio.create_task(self._start())
            self.assertTrue(await asyncio.to_thread(reserved.wait, 10))
            close_task = asyncio.create_task(self.tasks.close())
            await asyncio.sleep(0.02)
            release.set()
            with self.assertRaises(OSError):
                await start_task
            with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
                await close_task
        # Once a close has failed, every later close must keep reporting it; the source teardown
        # is never silently certified.
        with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
            await self.tasks.close()
        self.expect_failed_close = True

    async def test_failed_completed_task_cannot_hide_unsettled_cleanup_from_shutdown(self):
        run_failed = asyncio.Event()

        async def failing_run(*args, **kwargs):
            run_failed.set()
            raise ValueError('synthetic preclaim failure')

        with (
            patch.object(self.tasks.runner, 'run', side_effect=failing_run),
            patch.object(self.trials, 'reject_unclaimed', side_effect=OSError(STORAGE_DOWN)),
        ):
            await self._start()
            await asyncio.wait_for(run_failed.wait(), 10)
            await _poll(lambda: self.tasks._cleanup_failed, 100, 0.01)
            with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
                await self.tasks.close()
        self.expect_failed_close = True

    async def test_uncommitted_invalid_start_does_not_turn_clean_shutdown_into_failure(self):
        stale_generations = {key: 999 for key in self.request['target_generations']}
        stale_request = {**self.request, 'target_generations': stale_generations}
        with self.assertRaises(IM.ConflictError):
            await self.tasks.start(self.owner, stale_request, event_key='supervisor-stale-start')
        await self.tasks.close()

    async def test_post_reservation_read_failure_refunds_instead_of_losing_dispatch_ownership(self):
        unreadable = OSError('synthetic read unavailable')
        with patch.object(self.trials, 'get', side_effect=unreadable):
            with self.assertRaises(OSError):
                await self._start()
        self.assertEqual(self._stored()['status'], 'not_run')
        self.assertEqual(self._ledger_status(), 'refunded')
        await self.tasks.close()

    async def test_owned_claim_abort_error_cannot_be_discarded_as_a_foreign_lease(self):
        self.runner_case.supported = False
        abort_attempted = threading.Event()

        def failing_abort(*args, **kwargs):
            abort_attempted.set()
            raise OSError('synthetic owned abort unavailable')

        with patch.object(self.trials, 'abort', side_effect=failing_abort):
            await self._start()
            self.assertTrue(await asyncio.to_thread(abort_attempted.wait, 10))
            await _poll(lambda: not self.tasks._tasks, 100, 0.01)
            with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
                await self.tasks.close()
        self.expect_failed_close = True


if __name__ == '__main__':
    unittest.main()
