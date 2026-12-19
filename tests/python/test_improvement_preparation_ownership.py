"""Ownership of the next pilot cell when a preparation has more than one cell.

Each later cell is an immutable link. It can be reserved only after the runner has
completely released the cell before it, and it can never be reserved twice.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_store
from improvement_trial_runner import TrialRunner
import test_improvement_preparation_execution as execution_tests

# (links, trials, agent calls) after one cell and after two cells.
TABLES = ('improvement_preparation_trial_links', 'improvement_trials', 'agent_calls')
AFTER_FIRST = (1, 1, 1)
AFTER_SECOND = (2, 2, 2)
WAIT = 10
EXPERIMENT = 'association-experiment'
Conflict = improvement_store.ConflictError


def _position(admitted):
    return admitted.request['preparation']['cell_position']


class PreparationOwnershipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = execution_tests.PreparationExecutionTests()
        base.setUp(repeat_policy='pilot')
        self.addCleanup(base.doCleanups)
        self.f = base
        self.preparation = base.f.service()

    def next(self, key='owner-next-pilot-second'):
        return self.f.f.admit(event_key=key)

    def counts(self):
        with closing(self.f.assets.store._conn()) as connection:
            totals = []
            for table in TABLES:
                totals.append(connection.execute('SELECT count(*) FROM ' + table).fetchone()[0])
            return tuple(totals)

    def assert_next_refused(self):
        with self.assertRaises(Conflict):
            self.next()
        self.assertEqual(self.counts(), AFTER_FIRST)

    async def finish_current(self):
        base = self.f
        runner = TrialRunner(
            base.trials,
            context_loader=base.host.context_loader,
            live_guard=base.host.live_guard,
            adapter_factory=base.factory,
        )
        outcome = await runner.run(base.owner, base.admitted.trial_id)
        self.assertEqual(outcome['status'], 'completed', outcome)
        return outcome

    async def test_a_quick_next_may_not_reserve_behind_a_waiting_cell(self):
        self.assertEqual(_position(self.f.admitted), 0)
        self.assert_next_refused()
        # The original key only replays the admission that is already stored.
        self.assertEqual(self.f.f.admit(), self.f.admitted)
        self.assertEqual(self.counts(), AFTER_FIRST)

    async def test_sql_completion_may_not_release_the_next_cell_before_teardown(self):
        base = self.f
        workspace = base.trials.workspace
        teardown_began, let_teardown_go = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        real_cleanup = workspace.cleanup

        def blocking_cleanup(*args):
            loop.call_soon_threadsafe(teardown_began.set)
            if not let_teardown_go.wait(WAIT):
                raise AssertionError('Owned cleanup was not released')
            return real_cleanup(*args)

        trial_id = base.admitted.trial_id
        with patch.object(workspace, 'cleanup', side_effect=blocking_cleanup):
            running = asyncio.create_task(self.finish_current())
            try:
                await asyncio.wait_for(teardown_began.wait(), WAIT)
                # SQL already records completion and a stored result ...
                self.assertEqual(base.trials.get(base.owner, trial_id)['status'], 'completed')
                self.assertIsNotNone(base.trials.read_result(base.owner, trial_id, 1))
                # ... yet teardown is still running, so the next cell stays locked.
                self.assertFalse(running.done())
                self.assert_next_refused()
            finally:
                let_teardown_go.set()
                await asyncio.wait_for(running, WAIT)
        self.assertEqual(_position(self.next()), 1)
        self.assertEqual(self.counts(), AFTER_SECOND)

    async def test_parallel_next_during_slow_precheck_reserves_only_one_cell(self):
        from improvement_claude import ClaudeTrialAdapter

        # One pilot cell is left. The first owner request is parked inside the native
        # availability check when a second request arrives for the same cell.
        await self.finish_current()
        parked, unpark = threading.Event(), threading.Event()

        def parked_verify(adapter):
            parked.set()
            if not unpark.wait(WAIT):
                raise AssertionError('Native metadata preflight was not released')
            return {'supported': True, 'capability_hash': 'c' * 64}

        def request_next(key):
            return self.preparation.admit_next(
                self.f.owner, EXPERIMENT, expected_generation=2, event_key=key
            )

        with (
            patch.object(ClaudeTrialAdapter, 'verify', parked_verify),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(request_next, 'owner-concurrent-next-first')
            try:
                self.assertTrue(await asyncio.to_thread(parked.wait, 5))
                second = pool.submit(request_next, 'owner-concurrent-next-second')
                with self.assertRaises(Conflict):
                    await asyncio.to_thread(second.result, 5)
            finally:
                unpark.set()
                reserved = await asyncio.to_thread(first.result, 5)
        self.assertEqual(_position(reserved), 1)
        self.assertEqual(self.counts(), AFTER_SECOND)

    async def test_two_genuine_solver_results_can_complete_the_pilot(self):
        for step in range(2):
            if step:
                self.f.admitted = self.next()
            await self.finish_current()
        experiment = self.preparation.complete(
            self.f.owner,
            EXPERIMENT,
            expected_generation=2,
            event_key='owner-complete-two-pilot-results',
        )
        summary = (experiment['phase'], len(experiment['result_refs']))
        self.assertEqual(summary, ('proposing', 2))
        self.assertEqual(self.counts(), AFTER_SECOND)


if __name__ == '__main__':
    unittest.main()
