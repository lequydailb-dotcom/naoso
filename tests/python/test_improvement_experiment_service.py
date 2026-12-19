"""Who owns an experiment's stop and its dispatch, checked against the real service.

No production native run is started. ``ExperimentServiceTests.asyncSetUp``, ``blocked`` and
``current`` are borrowed by other test classes, so they only use attributes that
``asyncSetUp`` itself creates.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import importlib.util
import subprocess
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import improvement_store as IM
from improvement_trial_service import OwnerTrialService
import test_improvement_experiment_lineage as fixtures

# Saved before any patch, so the ACL filter can still reach the real calls.
_REAL_RUN, _REAL_POPEN = subprocess.run, subprocess.Popen

EXPERIMENT_ID = 'association-experiment'
SUPPORTED = {'supported': True, 'capability_hash': 'd' * 64}


def _acl_only(initial, command, *args, **kwargs):
    """Allow only the disposable workspace ACL helpers to really run."""
    if Path(command[0]).name.lower() not in {'whoami', 'whoami.exe', 'icacls', 'icacls.exe'}:
        raise AssertionError('Only disposable workspace ACL metadata commands are permitted')
    return initial(command, *args, **kwargs)


if importlib.util.find_spec('improvement_experiment_service'):
    from improvement_experiment_service import ExperimentService
else:
    ExperimentService = None


def failing_event(real_event, operation_name, message):
    """An ``_event`` replacement that raises OSError for one operation only."""

    def event(connection, principal, key, operation, payload, result):
        if operation == operation_name:
            raise OSError(message)
        return real_event(connection, principal, key, operation, payload, result)

    return event


def blocking_call(entered, release, timeout_message, then):
    """Signal ``entered``, wait for ``release``, then return ``then()`` (which may raise)."""

    def call(*args, **kwargs):
        entered.set()
        if not release.wait(10):
            raise AssertionError(timeout_message)
        return then(*args, **kwargs)

    return call


def raise_permission(message):
    def raiser(*args, **kwargs):
        raise PermissionError(message)

    return raiser


class ExperimentServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = fixtures.LineageTests()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.enterContext(
            patch('subprocess.run', side_effect=lambda *a, **kw: _acl_only(_REAL_RUN, *a, **kw))
        )
        self.enterContext(
            patch('subprocess.Popen', side_effect=lambda *a, **kw: _acl_only(_REAL_POPEN, *a, **kw))
        )
        self.owner = self.h.owner
        self.assets = self.h.assets
        self.plans = self.h.h.plans()
        self.trial_service = OwnerTrialService(self.plans.host)
        self.addAsyncCleanup(self.trial_service.close)
        self.assertIsNotNone(ExperimentService, 'Concrete experiment lifetime service is absent')
        self.service = ExperimentService(self.plans, self.trial_service)
        self.addAsyncCleanup(self.service.close)

    async def cancel(self, key='owner-stop', generation=None):
        expected = self.h.frozen['generation'] if generation is None else generation
        return await self.service.cancel(
            self.owner, EXPERIMENT_ID, expected_generation=expected, event_key=key
        )

    def current(self):
        return self.plans.records.get(self.owner, EXPERIMENT_ID)

    def blocked(self):
        return self.plans.records.block(
            self.owner,
            EXPERIMENT_ID,
            {'code': 'runtime_unavailable', 'fingerprint': '0' * 64},
            expected_generation=self.h.frozen['generation'],
            event_key='host-recorded-runtime-blocker',
        )

    def next_slot_method(self):
        next_slot = getattr(self.service, 'next', None)
        self.assertTrue(callable(next_slot), 'Host-selected next-slot operation is absent')
        return next_slot

    def request_next(self, next_slot, event_key, generation=None):
        expected = self.h.frozen['generation'] if generation is None else generation
        return next_slot(
            self.owner,
            EXPERIMENT_ID,
            self.h.comparison['id'],
            expected_generation=expected,
            event_key=event_key,
        )

    async def wait_until_stopping(self):
        for _ in range(200):
            if self.current()['phase'] == 'stopping':
                break
            await asyncio.sleep(0.005)
        self.assertEqual(self.current()['phase'], 'stopping')

    async def test_empty_experiment_finishes_and_replay_keeps_initial_acknowledgment(self):
        # The experiment service shares the trial service's task and trial stores.
        self.assertIs(self.service.tasks, self.trial_service.tasks)
        self.assertIs(self.service.trials, self.trial_service.trials)
        stop = await self.cancel()
        self.assertEqual(stop['acknowledgment']['phase'], 'stopping')
        self.assertEqual(stop['current']['phase'], 'cancelled')
        self.assertEqual(stop['current']['generation'], stop['acknowledgment']['generation'] + 1)
        self.assertEqual(await self.cancel(), stop)
        with closing(self.assets.store._conn()) as connection:
            finish_events = connection.execute(
                "SELECT COUNT(*) FROM improvement_events WHERE operation='experiment_finish_stop'"
            ).fetchone()[0]
            self.assertEqual(finish_events, 1)

    async def test_foreign_live_brain_lock_retains_capacity_until_explicit_recovery(self):
        workspace = self.service.trials.workspace
        foreign_lock = workspace.acquire_execution(self.owner.brain_id, 'foreign-runner', 1)
        try:
            stop = await self.cancel()
            self.assertEqual(stop['current']['phase'], 'stopping')
            self.assertEqual(self.current()['phase'], 'stopping')
        finally:
            workspace.release_execution(foreign_lock)

        no_dispatch = AssertionError('Recovery must not dispatch')
        with patch.object(self.service.tasks, 'start', side_effect=no_dispatch):
            recovered = await self.service.recover(
                self.owner, EXPERIMENT_ID, event_key='recover-stopping'
            )
        self.assertEqual(recovered['current']['phase'], 'cancelled')
        replay = await self.cancel()
        self.assertEqual(replay['acknowledgment'], stop['acknowledgment'])
        self.assertEqual(replay['current']['phase'], 'cancelled')

    async def test_actual_linked_reservation_is_cancelled_and_settled_before_finish(self):
        reserved = self.h.reserve()
        no_observe = AssertionError('Stop cannot observe source')
        with patch.object(self.plans.host, '_snapshot_observe', side_effect=no_observe):
            stop = await self.cancel()
        self.assertEqual(stop['current']['phase'], 'cancelled')
        trial = self.service.trials.get(self.owner, reserved['trial_id'])
        self.assertEqual(trial['status'], 'cancelled')
        with closing(self.assets.store._conn()) as connection:
            call = connection.execute(
                'SELECT c.status,c.engine_at FROM agent_calls c '
                'JOIN improvement_trial_attempts a ON a.call_id=c.id WHERE a.trial_id=?',
                (reserved['trial_id'],),
            ).fetchone()
        # The engine never started, so the reserved call is refunded.
        self.assertIsNone(call['engine_at'])
        self.assertEqual(call['status'], 'refunded')

    async def test_off_and_revoked_context_do_not_prevent_retain_base_closure(self):
        selected = self.plans.select(
            self.owner,
            EXPERIMENT_ID,
            'keep_base',
            ordinal=None,
            expected_generation=self.h.frozen['generation'],
            event_key='select-base-before-off',
        )
        self.plans.host.revoke(
            self.owner, EXPERIMENT_ID, expected_generation=1, event_key='revoke-before-closure'
        )
        self.assets.set_policy(
            self.owner,
            'off',
            expected_version=self.h.value['policy_version'],
            event_key='off-before-closure',
        )
        no_observe = AssertionError('Recovery cannot observe source')
        with patch.object(self.plans.host, '_snapshot_observe', side_effect=no_observe):
            finished = await self.service.recover(
                self.owner, EXPERIMENT_ID, event_key='finish-keep-base'
            )
        self.assertEqual(finished['current']['phase'], 'completed')
        self.assertEqual(finished['current']['generation'], selected['generation'] + 1)

    async def test_failure_after_tidy_does_not_release_capacity_and_recovery_retries(self):
        self.h.reserve()
        broken_finish = failing_event(
            self.assets._event, 'experiment_finish_stop', 'Synthetic final transaction failure'
        )
        with patch.object(self.assets, '_event', side_effect=broken_finish):
            with self.assertRaises(OSError):
                await self.cancel()
        self.assertEqual(self.current()['phase'], 'stopping')
        recovered = await self.service.recover(
            self.owner, EXPERIMENT_ID, event_key='retry-after-final-cas-failure'
        )
        self.assertEqual(recovered['current']['phase'], 'cancelled')

    async def test_repeated_http_cancellation_waits_for_actual_finish_work(self):
        self.h.reserve()
        entered = threading.Event()
        release = threading.Event()
        workspace = self.service.trials.workspace
        real_cleanup = workspace.cleanup_proven

        def cleanup_then_hold(*args):
            outcome = real_cleanup(*args)
            entered.set()
            if not release.wait(10):
                raise AssertionError('Technical cleanup was not released')
            return outcome

        with patch.object(workspace, 'cleanup_proven', side_effect=cleanup_then_hold):
            stopping = asyncio.create_task(self.cancel())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 10))
                # Two HTTP-style cancellations do not cut the finish work short.
                stopping.cancel()
                stopping.cancel()
                await asyncio.sleep(0.02)
                self.assertFalse(stopping.done())
                self.assertEqual(self.current()['phase'], 'stopping')
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await stopping
            finally:
                release.set()
                await asyncio.gather(stopping, return_exceptions=True)
        self.assertEqual(self.current()['phase'], 'cancelled')

    async def test_foreign_brain_and_stale_generation_cannot_abort(self):
        with self.assertRaises(PermissionError):
            await self.service.cancel(
                self.h.h.f.other, EXPERIMENT_ID, expected_generation=3, event_key='foreign-stop'
            )
        with self.assertRaises(IM.ConflictError):
            await self.cancel(generation=1)
        self.assertEqual(self.current()['phase'], 'probing')

    async def test_next_chooses_position_zero_without_caller_cell_selection(self):
        next_slot = self.next_slot_method()
        admitted_positions = []

        def record_position(principal, experiment_id, comparison_id, position, **kwargs):
            admitted_positions.append(position)
            raise PermissionError('Technical scheduler boundary observed')

        with patch.object(self.service.admission, 'admit', side_effect=record_position):
            with self.assertRaises(PermissionError):
                await self.request_next(next_slot, 'next-first-frozen-cell')
        self.assertEqual(admitted_positions, [0])

    async def test_next_stale_or_gapped_history_rejects_before_private_admission(self):
        next_slot = self.next_slot_method()
        admission = self.service.admission
        with patch.object(
            admission, 'admit', side_effect=AssertionError('Stale next cannot decrypt or probe')
        ):
            with self.assertRaises(IM.ConflictError):
                await self.request_next(next_slot, 'stale-next-before-preflight', generation=1)

        # A reserved but unfinished trial leaves a gap that next must not skip over.
        reserved = self.h.reserve()
        with patch.object(
            admission, 'admit', side_effect=AssertionError('Pending/gapped next cannot admit')
        ):
            with self.assertRaises(IM.ConflictError):
                await self.request_next(next_slot, 'pending-next-before-preflight')
        self.assertEqual(
            self.service.trials.get(self.owner, reserved['trial_id'])['status'], 'reserved'
        )

    async def test_next_pending_preflight_is_owned_through_http_cancellation_and_shutdown(self):
        next_slot = self.next_slot_method()
        entered = threading.Event()
        release = threading.Event()
        held_preflight = blocking_call(
            entered,
            release,
            'Technical preflight was not released',
            raise_permission('Technical unavailable candidate'),
        )

        with patch.object(self.service.admission, 'admit', side_effect=held_preflight):
            pending = asyncio.create_task(self.request_next(next_slot, 'next-owned-preflight'))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 10))
                pending.cancel()
                pending.cancel()
                shutdown = asyncio.create_task(self.service.close())
                await asyncio.sleep(0.02)
                # Neither the request nor the shutdown finishes while preflight is held.
                self.assertFalse(pending.done())
                self.assertFalse(shutdown.done())
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                await shutdown
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)

    async def test_resume_account_owner_signal_and_metadata_transition_commit_atomically(self):
        from improvement_claude import ClaudeTrialAdapter

        blocked = self.blocked()
        broken_resume = failing_event(
            self.assets._event, 'experiment_owner_resume', 'Synthetic owner resume event failure'
        )
        with (
            patch.object(ClaudeTrialAdapter, 'verify', return_value=SUPPORTED),
            patch.object(self.assets, '_event', side_effect=broken_resume),
        ):
            with self.assertRaises(OSError):
                await self.service.resume(
                    self.owner,
                    EXPERIMENT_ID,
                    expected_generation=blocked['generation'],
                    event_key='resume-atomic-owner-event',
                )
        # The failed event rolls back the phase change too.
        self.assertEqual(self.current()['phase'], 'blocked')
        self.assertEqual(self.current()['generation'], blocked['generation'])

    async def test_resume_rechecks_actual_pins_and_replays_cold_after_halt(self):
        from improvement_claude import ClaudeTrialAdapter

        blocked = self.blocked()
        resume_args = {
            'expected_generation': blocked['generation'],
            'event_key': 'owner-runtime-resume',
        }
        with patch.object(ClaudeTrialAdapter, 'verify', return_value=SUPPORTED):
            resumed = await self.service.resume(self.owner, EXPERIMENT_ID, **resume_args)
        self.assertEqual(resumed['phase'], 'probing')
        await self.cancel(generation=resumed['generation'])

        # A replay of the same resume after the stop answers from history alone.
        with (
            patch.object(
                ClaudeTrialAdapter, 'verify', side_effect=AssertionError('Replay cannot probe')
            ),
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Replay cannot decrypt')
            ),
        ):
            replay = await self.service.resume(self.owner, EXPERIMENT_ID, **resume_args)
            self.assertEqual(replay, resumed)

    async def test_halt_fence_joins_pending_next_before_releasing_capacity(self):
        entered = threading.Event()
        release = threading.Event()
        held_preflight = blocking_call(
            entered,
            release,
            'Technical admission ownership was not released',
            raise_permission('Stopped technical preflight'),
        )

        with patch.object(self.service.admission, 'admit', side_effect=held_preflight):
            pending_next = asyncio.create_task(
                self.request_next(self.service.next, 'next-preflight-before-stop')
            )
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 10))
                stopping = asyncio.create_task(self.cancel())
                await self.wait_until_stopping()
                self.assertFalse(stopping.done())
                release.set()
                with self.assertRaises(PermissionError):
                    await pending_next
                self.assertEqual((await stopping)['current']['phase'], 'cancelled')
            finally:
                release.set()
                await asyncio.gather(pending_next, return_exceptions=True)

    async def test_halt_joins_an_owned_synchronous_report_before_releasing_experiment(self):
        from improvement_comparison_results import ComparisonResults

        report_entered = threading.Event()
        release = threading.Event()
        finish_reached = threading.Event()
        real_finish = self.service._finish_stop

        def note_finish(*args):
            finish_reached.set()
            return real_finish(*args)

        held_create = blocking_call(
            report_entered,
            release,
            'Comparison report thread was not released',
            ComparisonResults.create,
        )

        with (
            patch.object(ComparisonResults, 'create', new=held_create),
            patch.object(self.service, '_finish_stop', side_effect=note_finish),
        ):
            report_request = {
                'comparison_id': self.h.comparison['id'],
                'expected_generation': self.h.frozen['generation'],
                'event_key': 'report-thread-before-experiment-stop',
            }
            report = asyncio.create_task(
                self.service.control(self.owner, EXPERIMENT_ID, 'report', report_request)
            )
            stopping = None
            try:
                self.assertTrue(await asyncio.to_thread(report_entered.wait, 10))
                stopping = asyncio.create_task(self.cancel())
                await self.wait_until_stopping()
                self.assertFalse(
                    await asyncio.to_thread(finish_reached.wait, 2),
                    'Stop reached the final cleanup/CAS before the owned report thread settled',
                )
                self.assertFalse(
                    stopping.done(),
                    'Stop released capacity before the owned report thread settled',
                )
                release.set()
                with self.assertRaises((IM.ConflictError, PermissionError)):
                    await report
                self.assertEqual((await stopping)['current']['phase'], 'cancelled')
            finally:
                release.set()
                still_running = [report] if stopping is None else [report, stopping]
                await asyncio.gather(*still_running, return_exceptions=True)


if __name__ == '__main__':
    unittest.main()
