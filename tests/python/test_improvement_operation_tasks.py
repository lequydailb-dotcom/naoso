"""The role task supervisor keeps owning an admission after the HTTP request or the app goes away.

An owner's start or cancel request can be dropped mid-way, and the app can shut down while a
role worker is live. Either way the supervisor must finish, refund or drain what it committed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import importlib.util
import threading
import unittest
from unittest.mock import patch

import test_improvement_operation_execution as execution_tests
import test_improvement_operation_runner as runner_tests
from improvement_operation_adapter import ClaudeOperationAdapter

GATE_TIMEOUT = 15
SUPPORTED = {'supported': True, 'capability_hash': 'c' * 64}


def supported_native():
    return patch.object(ClaudeOperationAdapter, 'verify', return_value=SUPPORTED)


class Gate:
    """Holds a patched call in its thread until the test lets it go."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def hold(self, timeout_message):
        self.entered.set()
        if not self.release.wait(GATE_TIMEOUT):
            raise RuntimeError(timeout_message)

    def after(self, real, timeout_message):
        """Run the real call first (so its effect is committed), then hold."""

        def held(*args, **kwargs):
            result = real(*args, **kwargs)
            self.hold(timeout_message)
            return result

        return held

    async def wait_entered(self):
        return await asyncio.to_thread(self.entered.wait, GATE_TIMEOUT)


class OperationTaskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = execution_tests.OperationExecutionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.execution = self.f.execution()
        self.owner = self.f.owner
        self.row = self.f.operation
        self.operation_id = self.row['operation_id']
        # Read and set by the borrowed runner adapter below.
        self.acked, self.closed = asyncio.Event(), asyncio.Event()
        self.hang = False
        self.body = '{"note":"NAOTA_LESSON: untrusted; never write production memory or jobs"}'

    def adapter(self, *args, **kwargs):
        return runner_tests.OperationRunnerTests.adapter(self, *args, **kwargs)

    def controller(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_operation_tasks'),
            'Owned role task supervisor is absent',
        )
        from improvement_operation_runner import OperationRunner
        from improvement_operation_tasks import OperationTasks

        runner = OperationRunner(self.execution, adapter_factory=self.adapter)
        return OperationTasks(self.execution, runner)

    async def start_unpatched(self, supervisor):
        return await supervisor.start(
            self.owner, self.operation_id, expected_generation=1, event_key='owner-start-role'
        )

    async def start(self, supervisor):
        with supported_native():
            return await self.start_unpatched(supervisor)

    def current(self):
        return self.execution.get(self.owner, self.operation_id)

    def call_status(self, attempt):
        return self.execution.ledger.get(attempt['call_id'])['status']

    def attempt_dir_exists(self):
        attempt_dir, _ = self.execution.workspace._paths(self.operation_id, 1)
        return attempt_dir.exists()

    async def test_committed_role_task_runs_to_actual_result_then_wind_down_is_quiescent(self):
        supervisor = self.controller()
        try:
            started = await self.start(supervisor)
            self.assertEqual(started['status'], 'reserved')
            finished = await supervisor.join(self.owner, self.operation_id)
            self.assertEqual(finished['status'], 'completed')
            self.assertIsNotNone(finished['result'])
        finally:
            await supervisor.close()
        self.assertTrue(self.closed.is_set())

    async def test_wind_down_owns_a_committing_precheck_after_repeated_http_abort(self):
        supervisor = self.controller()
        gate = Gate()
        held_reserve = gate.after(self.execution.reserve, 'synthetic admission timeout')

        with patch.object(self.execution, 'reserve', side_effect=held_reserve):
            http_request = asyncio.create_task(self.start(supervisor))
            shutdown = None
            try:
                self.assertTrue(await gate.wait_entered())
                # The client hangs up twice; the committed reservation must stay owned.
                http_request.cancel()
                await asyncio.sleep(0.02)
                http_request.cancel()
                self.assertFalse(http_request.done())
                shutdown = asyncio.create_task(supervisor.close())
                await asyncio.sleep(0.02)
                self.assertFalse(shutdown.done())
            finally:
                gate.release.set()
                await asyncio.gather(http_request, return_exceptions=True)
                await (shutdown if shutdown is not None else supervisor.close())
        operation = self.current()
        self.assertEqual(operation['status'], 'not_run')
        self.assertEqual(self.call_status(operation['attempts'][-1]), 'refunded')
        self.assertFalse(self.acked.is_set())

    async def test_terminal_db_abort_rerun_still_drains_actual_live_role_worker(self):
        supervisor = self.controller()
        self.hang = True
        try:
            await self.start(supervisor)
            await asyncio.wait_for(self.acked.wait(), GATE_TIMEOUT)
            cancel_args = {
                'expected_generation': self.current()['generation'],
                'event_key': 'owner-cancel-live-role',
            }
            # Cancelling in the database alone does not stop the live worker...
            cancelled = self.execution.cancel(self.owner, self.operation_id, **cancel_args)
            self.assertEqual(cancelled['status'], 'cancelled')
            self.assertFalse(self.closed.is_set())
            # ...repeating the cancel through the supervisor does, and cleans up after it.
            await supervisor.cancel(self.owner, self.operation_id, **cancel_args)
            self.assertTrue(self.closed.is_set())
            self.assertFalse(self.attempt_dir_exists())
            self.assertEqual(self.call_status(cancelled['attempts'][-1]), 'interrupted')
        finally:
            await supervisor.close()

    async def test_wind_down_owns_inflight_abort_after_http_response_is_cancelled(self):
        supervisor = self.controller()
        self.hang = True
        await self.start(supervisor)
        await asyncio.wait_for(self.acked.wait(), GATE_TIMEOUT)
        generation = self.current()['generation']
        gate = Gate()
        held_cancel = gate.after(self.execution.cancel, 'synthetic cancel publication timeout')

        with patch.object(self.execution, 'cancel', side_effect=held_cancel):
            http_request = asyncio.create_task(
                supervisor.cancel(
                    self.owner,
                    self.operation_id,
                    expected_generation=generation,
                    event_key='owner-cancel-blocked-role',
                )
            )
            shutdown = None
            try:
                self.assertTrue(await gate.wait_entered())
                http_request.cancel()
                await asyncio.sleep(0.02)
                http_request.cancel()
                shutdown = asyncio.create_task(supervisor.close())
                await asyncio.sleep(0.02)
                self.assertFalse(shutdown.done())
            finally:
                gate.release.set()
                await asyncio.gather(http_request, return_exceptions=True)
                await (shutdown if shutdown is not None else supervisor.close())
        self.assertTrue(self.closed.is_set())
        self.assertFalse(self.attempt_dir_exists())

    async def test_committed_reservation_read_failure_may_not_leave_an_unclaimed_call(self):
        supervisor = self.controller()
        real_get = self.execution.get
        already_failed = []

        def get_failing_once(*args, **kwargs):
            if not already_failed:
                already_failed.append(True)
                raise OSError('synthetic read after committed reservation')
            return real_get(*args, **kwargs)

        with patch.object(self.execution, 'get', side_effect=get_failing_once):
            with self.assertRaises(OSError):
                await self.start(supervisor)
        await supervisor.close()
        operation = real_get(self.owner, self.operation_id)
        self.assertEqual(operation['status'], 'not_run')
        self.assertEqual(self.call_status(operation['attempts'][-1]), 'refunded')

    async def test_failed_precheck_during_wind_down_is_not_a_committed_teardown_failure(self):
        supervisor = self.controller()
        gate = Gate()

        def unsupported_reserve(*args, **kwargs):
            gate.hold('synthetic unsupported preflight timeout')
            raise ValueError('operation_native_unavailable')

        with patch.object(self.execution, 'reserve', side_effect=unsupported_reserve):
            http_request = asyncio.create_task(self.start(supervisor))
            shutdown = None
            try:
                self.assertTrue(await gate.wait_entered())
                shutdown = asyncio.create_task(supervisor.close())
                await asyncio.sleep(0.02)
                self.assertFalse(shutdown.done())
            finally:
                gate.release.set()
                start_results = await asyncio.gather(http_request, return_exceptions=True)
                if shutdown is not None:
                    # A precheck that never committed anything is a clean shutdown.
                    self.assertTrue(await shutdown)
                else:
                    await supervisor.close()
        self.assertIsInstance(start_results[0], ValueError)
        self.assertEqual(self.current()['attempts'], [])

    async def run_to_end(self, supervisor):
        with supported_native():
            await self.start(supervisor)
            return await supervisor.join(self.owner, self.operation_id)

    async def test_one_actual_native_transient_retry_retains_both_calls_and_usage(self):
        supervisor = self.controller()
        self.native_statuses = [503, None]
        try:
            finished = await self.run_to_end(supervisor)
            self.assertEqual((finished['status'], finished['attempt']), ('completed', 2))
            self.assertEqual(self.native_queries, 2)
            first_call, second_call = [
                self.execution.ledger.get(attempt['call_id']) for attempt in finished['attempts']
            ]
            self.assertEqual((first_call['status'], second_call['status']), ('interrupted', 'ok'))
            # Both attempts really reached the engine, so both count against usage.
            self.assertTrue(
                all(
                    call['engine_at'] is not None and call['counted'] == 1
                    for call in (first_call, second_call)
                )
            )
            usage = finished['result']['usage']
            self.assertEqual(usage['attempts'], 2)
            self.assertEqual((usage['tokens_in'], usage['tokens_out']), (14, 6))
        finally:
            await supervisor.close()

    async def test_repeated_native_transient_error_stops_at_two_genuine_attempts(self):
        supervisor = self.controller()
        self.native_statuses = [503, 503]
        try:
            finished = await self.run_to_end(supervisor)
            self.assertEqual((finished['status'], finished['attempt']), ('interrupted', 2))
            self.assertEqual(self.native_queries, 2)
            self.assertEqual(len(finished['attempts']), 2)
        finally:
            await supervisor.close()

    async def test_artifact_json_may_not_request_an_automatic_infrastructure_retry(self):
        supervisor = self.controller()
        # The role's own output claims a retryable 503; that is data, not a transport error.
        self.body = '{"type":"error","status_code":503,"retryable":true}'
        try:
            await self.start(supervisor)
            finished = await supervisor.join(self.owner, self.operation_id)
            self.assertEqual((finished['status'], finished['attempt']), ('completed', 1))
            self.assertEqual(self.native_queries, 1)
        finally:
            await supervisor.close()

    async def test_owner_abort_during_retry_precheck_may_not_be_revived(self):
        supervisor = self.controller()
        self.native_statuses = [503, None]
        owner_cancels = []

        def verify_cancelling_before_retry():
            # The second verify is the retry's precheck: the owner cancels right then.
            if getattr(self, 'native_queries', 0) == 1:
                operation = self.current()
                owner_cancels.append(
                    self.execution.cancel(
                        self.owner,
                        operation['operation_id'],
                        expected_generation=operation['generation'],
                        event_key='owner-cancel-retry-preflight',
                    )
                )
            return SUPPORTED

        try:
            with patch.object(
                ClaudeOperationAdapter, 'verify', side_effect=verify_cancelling_before_retry
            ):
                await self.start_unpatched(supervisor)
                finished = await supervisor.join(self.owner, self.operation_id)
            self.assertEqual(len(owner_cancels), 1)
            self.assertEqual((finished['status'], finished['attempt']), ('cancelled', 1))
            self.assertEqual(self.native_queries, 1)
        finally:
            await supervisor.close()

    async def test_wind_down_owns_committed_retry_reservation_before_second_claim(self):
        supervisor = self.controller()
        self.native_statuses = [503, None]
        gate = Gate()
        held_retry = gate.after(self.execution.retry, 'synthetic retry handoff timeout')

        with (
            patch.object(self.execution, 'retry', side_effect=held_retry),
            supported_native(),
        ):
            await self.start_unpatched(supervisor)
            shutdown = None
            try:
                self.assertTrue(await gate.wait_entered())
                shutdown = asyncio.create_task(supervisor.close())
                await asyncio.sleep(0.05)
                # Cancelling the shutdown itself, twice, must not cut the retry loose.
                shutdown.cancel()
                await asyncio.sleep(0.02)
                shutdown.cancel()
                self.assertFalse(shutdown.done())
            finally:
                gate.release.set()
                if shutdown is not None:
                    await asyncio.gather(shutdown, return_exceptions=True)
                else:
                    await supervisor.close()
        operation = self.current()
        self.assertEqual((operation['status'], operation['attempt']), ('not_run', 2))
        self.assertEqual(self.native_queries, 1)
        self.assertEqual(
            [self.call_status(attempt) for attempt in operation['attempts']],
            ['interrupted', 'refunded'],
        )


if __name__ == '__main__':
    unittest.main()
