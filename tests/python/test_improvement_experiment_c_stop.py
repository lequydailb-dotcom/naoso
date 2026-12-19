"""A stopped experiment must also fence every piece of work it started.

The proposal fixture supplies a real proposal workflow. Each case below halts the
experiment at a different point (a role that has not run yet, a native call in
flight, a slow capability check, a publication arriving late) and then proves the
halted work left nothing behind.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_experiment_service import ExperimentService
from improvement_trial_service import OwnerTrialService
import test_improvement_proposals as proposal_fixture

EXPERIMENT = 'association-experiment'
DEFAULT_STOP_KEY = 'stop-all-experiment-work'
CAPABILITY_CHECK = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'
CAPABILITY_OK = {'supported': True, 'capability_hash': 'c' * 64}
LATE_FAILURES = (IM.ConflictError, PermissionError)
TRIAL_CALL_SQL = (
    'SELECT c.status,c.engine_at FROM agent_calls c JOIN '
    'improvement_trial_attempts a ON a.call_id=c.id WHERE a.trial_id=?'
)
PROPOSE_CALLS_SQL = (
    "SELECT status,engine_at FROM agent_calls WHERE purpose='improve_propose' ORDER BY id"
)


def native_supported():
    return patch(CAPABILITY_CHECK, return_value=CAPABILITY_OK)


class HeldThread:
    """A checkpoint where a worker thread parks until the test lets it continue."""

    def __init__(self, stuck_message):
        self.stuck_message = stuck_message
        self.reached = threading.Event()
        self.release = threading.Event()

    def park(self):
        self.reached.set()
        released = self.release.wait(10)
        if not released:
            raise AssertionError(self.stuck_message)

    async def reached_in_time(self):
        return await asyncio.to_thread(self.reached.wait, 10)


class ExperimentStopFenceTests(unittest.IsolatedAsyncioTestCase):
    # Take single members of ProposalTests; subclassing it would rerun its own cases.
    _fixture = proposal_fixture.ProposalTests
    setUp = _fixture.setUp
    prepare = _fixture.prepare
    factory = _fixture.factory
    adapter = _fixture.adapter
    body_patch = _fixture.body_patch

    # --- building blocks -------------------------------------------------------

    def build_service(self):
        trial_service = OwnerTrialService(self.host)
        self.addAsyncCleanup(trial_service.close)
        experiment_service = ExperimentService(self.f.plans, trial_service)
        self.addAsyncCleanup(experiment_service.close)
        return experiment_service

    async def build_prepared_service(self, *, check_roles=True):
        await self.prepare()
        experiment_service = self.build_service()
        if check_roles:
            self.assertTrue(
                hasattr(experiment_service, 'proposals'),
                'Experiment must own its concrete role workflows',
            )
        return experiment_service

    def record(self):
        return self.f.plans.records.get(self.owner, EXPERIMENT)

    def assert_phase(self, result, phase):
        self.assertEqual(result['current']['phase'], phase)

    async def stop(self, experiment_service, key=DEFAULT_STOP_KEY):
        generation = self.record()['generation']
        return await experiment_service.cancel(
            self.owner, EXPERIMENT, expected_generation=generation, event_key=key
        )

    def query_row(self, sql, params=()):
        with closing(self.assets.store._conn()) as connection:
            return connection.execute(sql, params).fetchone()

    def query_rows(self, sql):
        with closing(self.assets.store._conn()) as connection:
            return list(connection.execute(sql))

    def count_rows(self, table):
        return self.query_row('SELECT count(*) FROM ' + table)[0]

    def refuse_source_capture(self):
        failure = AssertionError('Stop must not capture source')
        return patch.object(self.host, '_snapshot_observe', side_effect=failure)

    def script_native_role(self, experiment_service, *, hang):
        """Point role execution at the fixture adapter, which answers with one patch."""
        self.acked = asyncio.Event()
        self.closed = asyncio.Event()
        self.hang = hang
        proposal = {'version': 1, 'kind': 'patches', 'patches': [self.body_patch()]}
        self.body = IM._json(proposal)
        experiment_service.operation_tasks.runner.adapter_factory = self.adapter

    def launch_generation(self, experiment_service, event_key):
        generation = experiment_service.proposals.generate(
            self.owner, EXPERIMENT, expected_generation=3, event_key=event_key
        )
        return asyncio.create_task(generation)

    async def wait_for_stopping_phase(self):
        attempts_left = 200
        while attempts_left and self.record()['phase'] != 'stopping':
            attempts_left -= 1
            await asyncio.sleep(0.005)
        self.assertEqual(self.record()['phase'], 'stopping')

    @staticmethod
    def plant_unrelated_journal(workspace, operation_id, content):
        _, journal = workspace._paths(operation_id, 1)
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_bytes(content)
        return journal

    async def stop_while_worker_parked(
        self, experiment_service, checkpoint, generation_task, finish_stop, table_left_empty
    ):
        """Start a stop while a worker is parked, let `finish_stop` settle it, then audit."""
        stop_task = None
        try:
            self.assertTrue(await checkpoint.reached_in_time())
            stop_task = asyncio.create_task(self.stop(experiment_service))
            await self.wait_for_stopping_phase()
            await finish_stop(stop_task)
            with self.assertRaises(LATE_FAILURES):
                await generation_task
            self.assertEqual(self.count_rows(table_left_empty), 0)
        finally:
            checkpoint.release.set()
            unfinished = [task for task in (generation_task, stop_task) if task is not None]
            await asyncio.gather(*unfinished, return_exceptions=True)

    # --- cases -----------------------------------------------------------------

    async def test_stop_before_any_role_refunds_the_unstarted_preparation(self):
        experiment_service = self.build_service()
        with self.refuse_source_capture():
            halted = await self.stop(experiment_service)
        self.assert_phase(halted, 'cancelled')
        trial_id = self.admitted.trial_id
        self.assertEqual(experiment_service.trials.get(self.owner, trial_id)['status'], 'cancelled')
        call = self.query_row(TRIAL_CALL_SQL, (trial_id,))
        # Nothing reached the engine, so the reserved call goes back unused.
        self.assertEqual(call['status'], 'refunded')
        self.assertIsNone(call['engine_at'])

    async def test_stop_cancels_a_begun_role_that_never_reached_native(self):
        experiment_service = await self.build_prepared_service()
        # All role workflows run on the experiment's own trial service and task pool.
        execution = experiment_service.execution
        shared_tasks = experiment_service.operation_tasks
        self.assertIs(execution.trial_service, experiment_service.trial_service)
        self.assertIs(experiment_service.proposals.tasks, shared_tasks)
        self.assertIs(experiment_service.semantic.tasks, shared_tasks)
        self.assertIs(execution.workspace.brain_barrier, experiment_service.trials.workspace)

        begin_request = {'experiment_id': EXPERIMENT, 'expected_generation': 3}
        with native_supported():
            begun = await asyncio.to_thread(
                experiment_service.proposals._begin,
                self.owner,
                begin_request,
                'begin-pending-role-before-stop',
            )
        # Withdrawn consent and a disabled policy must not get in the way of stopping.
        self.host.revoke(
            self.owner,
            EXPERIMENT,
            expected_generation=1,
            event_key='revoke-before-pending-role-stop',
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-before-pending-role-stop'
        )
        with self.refuse_source_capture():
            halted = await self.stop(experiment_service)
        role = execution.get(self.owner, begun['operation_id'])
        self.assertEqual((role['status'], role['attempt']), ('cancelled', 0))
        self.assert_phase(halted, 'cancelled')

    async def test_stop_aborts_running_native_and_joins_the_proposer(self):
        experiment_service = await self.build_prepared_service()
        self.script_native_role(experiment_service, hang=True)
        with native_supported():
            generation_task = self.launch_generation(
                experiment_service, 'start-native-before-experiment-stop'
            )
            try:
                await asyncio.wait_for(self.acked.wait(), 10)
                halted = await asyncio.wait_for(self.stop(experiment_service), 10)
                self.assert_phase(halted, 'cancelled')
                self.assertTrue(self.closed.is_set())
                self.assertTrue(generation_task.done())
                operation = self.query_row('SELECT status FROM improvement_operations')
                call = self.query_row(
                    "SELECT status,engine_at FROM agent_calls WHERE purpose='improve_propose'"
                )
                self.assertEqual(self.count_rows('improvement_skill_candidates'), 0)
                self.assertEqual(operation['status'], 'cancelled')
                # The engine had already started, so this call is billed rather than refunded.
                self.assertIsNotNone(call['engine_at'])
                self.assertNotEqual(call['status'], 'refunded')
            finally:
                generation_task.cancel()
                await asyncio.gather(generation_task, return_exceptions=True)

    async def test_stop_survives_caller_cancellation_while_publication_runs(self):
        experiment_service = await self.build_prepared_service()
        self.script_native_role(experiment_service, hang=False)
        checkpoint = HeldThread('Publication thread was not released')
        publish_for_real = experiment_service.proposals._publish

        def parked_publish(*args, **kwargs):
            checkpoint.park()
            return publish_for_real(*args, **kwargs)

        async def cancel_caller_twice(stop_task):
            # Two cancellations of the waiting caller still may not abandon the publisher.
            stop_task.cancel()
            stop_task.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(stop_task.done())
            checkpoint.release.set()
            with self.assertRaises(asyncio.CancelledError):
                await stop_task
            self.assertEqual(self.record()['phase'], 'cancelled')

        publish_patch = patch.object(
            experiment_service.proposals, '_publish', side_effect=parked_publish
        )
        with native_supported(), publish_patch:
            generation_task = self.launch_generation(
                experiment_service, 'start-late-publication-before-stop'
            )
            await self.stop_while_worker_parked(
                experiment_service,
                checkpoint,
                generation_task,
                cancel_caller_twice,
                'improvement_proposal_publications',
            )

    async def test_stop_waits_for_slow_preflight_and_blocks_its_late_operation(self):
        experiment_service = await self.build_prepared_service(check_roles=False)
        checkpoint = HeldThread('Preflight was not released')

        def parked_preflight(*args):
            checkpoint.park()
            return CAPABILITY_OK

        async def release_then_await(stop_task):
            self.assertFalse(stop_task.done())
            checkpoint.release.set()
            self.assert_phase(await stop_task, 'cancelled')

        with patch(CAPABILITY_CHECK, side_effect=parked_preflight):
            generation_task = self.launch_generation(
                experiment_service, 'slow-proposal-native-preflight'
            )
            # The check only returns after the stop, so it may not open an operation.
            await self.stop_while_worker_parked(
                experiment_service,
                checkpoint,
                generation_task,
                release_then_await,
                'improvement_operations',
            )

    async def test_recovery_leaves_an_unrelated_damaged_journal_untouched(self):
        experiment_service = self.build_service()
        damaged = b'{"state":"corrupt-unrelated-journal"}'
        journal = self.plant_unrelated_journal(
            experiment_service.execution.workspace, 'unrelated-native-operation', damaged
        )
        trial_id = self.admitted.trial_id
        trial = experiment_service.trials.get(self.owner, trial_id)
        past_deadline = trial['request']['deadline_at'] + 1

        with patch('improvement_trials.time.time', return_value=past_deadline):
            recovered = await experiment_service.recover(
                self.owner, EXPERIMENT, event_key='recover-selected-preparation'
            )
        self.assert_phase(recovered, 'preparing')
        self.assertEqual(experiment_service.trials.get(self.owner, trial_id)['status'], 'not_run')
        self.assertEqual(journal.read_bytes(), damaged)
        self.assertEqual(self.query_row(TRIAL_CALL_SQL, (trial_id,))['status'], 'refunded')

    async def test_recovery_after_stop_cleans_every_attempt_of_the_role(self):
        experiment_service = await self.build_prepared_service(check_roles=False)
        self.script_native_role(experiment_service, hang=False)
        # The first native answer is a 503 and gets retried; the retry succeeds.
        self.native_statuses = [503, None]
        with native_supported():
            outcome = await experiment_service.proposals.generate(
                self.owner,
                EXPERIMENT,
                expected_generation=3,
                event_key='role-with-one-actual-infrastructure-retry',
            )
        self.assertEqual(outcome['status'], 'proposals_staged')
        self.assertEqual(self.native_queries, 2)
        operation_id = outcome['operation_id']
        attempts = experiment_service.execution.get(self.owner, operation_id)['attempts']
        self.assertEqual([attempt['status'] for attempt in attempts], ['interrupted', 'completed'])

        # While attempt 2 still holds its execution lock the stop can only reach 'stopping'.
        workspace = experiment_service.execution.workspace
        lock = workspace.acquire_execution(self.owner.brain_id, operation_id, 2)
        self.assertIsNotNone(lock)
        generation = self.record()['generation']
        stop_key = 'stop-db-terminal-with-held-role-kernel'
        try:
            halted = await experiment_service.cancel(
                self.owner, EXPERIMENT, expected_generation=generation, event_key=stop_key
            )
            self.assert_phase(halted, 'stopping')
        finally:
            workspace.release_execution(lock)

        foreign = b'{"unrelated":"invalid-journal"}'
        journal = self.plant_unrelated_journal(workspace, 'unrelated-corrupt-role', foreign)
        cleaned_attempts = []
        cleanup_for_real = workspace.cleanup_proven

        def tracked_cleanup(target_id, attempt, receipt):
            cleaned_attempts.append((target_id, attempt))
            return cleanup_for_real(target_id, attempt, receipt)

        with patch.object(workspace, 'cleanup_proven', side_effect=tracked_cleanup):
            recovered = await experiment_service.recover(
                self.owner, EXPERIMENT, event_key='recover-all-role-attempts-only'
            )
        self.assert_phase(recovered, 'cancelled')
        # Exactly this role's two attempts were cleaned; the foreign journal is unchanged.
        self.assertEqual(set(cleaned_attempts), {(operation_id, 1), (operation_id, 2)})
        self.assertEqual(journal.read_bytes(), foreign)

        repeated = await experiment_service.cancel(
            self.owner, EXPERIMENT, expected_generation=generation, event_key=stop_key
        )
        self.assertEqual(repeated['acknowledgment'], halted['acknowledgment'])
        self.assert_phase(repeated, 'cancelled')
        calls = self.query_rows(PROPOSE_CALLS_SQL)
        self.assertEqual([call['status'] for call in calls], ['interrupted', 'ok'])
        self.assertTrue(all(call['engine_at'] is not None for call in calls))


if __name__ == '__main__':
    unittest.main()
