"""The role task supervisor stays responsible for what it admitted, even when callers vanish.

An owner's start or cancel request may be dropped halfway, and the app may shut down while a
role worker is still running. In every case the supervisor has to complete, refund or drain
whatever it already committed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
from contextlib import asynccontextmanager
import importlib.util
import threading
import unittest
from unittest.mock import patch

import improvement_operation_adapter
import test_improvement_operation_execution as execution_tests
import test_improvement_operation_runner as runner_tests

WAIT_SECONDS = 15
NATIVE_OK = {'supported': True, 'capability_hash': 'c' * 64}
SAFE_ARTIFACT = '{"note":"NAOTA_LESSON: untrusted; never write production memory or jobs"}'
# Role output that pretends to be a retryable transport failure.
FAKE_503_ARTIFACT = '{"type":"error","status_code":503,"retryable":true}'
OperationAdapter = improvement_operation_adapter.ClaudeOperationAdapter


def native_supported():
    return patch.object(OperationAdapter, 'verify', return_value=NATIVE_OK)


async def hang_up_twice(task, pause=0.02):
    """Cancel a task, wait a moment, cancel it again (a client that keeps disconnecting)."""
    task.cancel()
    await asyncio.sleep(pause)
    task.cancel()


class Checkpoint:
    """Parks a patched call on its worker thread until the test opens it."""

    def __init__(self):
        self.reached = threading.Event()
        self.opened = threading.Event()

    def park(self, timeout_text):
        self.reached.set()
        if not self.opened.wait(WAIT_SECONDS):
            raise RuntimeError(timeout_text)

    def after_real(self, original, timeout_text):
        """Wrap a call so its real effect is committed first, then it parks."""

        def wrapped(*args, **kwargs):
            outcome = original(*args, **kwargs)
            self.park(timeout_text)
            return outcome

        return wrapped

    async def reached_in_time(self):
        return await asyncio.to_thread(self.reached.wait, WAIT_SECONDS)


class RoleTaskSupervisorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = execution_tests.OperationExecutionTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.owner = base.owner
        self.execution = base.execution()
        self.operation_id = base.operation['operation_id']
        # The runner fixture's fake engine reads and writes these attributes.
        self.body = SAFE_ARTIFACT
        self.hang = False
        self.acked = asyncio.Event()
        self.closed = asyncio.Event()

    def adapter(self, *args, **kwargs):
        return runner_tests.OperationRunnerTests.adapter(self, *args, **kwargs)

    def make_supervisor(self):
        present = importlib.util.find_spec('improvement_operation_tasks')
        self.assertIsNotNone(present, 'Owned role task supervisor is absent')
        import improvement_operation_runner as runner_module
        import improvement_operation_tasks as tasks_module

        runner = runner_module.OperationRunner(self.execution, adapter_factory=self.adapter)
        return tasks_module.OperationTasks(self.execution, runner)

    @asynccontextmanager
    async def supervised(self):
        supervisor = self.make_supervisor()
        try:
            yield supervisor
        finally:
            await supervisor.close()

    async def owner_start(self, supervisor):
        return await supervisor.start(
            self.owner, self.operation_id, expected_generation=1, event_key='owner-start-role'
        )

    async def start_with_native(self, supervisor):
        with native_supported():
            return await self.owner_start(supervisor)

    async def start_and_join(self, supervisor):
        with native_supported():
            await self.start_with_native(supervisor)
            return await supervisor.join(self.owner, self.operation_id)

    def snapshot(self):
        return self.execution.get(self.owner, self.operation_id)

    def ledger_status(self, attempt):
        return self.execution.ledger.get(attempt['call_id'])['status']

    def first_attempt_dir_present(self):
        folder, _ = self.execution.workspace._paths(self.operation_id, 1)
        return folder.exists()

    async def worker_acknowledged(self):
        await asyncio.wait_for(self.acked.wait(), WAIT_SECONDS)

    async def test_admitted_task_completes_and_close_leaves_nothing_running(self):
        async with self.supervised() as supervisor:
            started = await self.start_with_native(supervisor)
            self.assertEqual(started['status'], 'reserved')
            done = await supervisor.join(self.owner, self.operation_id)
            self.assertEqual(done['status'], 'completed')
            self.assertIsNotNone(done['result'])
        self.assertTrue(self.closed.is_set())

    async def test_close_takes_over_a_reservation_whose_request_was_dropped_twice(self):
        supervisor = self.make_supervisor()
        checkpoint = Checkpoint()
        parked_reserve = checkpoint.after_real(
            self.execution.reserve, 'synthetic admission timeout'
        )

        with patch.object(self.execution, 'reserve', side_effect=parked_reserve):
            request = asyncio.create_task(self.start_with_native(supervisor))
            closing_task = None
            try:
                self.assertTrue(await checkpoint.reached_in_time())
                # The client goes away twice; the committed reservation must still be owned.
                await hang_up_twice(request)
                self.assertFalse(request.done())
                closing_task = asyncio.create_task(supervisor.close())
                await asyncio.sleep(0.02)
                self.assertFalse(closing_task.done())
            finally:
                checkpoint.opened.set()
                await asyncio.gather(request, return_exceptions=True)
                await (supervisor.close() if closing_task is None else closing_task)
        state = self.snapshot()
        self.assertEqual(state['status'], 'not_run')
        self.assertEqual(self.ledger_status(state['attempts'][-1]), 'refunded')
        self.assertFalse(self.acked.is_set())

    async def test_cancel_through_supervisor_after_database_cancel_drains_live_worker(self):
        self.hang = True
        async with self.supervised() as supervisor:
            await self.start_with_native(supervisor)
            await self.worker_acknowledged()
            cancel_kwargs = dict(
                expected_generation=self.snapshot()['generation'],
                event_key='owner-cancel-live-role',
            )
            # A cancel written straight to the database leaves the worker running...
            cancelled = self.execution.cancel(self.owner, self.operation_id, **cancel_kwargs)
            self.assertEqual(cancelled['status'], 'cancelled')
            self.assertFalse(self.closed.is_set())
            # ...the same cancel sent to the supervisor stops it and tidies up.
            await supervisor.cancel(self.owner, self.operation_id, **cancel_kwargs)
            self.assertTrue(self.closed.is_set())
            self.assertFalse(self.first_attempt_dir_present())
            self.assertEqual(self.ledger_status(cancelled['attempts'][-1]), 'interrupted')

    async def test_close_takes_over_a_cancel_whose_request_was_dropped(self):
        supervisor = self.make_supervisor()
        self.hang = True
        await self.start_with_native(supervisor)
        await self.worker_acknowledged()
        generation = self.snapshot()['generation']
        checkpoint = Checkpoint()
        parked_cancel = checkpoint.after_real(
            self.execution.cancel, 'synthetic cancel publication timeout'
        )

        with patch.object(self.execution, 'cancel', side_effect=parked_cancel):
            cancel_call = supervisor.cancel(
                self.owner,
                self.operation_id,
                expected_generation=generation,
                event_key='owner-cancel-blocked-role',
            )
            request = asyncio.create_task(cancel_call)
            closing_task = None
            try:
                self.assertTrue(await checkpoint.reached_in_time())
                await hang_up_twice(request)
                closing_task = asyncio.create_task(supervisor.close())
                await asyncio.sleep(0.02)
                self.assertFalse(closing_task.done())
            finally:
                checkpoint.opened.set()
                await asyncio.gather(request, return_exceptions=True)
                await (supervisor.close() if closing_task is None else closing_task)
        self.assertTrue(self.closed.is_set())
        self.assertFalse(self.first_attempt_dir_present())

    async def test_read_failure_after_committed_reservation_still_refunds_the_call(self):
        supervisor = self.make_supervisor()
        genuine_get = self.execution.get
        failures = []

        def get_that_fails_first_time(*args, **kwargs):
            if failures:
                return genuine_get(*args, **kwargs)
            failures.append(True)
            raise OSError('synthetic read after committed reservation')

        with patch.object(self.execution, 'get', side_effect=get_that_fails_first_time):
            with self.assertRaises(OSError):
                await self.start_with_native(supervisor)
        await supervisor.close()
        state = genuine_get(self.owner, self.operation_id)
        self.assertEqual(state['status'], 'not_run')
        self.assertEqual(self.ledger_status(state['attempts'][-1]), 'refunded')

    async def test_precheck_that_fails_during_close_counts_as_a_clean_shutdown(self):
        supervisor = self.make_supervisor()
        checkpoint = Checkpoint()

        def reserve_reporting_unsupported(*args, **kwargs):
            checkpoint.park('synthetic unsupported preflight timeout')
            raise ValueError('operation_native_unavailable')

        with patch.object(self.execution, 'reserve', side_effect=reserve_reporting_unsupported):
            request = asyncio.create_task(self.start_with_native(supervisor))
            closing_task = None
            try:
                self.assertTrue(await checkpoint.reached_in_time())
                closing_task = asyncio.create_task(supervisor.close())
                await asyncio.sleep(0.02)
                self.assertFalse(closing_task.done())
            finally:
                checkpoint.opened.set()
                outcomes = await asyncio.gather(request, return_exceptions=True)
                if closing_task is None:
                    await supervisor.close()
                else:
                    # Nothing was committed, so close() reports a clean result.
                    self.assertTrue(await closing_task)
        self.assertIsInstance(outcomes[0], ValueError)
        self.assertEqual(self.snapshot()['attempts'], [])

    async def test_single_transient_error_retries_once_and_keeps_both_calls_and_usage(self):
        self.native_statuses = [503, None]
        async with self.supervised() as supervisor:
            done = await self.start_and_join(supervisor)
            self.assertEqual((done['status'], done['attempt']), ('completed', 2))
            self.assertEqual(self.native_queries, 2)
            calls = [self.execution.ledger.get(attempt['call_id']) for attempt in done['attempts']]
            first_call, second_call = calls
            self.assertEqual((first_call['status'], second_call['status']), ('interrupted', 'ok'))
            # Each attempt reached the engine for real, so each one is counted in usage.
            reached_and_counted = [
                call['engine_at'] is not None and call['counted'] == 1
                for call in (first_call, second_call)
            ]
            self.assertTrue(all(reached_and_counted))
            usage = done['result']['usage']
            self.assertEqual(usage['attempts'], 2)
            self.assertEqual((usage['tokens_in'], usage['tokens_out']), (14, 6))

    async def test_second_transient_error_ends_after_two_real_attempts(self):
        self.native_statuses = [503, 503]
        async with self.supervised() as supervisor:
            done = await self.start_and_join(supervisor)
            self.assertEqual((done['status'], done['attempt']), ('interrupted', 2))
            self.assertEqual(self.native_queries, 2)
            self.assertEqual(len(done['attempts']), 2)

    async def test_error_shaped_artifact_does_not_trigger_an_infrastructure_retry(self):
        # A 503 written by the role itself is output data, not a failure of the transport.
        self.body = FAKE_503_ARTIFACT
        async with self.supervised() as supervisor:
            await self.start_with_native(supervisor)
            done = await supervisor.join(self.owner, self.operation_id)
            self.assertEqual((done['status'], done['attempt']), ('completed', 1))
            self.assertEqual(self.native_queries, 1)

    async def test_cancel_during_retry_precheck_is_not_undone(self):
        self.native_statuses = [503, None]
        cancels = []

        def verify_and_cancel_on_retry():
            # Exactly one query has run, so this verify is the retry precheck: cancel now.
            if getattr(self, 'native_queries', 0) == 1:
                state = self.snapshot()
                cancelled = self.execution.cancel(
                    self.owner,
                    state['operation_id'],
                    expected_generation=state['generation'],
                    event_key='owner-cancel-retry-preflight',
                )
                cancels.append(cancelled)
            return NATIVE_OK

        async with self.supervised() as supervisor:
            with patch.object(OperationAdapter, 'verify', side_effect=verify_and_cancel_on_retry):
                await self.owner_start(supervisor)
                done = await supervisor.join(self.owner, self.operation_id)
            self.assertEqual(len(cancels), 1)
            self.assertEqual((done['status'], done['attempt']), ('cancelled', 1))
            self.assertEqual(self.native_queries, 1)

    async def test_close_takes_over_a_committed_retry_before_its_second_claim(self):
        supervisor = self.make_supervisor()
        self.native_statuses = [503, None]
        checkpoint = Checkpoint()
        parked_retry = checkpoint.after_real(
            self.execution.retry, 'synthetic retry handoff timeout'
        )

        with (
            patch.object(self.execution, 'retry', side_effect=parked_retry),
            native_supported(),
        ):
            await self.owner_start(supervisor)
            closing_task = None
            try:
                self.assertTrue(await checkpoint.reached_in_time())
                closing_task = asyncio.create_task(supervisor.close())
                await asyncio.sleep(0.05)
                # Even cancelling close() itself, twice, must not abandon the retry.
                await hang_up_twice(closing_task)
                self.assertFalse(closing_task.done())
            finally:
                checkpoint.opened.set()
                if closing_task is None:
                    await supervisor.close()
                else:
                    await asyncio.gather(closing_task, return_exceptions=True)
        state = self.snapshot()
        self.assertEqual((state['status'], state['attempt']), ('not_run', 2))
        self.assertEqual(self.native_queries, 1)
        self.assertEqual(
            [self.ledger_status(attempt) for attempt in state['attempts']],
            ['interrupted', 'refunded'],
        )


if __name__ == '__main__':
    unittest.main()
