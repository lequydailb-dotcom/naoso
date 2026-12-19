"""End to end: an experiment is stopped while its v2 trial worker is still alive.

The real Runner, dispatcher and stop path all run, and only the native packets are synthetic.
A wrapper around the adapter can freeze the packet stream at a chosen packet, so the stop
arrives at a known moment.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import threading
import unittest
from contextlib import aclosing, closing
from unittest.mock import patch

import improvement_evaluation as evaluation
from improvement_store import _hash
from improvement_experiment_service import ExperimentService
from improvement_trial_runner import TrialRunner
from improvement_trial_service import OwnerTrialService
import test_improvement_experiment_execution as execution_fixture

EXPERIMENT_ID = 'association-experiment'
CALL_OF_TRIAL = (
    'SELECT c.* FROM agent_calls c JOIN improvement_trial_attempts a ON a.call_id=c.id '
    'WHERE a.trial_id=?'
)
RESULT_COUNT = 'SELECT COUNT(*) FROM improvement_trial_results WHERE trial_id=?'


class Freezer:
    """Passes packets from the fixture adapter through, then hangs after the chosen one."""

    def __init__(self, inner, case):
        self.inner = inner
        self.case = case

    def verify(self):
        return self.inner.verify()

    async def execute(self, request, workspace):
        async with aclosing(self.inner.execute(request, workspace)) as stream:
            async for item in stream:
                yield item
                if item['type'] != self.case.freeze_on:
                    continue
                self.case.paused.set()
                await asyncio.Future()


class ExperimentLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        base = execution_fixture.ExperimentExecutionTests()
        base.setUp()
        self.execution = base
        self.addCleanup(self.close_fixture)
        self.owner, self.assets = base.owner, base.assets

        self.trial_service = OwnerTrialService(base.host)
        self.addAsyncCleanup(self.trial_service.close)
        self.experiments = ExperimentService(base.h.h.plans(), self.trial_service)
        self.addAsyncCleanup(self.experiments.close)

        self.paused = asyncio.Event()
        self.freeze_on = 'engine_start_requested'
        self.trial_service.tasks.runner = TrialRunner(
            self.trial_service.trials,
            context_loader=base.host.context_loader,
            live_guard=base.host.live_guard,
            adapter_factory=self.frozen_adapter,
        )

    # Helpers

    def close_fixture(self):
        self.execution.stack.close()
        self.assertTrue(self.execution.h.doCleanups())

    def frozen_adapter(self, pin, *, workspace_root, before_engine_start):
        made = self.execution.factory(
            pin, workspace_root=workspace_root, before_engine_start=before_engine_start
        )
        return Freezer(made, self)

    async def begin(self):
        key = 'experiment-reserve-' + _hash([self.owner.brain_id, 'e2e-admit-baseline-v2'])
        started = await self.trial_service.tasks.start(
            self.owner, self.execution.h.request, event_key=key
        )
        return started['trial_id']

    async def halt(self):
        return await self.experiments.cancel(
            self.owner,
            EXPERIMENT_ID,
            expected_generation=self.execution.h.frozen['generation'],
            event_key='stop-actual-v2-lifetime',
        )

    async def until_frozen(self):
        await asyncio.wait_for(self.paused.wait(), 10)

    def call_row(self, trial):
        with closing(self.assets.store._conn()) as conn:
            return dict(conn.execute(CALL_OF_TRIAL, (trial,)).fetchone())

    def result_rows(self, trial):
        with closing(self.assets.store._conn()) as conn:
            return conn.execute(RESULT_COUNT, (trial,)).fetchone()[0]

    async def phase_after_wait(self, phase, tries=200):
        for _ in range(tries):
            record = await asyncio.to_thread(
                self.experiments.records.get, self.owner, EXPERIMENT_ID
            )
            if record['phase'] == phase:
                return record
            await asyncio.sleep(0.005)
        return record

    def expect_cleared(self, trial):
        """The call was interrupted and the trial workspace is gone."""
        self.assertEqual(self.call_row(trial)['status'], 'interrupted')
        self.assertFalse(self.execution.workspace_path.exists())

    # Tests

    async def test_a_stop_during_launch_refunds_before_the_engine_and_drains_the_worker(self):
        self.freeze_on = 'worker_ready'
        trial = await self.begin()
        await self.until_frozen()

        halted = await self.halt()
        self.assertEqual(halted['current']['phase'], 'cancelled')
        self.assertTrue(self.execution.closed)
        # The engine never got going, so the call is refunded instead of charged.
        row = self.call_row(trial)
        self.assertIsNone(row['engine_at'])
        self.assertEqual(self.call_row(trial)['status'], 'refunded')
        self.assertEqual(self.trial_service.tasks._tasks, {})

    async def test_a_terminal_row_alone_does_not_free_the_experiment_while_the_worker_lives(self):
        trial = await self.begin()
        await self.until_frozen()

        # Cancel the trial in the database only, while its worker keeps going.
        live = await asyncio.to_thread(self.trial_service.trials.get, self.owner, trial)
        await asyncio.to_thread(
            self.trial_service.trials.cancel,
            self.owner,
            trial,
            expected_generation=live['generation'],
            event_key='db-terminal-live-v2-worker',
        )
        self.assertFalse(self.execution.closed)
        self.assertIsNotNone(self.call_row(trial)['engine_at'])

        halted = await self.halt()
        self.assertEqual(halted['current']['phase'], 'cancelled')
        self.assertTrue(self.execution.closed)
        self.expect_cleared(trial)
        self.assertEqual(self.trial_service.tasks._tasks, {})

    async def test_a_stop_waits_for_the_checker_and_drops_its_late_outcome(self):
        self.freeze_on = None
        inside = threading.Event()
        go_on = threading.Event()
        real = evaluation.evaluate_trial

        def held(*args, **kwargs):
            inside.set()
            if go_on.wait(10):
                return real(*args, **kwargs)
            raise AssertionError('The technical checker was never released')

        with patch.object(evaluation, 'evaluate_trial', side_effect=held):
            trial = await self.begin()
            stopping = None
            try:
                self.assertTrue(await asyncio.to_thread(inside.wait, 10))
                stopping = asyncio.create_task(self.halt())
                record = await self.phase_after_wait('stopping')
                # The stop is held up by the checker rather than finishing around it.
                self.assertEqual(record['phase'], 'stopping')
                self.assertFalse(stopping.done())
                go_on.set()
                self.assertEqual((await stopping)['current']['phase'], 'cancelled')
            finally:
                go_on.set()
                if stopping is not None:
                    await asyncio.gather(stopping, return_exceptions=True)

        # Whatever the checker decided late must never be published.
        self.assertEqual(self.result_rows(trial), 0)
        self.expect_cleared(trial)


if __name__ == '__main__':
    unittest.main()
