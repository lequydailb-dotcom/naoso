"""Stopping an experiment also fences the preparation and role work it owns.

Uses the real proposal workflow from ProposalTests. Each test stops the experiment at
a different moment (pending role, running native call, slow preflight, late
publication) and checks nothing escapes the stop.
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

EXPERIMENT_ID = 'association-experiment'
VERIFY_TARGET = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'
FAKE_CAPABILITY = {'supported': True, 'capability_hash': 'c' * 64}
TRIAL_CALL_SQL = (
    'SELECT c.status,c.engine_at FROM agent_calls c JOIN '
    'improvement_trial_attempts a ON a.call_id=c.id WHERE a.trial_id=?'
)


def _native_available():
    return patch(VERIFY_TARGET, return_value=FAKE_CAPABILITY)


class _Gate:
    """Lets a background thread announce it arrived, then wait until released."""

    def __init__(self, timeout_message):
        self.timeout_message = timeout_message
        self.arrived = threading.Event()
        self.release = threading.Event()

    def hold(self):
        self.arrived.set()
        if not self.release.wait(10):
            raise AssertionError(self.timeout_message)

    async def wait_arrived(self):
        return await asyncio.to_thread(self.arrived.wait, 10)


class ExperimentCStopTests(unittest.IsolatedAsyncioTestCase):
    # Borrowed from ProposalTests piece by piece; inheriting would run its tests too.
    _proposal_tests = proposal_fixture.ProposalTests
    setUp = _proposal_tests.setUp
    prepare = _proposal_tests.prepare
    factory = _proposal_tests.factory
    adapter = _proposal_tests.adapter
    body_patch = _proposal_tests.body_patch

    def service(self):
        trials = OwnerTrialService(self.host)
        self.addAsyncCleanup(trials.close)
        experiments = ExperimentService(self.f.plans, trials)
        self.addAsyncCleanup(experiments.close)
        return experiments

    def current(self):
        return self.f.plans.records.get(self.owner, EXPERIMENT_ID)

    async def stop(self, service, key='stop-all-experiment-work'):
        return await service.cancel(
            self.owner,
            EXPERIMENT_ID,
            expected_generation=self.current()['generation'],
            event_key=key,
        )

    def count_rows(self, table):
        with closing(self.assets.store._conn()) as connection:
            return connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]

    def forbid_source_capture(self):
        return patch.object(
            self.host,
            '_snapshot_observe',
            side_effect=AssertionError('Stop must not capture source'),
        )

    def assert_owns_role_workflows(self, service):
        self.assertTrue(
            hasattr(service, 'proposals'), 'Experiment must own its concrete role workflows'
        )

    def use_scripted_native(self, service, *, hang):
        """Route role execution to the fixture adapter, which returns one patch proposal."""
        self.acked = asyncio.Event()
        self.closed = asyncio.Event()
        self.hang = hang
        self.body = IM._json({'version': 1, 'kind': 'patches', 'patches': [self.body_patch()]})
        service.operation_tasks.runner.adapter_factory = self.adapter

    def start_generation(self, service, event_key):
        return asyncio.create_task(
            service.proposals.generate(
                self.owner, EXPERIMENT_ID, expected_generation=3, event_key=event_key
            )
        )

    async def wait_until_stopping(self):
        for _ in range(200):
            if self.current()['phase'] == 'stopping':
                break
            await asyncio.sleep(0.005)
        self.assertEqual(self.current()['phase'], 'stopping')

    async def test_preparation_reservation_cannot_outlive_experiment_terminal_state(self):
        service = self.service()
        with self.forbid_source_capture():
            stopped = await self.stop(service)
        self.assertEqual(stopped['current']['phase'], 'cancelled')
        trial = service.trials.get(self.owner, self.admitted.trial_id)
        self.assertEqual(trial['status'], 'cancelled')
        with closing(self.assets.store._conn()) as connection:
            call = connection.execute(TRIAL_CALL_SQL, (self.admitted.trial_id,)).fetchone()
        # The preparation never reached the engine, so its call is refunded.
        self.assertEqual(call['status'], 'refunded')
        self.assertIsNone(call['engine_at'])

    async def test_pending_actual_role_is_fenced_even_with_no_native_attempt(self):
        await self.prepare()
        service = self.service()
        self.assert_owns_role_workflows(service)
        # Every role workflow shares the experiment's trial service and task pool.
        self.assertIs(service.execution.trial_service, service.trial_service)
        self.assertIs(service.proposals.tasks, service.operation_tasks)
        self.assertIs(service.semantic.tasks, service.operation_tasks)
        self.assertIs(service.execution.workspace.brain_barrier, service.trials.workspace)

        with _native_available():
            pending_role = await asyncio.to_thread(
                service.proposals._begin,
                self.owner,
                {'experiment_id': EXPERIMENT_ID, 'expected_generation': 3},
                'begin-pending-role-before-stop',
            )
        # Even with consent revoked and the policy off, stopping still works.
        self.host.revoke(
            self.owner,
            EXPERIMENT_ID,
            expected_generation=1,
            event_key='revoke-before-pending-role-stop',
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-before-pending-role-stop'
        )
        with self.forbid_source_capture():
            stopped = await self.stop(service)
        role = service.execution.get(self.owner, pending_role['operation_id'])
        self.assertEqual((role['status'], role['attempt']), ('cancelled', 0))
        self.assertEqual(stopped['current']['phase'], 'cancelled')

    async def test_halt_aborts_marked_native_before_joining_entire_proposer(self):
        await self.prepare()
        service = self.service()
        self.assert_owns_role_workflows(service)
        self.use_scripted_native(service, hang=True)
        with _native_available():
            generation_task = self.start_generation(service, 'start-native-before-experiment-stop')
            try:
                await asyncio.wait_for(self.acked.wait(), 10)
                stopped = await asyncio.wait_for(self.stop(service), 10)
                self.assertEqual(stopped['current']['phase'], 'cancelled')
                self.assertTrue(self.closed.is_set())
                self.assertTrue(generation_task.done())
                with closing(self.assets.store._conn()) as connection:
                    operation = connection.execute(
                        'SELECT status FROM improvement_operations'
                    ).fetchone()
                    call = connection.execute(
                        "SELECT status,engine_at FROM agent_calls WHERE purpose='improve_propose'"
                    ).fetchone()
                    self.assertEqual(
                        connection.execute(
                            'SELECT count(*) FROM improvement_skill_candidates'
                        ).fetchone()[0],
                        0,
                    )
                self.assertEqual(operation['status'], 'cancelled')
                # The engine did start, so the call is charged, not refunded.
                self.assertIsNotNone(call['engine_at'])
                self.assertNotEqual(call['status'], 'refunded')
            finally:
                generation_task.cancel()
                await asyncio.gather(generation_task, return_exceptions=True)

    async def test_halt_waits_for_db_terminal_publication_thread_through_caller_cancellation(self):
        await self.prepare()
        service = self.service()
        self.assert_owns_role_workflows(service)
        self.use_scripted_native(service, hang=False)
        gate = _Gate('Publication thread was not released')
        real_publish = service.proposals._publish

        def held_publish(*args, **kwargs):
            gate.hold()
            return real_publish(*args, **kwargs)

        with (
            _native_available(),
            patch.object(service.proposals, '_publish', side_effect=held_publish),
        ):
            generation_task = self.start_generation(service, 'start-late-publication-before-stop')
            stop_task = None
            try:
                self.assertTrue(await gate.wait_arrived())
                stop_task = asyncio.create_task(self.stop(service))
                await self.wait_until_stopping()
                # Cancelling the caller twice must not let the stop abandon the publisher.
                stop_task.cancel()
                stop_task.cancel()
                await asyncio.sleep(0.02)
                self.assertFalse(stop_task.done())
                gate.release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await stop_task
                self.assertEqual(self.current()['phase'], 'cancelled')
                with self.assertRaises((IM.ConflictError, PermissionError)):
                    await generation_task
                self.assertEqual(self.count_rows('improvement_proposal_publications'), 0)
            finally:
                gate.release.set()
                pending = [generation_task] if stop_task is None else [generation_task, stop_task]
                await asyncio.gather(*pending, return_exceptions=True)

    async def test_halt_joins_slow_preflight_and_fences_its_late_operation_creation(self):
        await self.prepare()
        service = self.service()
        gate = _Gate('Preflight was not released')

        def held_preflight(*args):
            gate.hold()
            return FAKE_CAPABILITY

        with patch(VERIFY_TARGET, side_effect=held_preflight):
            generation_task = self.start_generation(service, 'slow-proposal-native-preflight')
            stop_task = None
            try:
                self.assertTrue(await gate.wait_arrived())
                stop_task = asyncio.create_task(self.stop(service))
                await self.wait_until_stopping()
                self.assertFalse(stop_task.done())
                gate.release.set()
                self.assertEqual((await stop_task)['current']['phase'], 'cancelled')
                with self.assertRaises((IM.ConflictError, PermissionError)):
                    await generation_task
                # The preflight finished after the stop, so no operation may be created.
                self.assertEqual(self.count_rows('improvement_operations'), 0)
            finally:
                gate.release.set()
                pending = [generation_task] if stop_task is None else [generation_task, stop_task]
                await asyncio.gather(*pending, return_exceptions=True)

    async def test_selected_preparation_recovery_never_reads_an_unrelated_damaged_journal(self):
        service = self.service()
        _, unrelated_journal = service.execution.workspace._paths('unrelated-native-operation', 1)
        unrelated_journal.parent.mkdir(parents=True, exist_ok=True)
        corrupt = b'{"state":"corrupt-unrelated-journal"}'
        unrelated_journal.write_bytes(corrupt)
        trial_id = self.admitted.trial_id
        deadline = service.trials.get(self.owner, trial_id)['request']['deadline_at']

        with patch('improvement_trials.time.time', return_value=deadline + 1):
            recovered = await service.recover(
                self.owner, EXPERIMENT_ID, event_key='recover-selected-preparation'
            )
        self.assertEqual(recovered['current']['phase'], 'preparing')
        self.assertEqual(service.trials.get(self.owner, trial_id)['status'], 'not_run')
        self.assertEqual(unrelated_journal.read_bytes(), corrupt)
        with closing(self.assets.store._conn()) as connection:
            call = connection.execute(
                'SELECT c.status FROM agent_calls c JOIN improvement_trial_attempts a '
                'ON a.call_id=c.id WHERE a.trial_id=?',
                (trial_id,),
            ).fetchone()
        self.assertEqual(call['status'], 'refunded')

    async def test_all_actual_role_attempts_and_kernel_lifetime_survive_db_terminal_state(self):
        await self.prepare()
        service = self.service()
        self.use_scripted_native(service, hang=False)
        # First native call fails with 503 (retried once), the second succeeds.
        self.native_statuses = [503, None]
        with _native_available():
            generated = await service.proposals.generate(
                self.owner,
                EXPERIMENT_ID,
                expected_generation=3,
                event_key='role-with-one-actual-infrastructure-retry',
            )
        self.assertEqual(generated['status'], 'proposals_staged')
        self.assertEqual(self.native_queries, 2)
        operation_id = generated['operation_id']
        operation = service.execution.get(self.owner, operation_id)
        self.assertEqual(
            [attempt['status'] for attempt in operation['attempts']], ['interrupted', 'completed']
        )

        # Hold attempt 2's execution lock: the stop can only reach 'stopping'.
        workspace = service.execution.workspace
        held_lock = workspace.acquire_execution(self.owner.brain_id, operation_id, 2)
        self.assertIsNotNone(held_lock)
        generation = self.current()['generation']
        stop_key = 'stop-db-terminal-with-held-role-kernel'
        try:
            stopped = await service.cancel(
                self.owner, EXPERIMENT_ID, expected_generation=generation, event_key=stop_key
            )
            self.assertEqual(stopped['current']['phase'], 'stopping')
        finally:
            workspace.release_execution(held_lock)

        _, unrelated_journal = workspace._paths('unrelated-corrupt-role', 1)
        unrelated_journal.parent.mkdir(parents=True, exist_ok=True)
        unrelated_bytes = b'{"unrelated":"invalid-journal"}'
        unrelated_journal.write_bytes(unrelated_bytes)
        cleaned = []
        real_cleanup = workspace.cleanup_proven

        def record_cleanup(cleaned_id, attempt, receipt):
            cleaned.append((cleaned_id, attempt))
            return real_cleanup(cleaned_id, attempt, receipt)

        with patch.object(workspace, 'cleanup_proven', side_effect=record_cleanup):
            recovered = await service.recover(
                self.owner, EXPERIMENT_ID, event_key='recover-all-role-attempts-only'
            )
        self.assertEqual(recovered['current']['phase'], 'cancelled')
        # Both of this role's attempts were cleaned, and nothing else was touched.
        self.assertEqual(set(cleaned), {(operation_id, 1), (operation_id, 2)})
        self.assertEqual(unrelated_journal.read_bytes(), unrelated_bytes)

        replay = await service.cancel(
            self.owner, EXPERIMENT_ID, expected_generation=generation, event_key=stop_key
        )
        self.assertEqual(replay['acknowledgment'], stopped['acknowledgment'])
        self.assertEqual(replay['current']['phase'], 'cancelled')
        with closing(self.assets.store._conn()) as connection:
            calls = list(
                connection.execute(
                    "SELECT status,engine_at FROM agent_calls WHERE purpose='improve_propose' ORDER BY id"
                )
            )
        self.assertEqual([call['status'] for call in calls], ['interrupted', 'ok'])
        self.assertTrue(all(call['engine_at'] is not None for call in calls))


if __name__ == '__main__':
    unittest.main()
