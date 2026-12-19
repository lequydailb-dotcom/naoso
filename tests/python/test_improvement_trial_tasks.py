"""TrialTasks, the in-process trial supervisor, over real trial storage and the real runner.

The runner fixture brings a fake adapter, so no native engine starts and no model is asked
anything. What is under test is ownership of a dispatch: how start, cancel and close behave
when they overlap.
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

runtime = (
    importlib.import_module('improvement_trial_tasks')
    if importlib.util.find_spec('improvement_trial_tasks')
    else None
)

SHUTDOWN_INCOMPLETE = 'trial_shutdown_incomplete'
STORAGE_DOWN = 'synthetic storage unavailable'
FIRST_START = 'supervisor-start-0001'


async def eventually(condition, *, tries, pause):
    """Poll `condition` up to `tries` times, `pause` seconds apart; return its final value."""
    for _ in range(tries):
        if condition():
            return True
        await asyncio.sleep(pause)
    return condition()


class ParkAfter:
    """Wrap a blocking storage call so its work commits, then the thread waits for `release`.

    `committed` is set once the real call has returned, before the wrapper hands back its result.
    """

    def __init__(self, call):
        self.call = call
        self.committed = threading.Event()
        self.release = threading.Event()

    def __call__(self, *args, **kwargs):
        outcome = self.call(*args, **kwargs)
        self.committed.set()
        self.release.wait(10)
        return outcome


def storage_offline(*args, **kwargs):
    raise OSError(STORAGE_DOWN)


class TrialJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(runtime, 'Process-owned trial task supervisor is missing')
        runner_fx = fixtures.TrialRunnerTests()
        runner_fx.setUp()
        self.addCleanup(runner_fx.doCleanups)
        self.runner_fx = runner_fx
        self.store_fx = runner_fx.f
        self.trials = self.store_fx.trials
        self.owner = self.store_fx.owner
        self.request = copy.deepcopy(self.store_fx.request)
        self.trial_id = runner_fx.trial['trial_id']
        self.supervisor = runtime.TrialTasks(self.trials, runner_fx.runner())
        # A test that breaks the supervisor on purpose sets this so teardown expects the error.
        self.expect_failed_close = False
        self.addAsyncCleanup(self.close_at_teardown)

    async def close_at_teardown(self):
        if not self.expect_failed_close:
            await self.supervisor.close()
            return
        with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
            await self.supervisor.close()

    # helpers

    async def begin(self, event_key=FIRST_START):
        return await self.supervisor.start(self.owner, self.request, event_key=event_key)

    def start_in_background(self):
        return asyncio.create_task(self.begin())

    async def start_hanging(self):
        """Start a trial whose adapter never returns and wait for its acknowledgement."""
        self.runner_fx.hang = True
        record = await self.begin()
        await asyncio.wait_for(self.runner_fx.acked.wait(), 10)
        return record

    async def cancel(self, principal, generation, event_key):
        return await self.supervisor.cancel(
            principal, self.trial_id, expected_generation=generation, event_key=event_key
        )

    async def wait_for(self, event):
        self.assertTrue(await asyncio.to_thread(event.wait, 10))

    def stored(self):
        return self.trials.get(self.owner, self.trial_id)

    def generation(self):
        return self.stored()['generation']

    def ledger_call(self):
        return self.runner_fx.call()

    def ledger_status(self):
        return self.ledger_call()['status']

    def worker_closed(self):
        return self.runner_fx.closed.is_set()

    def adapter_count(self):
        return len(self.runner_fx.adapters)

    async def wait_until_settled(self):
        await asyncio.wait_for(self.runner_fx.closed.wait(), 10)
        # The adapter closes before cleanup and the final evaluation finish in a finally block,
        # so the stored status can trail the closed event by a moment.
        for _ in range(1000):
            row = await asyncio.to_thread(self.trials.get, self.owner, self.trial_id)
            if row['status'] in runtime.TERMINAL:
                return row
            await asyncio.sleep(0.005)
        self.fail('Owned trial did not settle')

    async def assert_close_reports_incomplete(self):
        with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
            await self.supervisor.close()

    # starting

    async def test_a_repeat_start_joins_the_single_owned_runner(self):
        first = await self.start_hanging()
        repeat = await self.begin('supervisor-start-0002')
        self.assertEqual(first['trial_id'], repeat['trial_id'])
        self.assertEqual(self.adapter_count(), 1)
        self.assertEqual(len(self.store_fx.ledger.rows()), 1)
        cancelled = await self.cancel(self.owner, self.generation(), 'supervisor-cancel-0001')
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertTrue(self.worker_closed())
        self.assertEqual(self.ledger_status(), 'interrupted')

    async def test_replaying_a_completed_trial_dispatches_nothing_new(self):
        await self.begin()
        self.assertEqual((await self.wait_until_settled())['status'], 'completed')
        self.assertEqual((await self.begin())['status'], 'completed')
        self.assertEqual(self.adapter_count(), 1)

    async def test_cancelling_the_caller_mid_reservation_keeps_the_dispatch(self):
        parked = ParkAfter(self.trials.reserve)
        with patch.object(self.trials, 'reserve', side_effect=parked):
            pending = self.start_in_background()
            await self.wait_for(parked.committed)
            pending.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(pending.done(), 'Committed reservation thread was abandoned')
            pending.cancel()
            parked.release.set()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertEqual((await self.wait_until_settled())['status'], 'completed')
        self.assertEqual(self.adapter_count(), 1)

    async def test_a_claim_held_by_another_host_is_never_resumed(self):
        foreign = self.trials.claim(self.owner, self.trial_id, expected_generation=1)
        self.assertEqual(foreign['status'], 'reserved')
        # The row still reads reserved, but some other host owns the claim.
        await self.begin()
        await asyncio.sleep(0.05)
        self.assertEqual(self.runner_fx.adapters, [])
        self.assertIsNone(self.ledger_call()['engine_at'])
        self.assertEqual(self.ledger_status(), 'reserved')

    async def test_an_uncommitted_bad_start_leaves_close_clean(self):
        stale = dict.fromkeys(self.request['target_generations'], 999)
        stale_request = dict(self.request, target_generations=stale)
        with self.assertRaises(IM.ConflictError):
            await self.supervisor.start(
                self.owner, stale_request, event_key='supervisor-stale-start'
            )
        await self.supervisor.close()

    async def test_a_failed_read_after_reservation_refunds_the_trial(self):
        with (
            patch.object(self.trials, 'get', side_effect=OSError('synthetic read unavailable')),
            self.assertRaises(OSError),
        ):
            await self.begin()
        self.assertEqual(self.stored()['status'], 'not_run')
        self.assertEqual(self.ledger_status(), 'refunded')
        await self.supervisor.close()

    # cancelling

    async def test_cancel_is_committed_while_the_worker_still_runs(self):
        await self.start_hanging()
        # Only the ACK precedes the usage packet. Wait until the adapter sits at its real blocking
        # point so a trace rejection it drives itself cannot race the assertions below.
        await eventually(lambda: 'observe:3' in self.runner_fx.log, tries=1000, pause=0.01)
        self.assertIn('observe:3', self.runner_fx.log)

        genuine_cancel = self.trials.cancel
        committed_statuses = []

        def cancel_with_worker_alive(*args, **kwargs):
            self.assertFalse(self.worker_closed())
            row = genuine_cancel(*args, **kwargs)
            committed_statuses.append(row['status'])
            self.assertFalse(self.worker_closed())
            return row

        generation = self.generation()
        with patch.object(self.trials, 'cancel', side_effect=cancel_with_worker_alive):
            await self.cancel(self.owner, generation, 'supervisor-ordered-cancel')
        self.assertEqual(committed_statuses, ['cancelled'])
        self.assertTrue(self.worker_closed())
        self.assertEqual(self.ledger_status(), 'interrupted')
        self.assertIsNotNone(self.ledger_call()['engine_at'])

    async def test_stale_or_foreign_cancel_leaves_the_worker_running(self):
        await self.start_hanging()
        # The owner with an outdated generation, and another brain with a believable one.
        for principal, generation in ((self.owner, 999), (self.store_fx.other, 1)):
            with (
                self.subTest(principal=principal),
                self.assertRaises((IM.ConflictError, PermissionError)),
            ):
                await self.cancel(principal, generation, 'supervisor-invalid-cancel')
        self.assertFalse(self.worker_closed())

    # shutting down

    async def test_close_revokes_waits_for_cleanup_and_can_repeat(self):
        await self.start_hanging()
        await self.supervisor.close()
        self.assertTrue(self.worker_closed())
        self.assertEqual(self.ledger_status(), 'interrupted')
        await self.supervisor.close()
        with self.assertRaises(RuntimeError):
            await self.begin('supervisor-after-close')
        self.assertEqual(len(self.store_fx.ledger.rows()), 1)

    async def test_close_drains_a_committing_start_and_refunds_it(self):
        parked = ParkAfter(self.trials.reserve)
        with patch.object(self.trials, 'reserve', side_effect=parked):
            pending = self.start_in_background()
            await self.wait_for(parked.committed)
            shutdown = asyncio.create_task(self.supervisor.close())
            await asyncio.sleep(0.02)
            self.assertFalse(shutdown.done())
            parked.release.set()
            await pending
            await shutdown
        self.assertIn(self.stored()['status'], {'cancelled', 'not_run'})
        self.assertIsNone(self.ledger_call()['engine_at'])
        self.assertEqual(self.ledger_status(), 'refunded')
        self.assertEqual(self.runner_fx.adapters, [])

    async def test_cancelling_close_does_not_abandon_running_cleanup(self):
        await self.start_hanging()
        parked = ParkAfter(self.trials.abort)
        with patch.object(self.trials, 'abort', side_effect=parked):
            shutdown = asyncio.create_task(self.supervisor.close())
            await self.wait_for(parked.committed)
            shutdown.cancel()
            shutdown.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(shutdown.done())
            parked.release.set()
            with self.assertRaises(asyncio.CancelledError):
                await shutdown
        self.assertTrue(self.worker_closed())
        await self.supervisor.close()

    async def test_close_before_the_local_claim_leaves_a_foreign_reservation_alone(self):
        foreign = self.trials.claim(self.owner, self.trial_id, expected_generation=1)
        entered, proceed = asyncio.Event(), asyncio.Event()
        genuine_run = self.supervisor.runner.run

        async def run_when_allowed(*args, **kwargs):
            entered.set()
            await proceed.wait()
            return await genuine_run(*args, **kwargs)

        with patch.object(self.supervisor.runner, 'run', side_effect=run_when_allowed):
            await self.begin()
            await asyncio.wait_for(entered.wait(), 10)
            await self.supervisor.close()
        row = self.stored()
        self.assertEqual(row['generation'], foreign['generation'])
        self.assertEqual(row['status'], 'reserved')
        self.assertEqual(self.ledger_status(), 'reserved')

    # cleanup failures must stay visible

    async def test_failed_cleanup_of_a_committed_start_keeps_close_failing(self):
        parked = ParkAfter(self.trials.reserve)
        with (
            patch.object(self.trials, 'reserve', side_effect=parked),
            patch.object(self.trials, 'cancel', side_effect=storage_offline),
            patch.object(self.trials, 'reject_unclaimed', side_effect=storage_offline),
        ):
            pending = self.start_in_background()
            await self.wait_for(parked.committed)
            shutdown = asyncio.create_task(self.supervisor.close())
            await asyncio.sleep(0.02)
            parked.release.set()
            with self.assertRaises(OSError):
                await pending
            with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
                await shutdown
        # After one failed close, later closes have to keep failing rather than certify teardown.
        await self.assert_close_reports_incomplete()
        self.expect_failed_close = True

    async def test_failed_run_with_unsettled_cleanup_makes_close_fail(self):
        run_failed = asyncio.Event()

        async def fail_before_claim(*args, **kwargs):
            run_failed.set()
            raise ValueError('synthetic preclaim failure')

        with (
            patch.object(self.supervisor.runner, 'run', side_effect=fail_before_claim),
            patch.object(self.trials, 'reject_unclaimed', side_effect=OSError(STORAGE_DOWN)),
        ):
            await self.begin()
            await asyncio.wait_for(run_failed.wait(), 10)
            await eventually(lambda: self.supervisor._cleanup_failed, tries=100, pause=0.01)
            await self.assert_close_reports_incomplete()
        self.expect_failed_close = True

    async def test_failed_abort_of_our_own_claim_is_not_written_off_as_foreign(self):
        self.runner_fx.supported = False
        abort_tried = threading.Event()

        def abort_unavailable(*args, **kwargs):
            abort_tried.set()
            raise OSError('synthetic owned abort unavailable')

        with patch.object(self.trials, 'abort', side_effect=abort_unavailable):
            await self.begin()
            await self.wait_for(abort_tried)
            await eventually(lambda: not self.supervisor._tasks, tries=100, pause=0.01)
            await self.assert_close_reports_incomplete()
        self.expect_failed_close = True


if __name__ == '__main__':
    unittest.main()
