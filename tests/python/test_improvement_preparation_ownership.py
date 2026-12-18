"""Who owns the next pilot cell of a multi-cell preparation.

A later cell is an immutable link: it may only be reserved once the runner has fully let go of
the cell before it, and never twice.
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

# Rows counted in each table, in this order, after every step.
COUNTED_TABLES = ('improvement_preparation_trial_links', 'improvement_trials', 'agent_calls')
ONE_CELL = (1, 1, 1)
TWO_CELLS = (2, 2, 2)
GATE_TIMEOUT = 10


class PreparationOwnershipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = execution_tests.PreparationExecutionTests()
        self.f.setUp(repeat_policy='pilot')
        self.addCleanup(self.f.doCleanups)
        self.preparation = self.f.f.service()

    def next(self, key='owner-next-pilot-second'):
        return self.f.f.admit(event_key=key)

    def counts(self):
        with closing(self.f.assets.store._conn()) as conn:
            return tuple(
                conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                for table in COUNTED_TABLES
            )

    def cell_position(self, trial):
        return trial.request['preparation']['cell_position']

    async def run_admitted_to_completion(self):
        trial_runner = TrialRunner(
            self.f.trials,
            context_loader=self.f.host.context_loader,
            live_guard=self.f.host.live_guard,
            adapter_factory=self.f.factory,
        )
        result = await trial_runner.run(self.f.owner, self.f.admitted.trial_id)
        self.assertEqual(result['status'], 'completed', result)
        return result

    async def test_a_quick_next_may_not_reserve_behind_a_waiting_cell(self):
        self.assertEqual(self.cell_position(self.f.admitted), 0)
        with self.assertRaises(improvement_store.ConflictError):
            self.next()
        self.assertEqual(self.counts(), ONE_CELL)
        # Re-admitting with the first key just replays the stored admission.
        replayed = self.f.f.admit()
        self.assertEqual(replayed, self.f.admitted)
        self.assertEqual(self.counts(), ONE_CELL)

    async def test_sql_completion_may_not_release_the_next_cell_before_teardown(self):
        cleanup_started, release_cleanup = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        real_cleanup = self.f.trials.workspace.cleanup

        def held_cleanup(*args):
            loop.call_soon_threadsafe(cleanup_started.set)
            if not release_cleanup.wait(GATE_TIMEOUT):
                raise AssertionError('Owned cleanup was not released')
            return real_cleanup(*args)

        with patch.object(self.f.trials.workspace, 'cleanup', side_effect=held_cleanup):
            first_run = asyncio.create_task(self.run_admitted_to_completion())
            try:
                await asyncio.wait_for(cleanup_started.wait(), GATE_TIMEOUT)
                # The database already says completed and holds a result...
                stored = self.f.trials.get(self.f.owner, self.f.admitted.trial_id)
                self.assertEqual(stored['status'], 'completed')
                self.assertIsNotNone(
                    self.f.trials.read_result(self.f.owner, self.f.admitted.trial_id, 1)
                )
                # ...but the workspace is still being torn down, so the cell is not free yet.
                self.assertFalse(first_run.done())
                with self.assertRaises(improvement_store.ConflictError):
                    self.next()
                self.assertEqual(self.counts(), ONE_CELL)
            finally:
                release_cleanup.set()
                await asyncio.wait_for(first_run, GATE_TIMEOUT)
        second_cell = self.next()
        self.assertEqual(self.cell_position(second_cell), 1)
        self.assertEqual(self.counts(), TWO_CELLS)

    async def test_parallel_next_during_slow_precheck_reserves_only_one_cell(self):
        from improvement_claude import ClaudeTrialAdapter

        # Two owner requests race for the one pilot cell left, and the first of them is
        # parked inside the native availability check when the second arrives.
        await self.run_admitted_to_completion()
        verify_entered, release_verify = threading.Event(), threading.Event()

        def held_verify(adapter):
            verify_entered.set()
            if not release_verify.wait(GATE_TIMEOUT):
                raise AssertionError('Native metadata preflight was not released')
            return {'supported': True, 'capability_hash': 'c' * 64}

        def admit_next(key):
            return self.preparation.admit_next(
                self.f.owner, 'association-experiment', expected_generation=2, event_key=key
            )

        with (
            patch.object(ClaudeTrialAdapter, 'verify', held_verify),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            winner = pool.submit(admit_next, 'owner-concurrent-next-first')
            try:
                self.assertTrue(await asyncio.to_thread(verify_entered.wait, 5))
                loser = pool.submit(admit_next, 'owner-concurrent-next-second')
                with self.assertRaises(improvement_store.ConflictError):
                    await asyncio.to_thread(loser.result, 5)
            finally:
                release_verify.set()
                reserved = await asyncio.to_thread(winner.result, 5)
        self.assertEqual(self.cell_position(reserved), 1)
        self.assertEqual(self.counts(), TWO_CELLS)

    async def test_two_genuine_solver_results_can_complete_the_pilot(self):
        await self.run_admitted_to_completion()
        self.f.admitted = self.next()
        await self.run_admitted_to_completion()
        experiment = self.preparation.complete(
            self.f.owner,
            'association-experiment',
            expected_generation=2,
            event_key='owner-complete-two-pilot-results',
        )
        self.assertEqual((experiment['phase'], len(experiment['result_refs'])), ('proposing', 2))
        self.assertEqual(self.counts(), TWO_CELLS)


if __name__ == '__main__':
    unittest.main()
