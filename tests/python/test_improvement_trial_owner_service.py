"""Owner trial service lifetimes around a genuinely admitted SQLite trial.

The native preflight probe and the worker are both stand-ins, but admission, reservation and the
agent-call ledger are the real stores. Each test pauses one step on a thread gate to prove the
service never loses, duplicates or silently drops a trial that admission already committed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

import test_improvement_trial_associations as fixtures
import improvement_store as IM
import improvement_trial_service as S

SUPPORTED_PROBE = {'supported': True, 'capability_hash': 'c' * 64}
SHUTDOWN_INCOMPLETE = 'trial_shutdown_incomplete'


def _hold_until(release, gate_name):
    """Block the calling thread on `release`; a gate left shut for 5 s fails the test loudly."""
    if not release.wait(5):
        raise AssertionError(f'Test {gate_name} gate timed out')


class OwnerSvcTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertTrue(
            hasattr(S, 'OwnerTrialService'), 'Process-owned owner trial service is missing'
        )
        self.association_case = fixtures.AssociationTests()
        self.association_case.setUp()
        self.addCleanup(self.association_case.doCleanups)
        association = self.association_case.create()
        self.owner = self.association_case.owner
        self.assets = self.association_case.f.assets
        target_revision = self.association_case.f.target['revision_id']
        bundle = self.assets.create_bundle(
            self.owner, [target_revision], event_key='owner-service-bundle'
        )
        self.service = S.OwnerTrialService(self.association_case.host)
        self.start_payload = {
            'event_key': 'owner-service-start',
            'experiment_id': 'association-experiment',
            'contract_id': self.association_case.saved['contract_id'],
            'case_set_id': association['case_set_id'],
            'case_id': 'case-0',
            'base_bundle_id': bundle['bundle_id'],
            'candidate_bundle_id': bundle['bundle_id'],
            'variant': 'baseline',
            'repeat': 1,
            'timeout_seconds': 300,
            'expected_context_generation': 1,
        }
        self.probe = patch(
            'improvement_claude.ClaudeTrialAdapter.verify', return_value=SUPPORTED_PROBE
        ).start()
        self.addCleanup(patch.stopall)

        # The fake worker claims the trial like the real runner would, then parks.
        self.worker_claimed = asyncio.Event()
        self.worker_release = asyncio.Event()
        self.thread_release = threading.Event()

        async def claim_and_park(principal, trial_id, *, on_claimed):
            current = await asyncio.to_thread(self.service.trials.get, principal, trial_id)
            claimed = await asyncio.to_thread(
                self.service.trials.claim,
                principal,
                trial_id,
                expected_generation=current['generation'],
            )
            on_claimed(claimed)
            self.worker_claimed.set()
            await self.worker_release.wait()

        self.worker_run = patch.object(
            self.service.tasks.runner, 'run', side_effect=claim_and_park
        ).start()

    async def asyncTearDown(self):
        if hasattr(self, 'thread_release'):
            self.thread_release.set()
        if hasattr(self, 'service'):
            if getattr(self, 'expect_failed_close', False):
                with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
                    await self.service.close()
            else:
                await self.service.close()

    async def _await_gate(self, entered):
        self.assertTrue(
            await asyncio.to_thread(entered.wait, 5), 'Synthetic preflight did not enter'
        )

    def _pause_preflight(self):
        """Make the native probe stop inside its thread until `thread_release` opens."""
        entered = threading.Event()

        def paused_probe():
            entered.set()
            _hold_until(self.thread_release, 'preflight')
            return SUPPORTED_PROBE

        self.probe.side_effect = paused_probe
        return entered

    def _start_in_background(self, payload=None):
        return asyncio.create_task(self.service.start(self.owner, payload or self.start_payload))

    async def _wait_for_worker(self):
        await asyncio.wait_for(self.worker_claimed.wait(), 5)

    def _agent_calls(self):
        with closing(self.assets.store._conn()) as conn:
            return [dict(row) for row in conn.execute('SELECT * FROM agent_calls')]

    def _first_call_status(self):
        return self._agent_calls()[0]['status']

    async def test_concurrent_same_event_joins_one_preflight_and_one_actual_trial(self):
        entered = self._pause_preflight()
        first = self._start_in_background()
        await self._await_gate(entered)
        duplicate = self._start_in_background(dict(self.start_payload))
        await asyncio.sleep(0)
        self.thread_release.set()
        first_result, duplicate_result = await asyncio.gather(first, duplicate)
        self.assertEqual(first_result['trial_id'], duplicate_result['trial_id'])
        self.assertEqual(self.probe.call_count, 1)
        await self._wait_for_worker()
        self.assertEqual(self.worker_run.call_count, 1)
        self.assertEqual(len(self._agent_calls()), 1)

    async def test_conflicting_inflight_payload_is_rejected_before_another_probe(self):
        entered = self._pause_preflight()
        first = self._start_in_background()
        await self._await_gate(entered)
        with self.assertRaises(IM.ConflictError):
            await self.service.start(self.owner, {**self.start_payload, 'repeat': 2})
        self.assertEqual(self.probe.call_count, 1)
        self.thread_release.set()
        await first

    async def test_repeated_http_cancellation_retains_the_committed_request(self):
        entered = self._pause_preflight()
        request_task = self._start_in_background()
        await self._await_gate(entered)
        request_task.cancel()
        await asyncio.sleep(0)
        request_task.cancel()
        self.thread_release.set()
        with self.assertRaises(asyncio.CancelledError):
            await request_task
        await self._wait_for_worker()
        self.assertEqual(len(self._agent_calls()), 1)
        self.assertEqual(self.worker_run.call_count, 1)

    async def test_shutdown_waits_for_preflight_then_refunds_without_dispatch(self):
        entered = self._pause_preflight()
        request_task = self._start_in_background()
        await self._await_gate(entered)
        close_task = asyncio.create_task(self.service.close())
        await asyncio.sleep(0)
        self.assertFalse(close_task.done())
        self.thread_release.set()
        result = await request_task
        await close_task
        self.assertEqual(result['status'], 'not_run')
        self.assertEqual(self._first_call_status(), 'refunded')
        self.assertIsNone(self._agent_calls()[0]['engine_at'])
        self.worker_run.assert_not_called()
        with self.assertRaises(RuntimeError):
            await self.service.start(self.owner, self.start_payload)

    async def test_handoff_failure_refunds_the_already_admitted_unclaimed_trial(self):
        handoff_error = RuntimeError('synthetic handoff failure')
        with patch.object(self.service.tasks, 'start', side_effect=handoff_error):
            with self.assertRaises(RuntimeError):
                await self.service.start(self.owner, self.start_payload)
        self.assertEqual(len(self._agent_calls()), 1)
        self.assertEqual(self._first_call_status(), 'refunded')
        self.worker_run.assert_not_called()

    async def test_explicit_cancel_commits_then_stops_owned_worker(self):
        started = await self.service.start(self.owner, self.start_payload)
        await self._wait_for_worker()
        trial_id = started['trial_id']
        generation = self.service.trials.get(self.owner, trial_id)['generation']
        cancelled = await self.service.cancel(
            self.owner,
            trial_id,
            expected_generation=generation,
            event_key='owner-service-cancel',
        )
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(self._first_call_status(), 'refunded')
        self.assertFalse(self.service.tasks._tasks)

    async def test_historical_replay_does_not_probe_or_resume_closed_execution(self):
        started = await self.service.start(self.owner, self.start_payload)
        await self._wait_for_worker()
        await self.service.close()
        # A brand new service over the same storage must answer the replay from the record alone.
        restarted = S.OwnerTrialService(self.association_case.host)
        try:
            with (
                patch.object(
                    restarted.tasks.runner, 'run', side_effect=AssertionError('No resume')
                ),
                patch(
                    'improvement_claude.ClaudeTrialAdapter.verify',
                    side_effect=AssertionError('No native probe'),
                ),
            ):
                replayed = await restarted.start(self.owner, self.start_payload)
            self.assertEqual(replayed['trial_id'], started['trial_id'])
            self.assertEqual(replayed['status'], 'not_run')
            self.assertEqual(len(self._agent_calls()), 1)
        finally:
            await restarted.close()

    async def test_close_after_pre_handoff_read_begins_does_not_dispatch_new_worker(self):
        entered = threading.Event()
        real_get = self.service.trials.get

        def get_paused_once(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                _hold_until(self.thread_release, 'handoff')
            return real_get(*args, **kwargs)

        with patch.object(self.service.trials, 'get', side_effect=get_paused_once):
            request_task = self._start_in_background()
            await self._await_gate(entered)
            close_task = asyncio.create_task(self.service.close())
            await asyncio.sleep(0)
            self.thread_release.set()
            result = await request_task
            await close_task
        self.assertEqual(result['status'], 'not_run')
        self.worker_run.assert_not_called()
        self.assertEqual(self._first_call_status(), 'refunded')

    async def test_repeated_internal_cancellation_cannot_interrupt_unclaimed_cleanup(self):
        admitted = threading.Event()
        cleanup_read = threading.Event()
        admit_release = threading.Event()
        self.addCleanup(admit_release.set)
        real_admit = self.service.admission.admit
        real_get = self.service.trials.get

        def admit_then_pause(*args):
            result = real_admit(*args)
            admitted.set()
            _hold_until(admit_release, 'admission')
            return result

        def get_paused_once(*args, **kwargs):
            if not cleanup_read.is_set():
                cleanup_read.set()
                _hold_until(self.thread_release, 'cleanup')
            return real_get(*args, **kwargs)

        with (
            patch.object(self.service.admission, 'admit', side_effect=admit_then_pause),
            patch.object(self.service.trials, 'get', side_effect=get_paused_once),
        ):
            request_task = self._start_in_background()
            await self._await_gate(admitted)
            # Cancel the service's own operation task, once during admission and once in cleanup.
            operation_task = next(iter(self.service._operations.values()))[1]
            operation_task.cancel()
            admit_release.set()
            await self._await_gate(cleanup_read)
            operation_task.cancel()
            self.thread_release.set()
            with self.assertRaises(asyncio.CancelledError):
                await request_task
        self.assertEqual(self._first_call_status(), 'refunded')
        self.worker_run.assert_not_called()
        await self.service.close()

    async def test_shutdown_during_task_reservation_refunds_without_dispatch(self):
        entered = threading.Event()
        real_reserve = self.service.trials.reserve

        def paused_reserve(*args, **kwargs):
            entered.set()
            _hold_until(self.thread_release, 'dispatcher reservation')
            return real_reserve(*args, **kwargs)

        with patch.object(self.service.trials, 'reserve', side_effect=paused_reserve):
            request_task = self._start_in_background()
            await self._await_gate(entered)
            dispatcher_closing = asyncio.Event()
            real_tasks_close = self.service.tasks.close

            async def observed_tasks_close():
                dispatcher_closing.set()
                return await real_tasks_close()

            with patch.object(self.service.tasks, 'close', side_effect=observed_tasks_close):
                close_task = asyncio.create_task(self.service.close())
                await asyncio.wait_for(dispatcher_closing.wait(), 5)
                self.thread_release.set()
                result = await request_task
                await close_task
        self.assertEqual(result['status'], 'not_run')
        self.worker_run.assert_not_called()
        self.assertEqual(self._first_call_status(), 'refunded')

    async def test_real_cleanup_storage_failure_remains_visible_after_operation_removal(self):
        handoff_error = OSError('synthetic handoff failure')
        storage_error = OSError('synthetic storage failure')
        with (
            patch.object(self.service.tasks, 'start', side_effect=handoff_error),
            patch.object(self.service.trials, 'reject_unclaimed', side_effect=storage_error),
        ):
            with self.assertRaises(OSError):
                await self.service.start(self.owner, self.start_payload)
        await asyncio.sleep(0)
        self.assertFalse(self.service._operations)
        self.assertEqual(self._first_call_status(), 'reserved')
        self.assertIsNone(self._agent_calls()[0]['engine_at'])
        # The refund never landed, so every close, now and later, must keep saying so.
        self.expect_failed_close = True
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
                await self.service.close()


if __name__ == '__main__':
    unittest.main()
