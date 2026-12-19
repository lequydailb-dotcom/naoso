"""Stopping an experiment while its v2 trial worker is alive, end to end.

The real Runner, dispatcher and stop path run; only the native packets are synthetic.
An adapter wrapper can freeze the packet stream at a chosen packet so the stop lands at
a known moment.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import threading
import unittest
from contextlib import aclosing, closing
from unittest.mock import patch

import improvement_evaluation as EVAL
import improvement_store as IM
from improvement_experiment_service import ExperimentService
from improvement_trial_runner import TrialRunner
from improvement_trial_service import OwnerTrialService
import test_improvement_experiment_execution as execution_fixture

EXPERIMENT_ID = 'association-experiment'
TRIAL_CALL_SQL = (
    'SELECT c.* FROM agent_calls c JOIN improvement_trial_attempts a ON a.call_id=c.id '
    'WHERE a.trial_id=?'
)


class _PausingAdapter:
    """Forwards to the fixture adapter but hangs forever after the test's pause packet."""

    def __init__(self, inner, test):
        self._inner = inner
        self._test = test

    def verify(self):
        return self._inner.verify()

    async def execute(self, request, workspace):
        async with aclosing(self._inner.execute(request, workspace)) as packets:
            async for packet in packets:
                yield packet
                if packet['type'] == self._test.pause_packet:
                    self._test.paused.set()
                    await asyncio.Future()


class ExperimentLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.execution = execution_fixture.ExperimentExecutionTests()
        self.execution.setUp()
        self.addCleanup(self.close_execution_fixture)
        self.owner = self.execution.owner
        self.assets = self.execution.assets

        self.trials = OwnerTrialService(self.execution.host)
        self.addAsyncCleanup(self.trials.close)
        self.service = ExperimentService(self.execution.h.h.plans(), self.trials)
        self.addAsyncCleanup(self.service.close)

        self.paused = asyncio.Event()
        self.pause_packet = 'engine_start_requested'
        self.trials.tasks.runner = TrialRunner(
            self.trials.trials,
            context_loader=self.execution.host.context_loader,
            live_guard=self.execution.host.live_guard,
            adapter_factory=self.pausing_adapter,
        )

    def close_execution_fixture(self):
        self.execution.stack.close()
        self.assertTrue(self.execution.h.doCleanups())

    def pausing_adapter(self, pin, *, workspace_root, before_engine_start):
        inner = self.execution.factory(
            pin, workspace_root=workspace_root, before_engine_start=before_engine_start
        )
        return _PausingAdapter(inner, self)

    async def start_trial(self):
        event_key = 'experiment-reserve-' + IM._hash([self.owner.brain_id, 'e2e-admit-baseline-v2'])
        record = await self.trials.tasks.start(
            self.owner, self.execution.h.request, event_key=event_key
        )
        return record['trial_id']

    async def stop_experiment(self):
        return await self.service.cancel(
            self.owner,
            EXPERIMENT_ID,
            expected_generation=self.execution.h.frozen['generation'],
            event_key='stop-actual-v2-lifetime',
        )

    def agent_call(self, trial_id):
        with closing(self.assets.store._conn()) as connection:
            return dict(connection.execute(TRIAL_CALL_SQL, (trial_id,)).fetchone())

    def stored_result_count(self, trial_id):
        with closing(self.assets.store._conn()) as connection:
            return connection.execute(
                'SELECT COUNT(*) FROM improvement_trial_results WHERE trial_id=?', (trial_id,)
            ).fetchone()[0]

    async def test_halt_during_launch_refunds_before_engine_and_drains_actual_worker(self):
        self.pause_packet = 'worker_ready'
        trial_id = await self.start_trial()
        await asyncio.wait_for(self.paused.wait(), 10)

        stopped = await self.stop_experiment()
        self.assertEqual(stopped['current']['phase'], 'cancelled')
        self.assertTrue(self.execution.closed)
        # The engine never started, so the call is refunded rather than charged.
        self.assertIsNone(self.agent_call(trial_id)['engine_at'])
        self.assertEqual(self.agent_call(trial_id)['status'], 'refunded')
        self.assertEqual(self.trials.tasks._tasks, {})

    async def test_terminal_database_record_does_not_release_experiment_before_live_worker_drains(
        self,
    ):
        trial_id = await self.start_trial()
        await asyncio.wait_for(self.paused.wait(), 10)

        # Mark the trial cancelled in the database only; the worker keeps running.
        running = await asyncio.to_thread(self.trials.trials.get, self.owner, trial_id)
        await asyncio.to_thread(
            self.trials.trials.cancel,
            self.owner,
            trial_id,
            expected_generation=running['generation'],
            event_key='db-terminal-live-v2-worker',
        )
        self.assertFalse(self.execution.closed)
        self.assertIsNotNone(self.agent_call(trial_id)['engine_at'])

        stopped = await self.stop_experiment()
        self.assertEqual(stopped['current']['phase'], 'cancelled')
        self.assertTrue(self.execution.closed)
        self.assertEqual(self.agent_call(trial_id)['status'], 'interrupted')
        self.assertFalse(self.execution.workspace_path.exists())
        self.assertEqual(self.trials.tasks._tasks, {})

    async def wait_for_phase(self, phase, attempts=200):
        for _ in range(attempts):
            record = await asyncio.to_thread(self.service.records.get, self.owner, EXPERIMENT_ID)
            if record['phase'] == phase:
                break
            await asyncio.sleep(0.005)
        return record

    async def test_halt_waits_for_actual_checker_and_rejects_late_outcome_publication(self):
        self.pause_packet = None
        checker_entered = threading.Event()
        let_checker_finish = threading.Event()
        real_evaluate = EVAL.evaluate_trial

        def held_checker(*args, **kwargs):
            checker_entered.set()
            if not let_checker_finish.wait(10):
                raise AssertionError('Technical checker was not released')
            return real_evaluate(*args, **kwargs)

        with patch.object(EVAL, 'evaluate_trial', side_effect=held_checker):
            trial_id = await self.start_trial()
            stop_task = None
            try:
                self.assertTrue(await asyncio.to_thread(checker_entered.wait, 10))
                stop_task = asyncio.create_task(self.stop_experiment())
                record = await self.wait_for_phase('stopping')
                # The stop is waiting on the checker, not finishing around it.
                self.assertEqual(record['phase'], 'stopping')
                self.assertFalse(stop_task.done())
                let_checker_finish.set()
                self.assertEqual((await stop_task)['current']['phase'], 'cancelled')
            finally:
                let_checker_finish.set()
                if stop_task is not None:
                    await asyncio.gather(stop_task, return_exceptions=True)

        # The checker's late verdict must not be published.
        self.assertEqual(self.stored_result_count(trial_id), 0)
        self.assertEqual(self.agent_call(trial_id)['status'], 'interrupted')
        self.assertFalse(self.execution.workspace_path.exists())


if __name__ == '__main__':
    unittest.main()
