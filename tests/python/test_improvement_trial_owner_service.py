"""How OwnerTrialService handles a trial that SQLite admission has really committed.

The native preflight probe and the worker are fakes; admission, reservation and the agent-call
ledger are the real stores. Each case parks one step behind a thread gate and then checks that
the service neither loses, doubles nor quietly drops a trial once admission has accepted it.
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
VERIFY = 'improvement_claude.ClaudeTrialAdapter.verify'


class Gate:
    """A pause point. A wrapped call sets `entered`, then blocks until `release` is set.

    A gate that is still shut after five seconds raises, so a stuck test fails instead of hanging.
    """

    def __init__(self, release, name):
        self.entered = threading.Event()
        self.release = release
        self.name = name

    def hold(self):
        if not self.release.wait(5):
            raise AssertionError(f'Test {self.name} gate timed out')

    def before(self, call, *, once=False):
        """Pause ahead of `call`; with `once`, only the first call pauses."""

        def paused(*args, **kwargs):
            if not (once and self.entered.is_set()):
                self.entered.set()
                self.hold()
            return call(*args, **kwargs)

        return paused

    def after(self, call):
        """Let `call` finish, then pause before handing its result back."""

        def paused(*args, **kwargs):
            outcome = call(*args, **kwargs)
            self.entered.set()
            self.hold()
            return outcome

        return paused


class OwnerTrialServiceLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertTrue(
            hasattr(S, 'OwnerTrialService'), 'Process-owned owner trial service is missing'
        )
        donor = fixtures.AssociationTests()
        donor.setUp()
        self.addCleanup(donor.doCleanups)
        self.donor = donor
        association = donor.create()
        self.owner = donor.owner
        self.assets = donor.f.assets
        bundle_id = self.assets.create_bundle(
            self.owner, [donor.f.target['revision_id']], event_key='owner-service-bundle'
        )['bundle_id']
        self.service = S.OwnerTrialService(donor.host)
        self.start_payload = dict(
            event_key='owner-service-start',
            experiment_id='association-experiment',
            contract_id=donor.saved['contract_id'],
            case_set_id=association['case_set_id'],
            case_id='case-0',
            base_bundle_id=bundle_id,
            candidate_bundle_id=bundle_id,
            variant='baseline',
            repeat=1,
            timeout_seconds=300,
            expected_context_generation=1,
        )
        self.addCleanup(patch.stopall)
        self.probe = patch(VERIFY, return_value=SUPPORTED_PROBE).start()

        # The fake worker claims its trial the way the real runner does, then sits and waits.
        self.worker_claimed = asyncio.Event()
        self.worker_release = asyncio.Event()
        self.thread_release = threading.Event()
        self.worker_run = patch.object(
            self.service.tasks.runner, 'run', side_effect=self.claim_and_wait
        ).start()

    async def claim_and_wait(self, principal, trial_id, *, on_claimed):
        trials = self.service.trials
        row = await asyncio.to_thread(trials.get, principal, trial_id)
        claimed = await asyncio.to_thread(
            trials.claim, principal, trial_id, expected_generation=row['generation']
        )
        on_claimed(claimed)
        self.worker_claimed.set()
        await self.worker_release.wait()

    async def asyncTearDown(self):
        if hasattr(self, 'thread_release'):
            self.thread_release.set()
        if not hasattr(self, 'service'):
            return
        if not getattr(self, 'expect_failed_close', False):
            await self.service.close()
            return
        with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
            await self.service.close()

    # helpers

    def gate(self, name, release=None):
        return Gate(self.thread_release if release is None else release, name)

    async def wait_inside(self, gate):
        reached = await asyncio.to_thread(gate.entered.wait, 5)
        self.assertTrue(reached, 'Synthetic preflight did not enter')

    def pause_preflight(self):
        """Make the native probe stop in its thread until `thread_release` is set."""
        gate = self.gate('preflight')
        self.probe.side_effect = gate.before(lambda: SUPPORTED_PROBE)
        return gate

    def start_later(self, payload=None):
        return asyncio.create_task(self.service.start(self.owner, payload or self.start_payload))

    async def start_now(self, payload=None):
        return await self.service.start(self.owner, payload or self.start_payload)

    async def worker_has_claimed(self):
        await asyncio.wait_for(self.worker_claimed.wait(), 5)

    def ledger(self):
        with closing(self.assets.store._conn()) as connection:
            return [dict(row) for row in connection.execute('SELECT * FROM agent_calls')]

    def first_call_status(self):
        return self.ledger()[0]['status']

    def assert_refunded_never_dispatched(self, outcome):
        self.assertEqual(outcome['status'], 'not_run')
        self.worker_run.assert_not_called()
        self.assertEqual(self.first_call_status(), 'refunded')

    # concurrent and cancelled requests

    async def test_same_event_twice_shares_one_probe_and_one_trial(self):
        gate = self.pause_preflight()
        original = self.start_later()
        await self.wait_inside(gate)
        twin = self.start_later(dict(self.start_payload))
        await asyncio.sleep(0)
        self.thread_release.set()
        original_view, twin_view = await asyncio.gather(original, twin)
        self.assertEqual(original_view['trial_id'], twin_view['trial_id'])
        self.assertEqual(self.probe.call_count, 1)
        await self.worker_has_claimed()
        self.assertEqual(self.worker_run.call_count, 1)
        self.assertEqual(len(self.ledger()), 1)

    async def test_conflicting_payload_in_flight_is_refused_without_a_second_probe(self):
        gate = self.pause_preflight()
        original = self.start_later()
        await self.wait_inside(gate)
        with self.assertRaises(IM.ConflictError):
            await self.start_now({**self.start_payload, 'repeat': 2})
        self.assertEqual(self.probe.call_count, 1)
        self.thread_release.set()
        await original

    async def test_cancelling_the_http_request_twice_keeps_the_committed_trial(self):
        gate = self.pause_preflight()
        request = self.start_later()
        await self.wait_inside(gate)
        # Two cancels with a loop turn between them; the committed work must still go ahead.
        request.cancel()
        await asyncio.sleep(0)
        request.cancel()
        self.thread_release.set()
        with self.assertRaises(asyncio.CancelledError):
            await request
        await self.worker_has_claimed()
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.worker_run.call_count, 1)

    async def test_internal_cancel_during_admission_and_cleanup_still_refunds(self):
        admit_release = threading.Event()
        self.addCleanup(admit_release.set)
        admission_gate = self.gate('admission', admit_release)
        cleanup_gate = self.gate('cleanup')
        service = self.service
        admit = patch.object(
            service.admission, 'admit', side_effect=admission_gate.after(service.admission.admit)
        )
        read = patch.object(
            service.trials, 'get', side_effect=cleanup_gate.before(service.trials.get, once=True)
        )
        with admit, read:
            request = self.start_later()
            await self.wait_inside(admission_gate)
            # Cancel the service's own task twice: once inside admission, once inside cleanup.
            operation = next(iter(service._operations.values()))[1]
            operation.cancel()
            admit_release.set()
            await self.wait_inside(cleanup_gate)
            operation.cancel()
            self.thread_release.set()
            with self.assertRaises(asyncio.CancelledError):
                await request
        self.assertEqual(self.first_call_status(), 'refunded')
        self.worker_run.assert_not_called()
        await service.close()

    # shutting down around a request

    async def test_close_waits_out_the_preflight_then_refunds(self):
        gate = self.pause_preflight()
        request = self.start_later()
        await self.wait_inside(gate)
        closing_down = asyncio.create_task(self.service.close())
        await asyncio.sleep(0)
        self.assertFalse(closing_down.done())
        self.thread_release.set()
        outcome = await request
        await closing_down
        self.assertEqual(outcome['status'], 'not_run')
        self.assertEqual(self.first_call_status(), 'refunded')
        self.assertIsNone(self.ledger()[0]['engine_at'])
        self.worker_run.assert_not_called()
        with self.assertRaises(RuntimeError):
            await self.start_now()

    async def test_close_after_the_handoff_read_began_dispatches_nothing(self):
        gate = self.gate('handoff')
        trials = self.service.trials
        with patch.object(trials, 'get', side_effect=gate.before(trials.get, once=True)):
            request = self.start_later()
            await self.wait_inside(gate)
            closing_down = asyncio.create_task(self.service.close())
            await asyncio.sleep(0)
            self.thread_release.set()
            outcome = await request
            await closing_down
        self.assert_refunded_never_dispatched(outcome)

    async def test_close_while_the_dispatcher_reserves_refunds(self):
        gate = self.gate('dispatcher reservation')
        trials = self.service.trials
        with patch.object(trials, 'reserve', side_effect=gate.before(trials.reserve)):
            request = self.start_later()
            await self.wait_inside(gate)
            dispatcher_closing = asyncio.Event()
            genuine_close = self.service.tasks.close

            async def note_then_close():
                dispatcher_closing.set()
                return await genuine_close()

            with patch.object(self.service.tasks, 'close', side_effect=note_then_close):
                closing_down = asyncio.create_task(self.service.close())
                await asyncio.wait_for(dispatcher_closing.wait(), 5)
                self.thread_release.set()
                outcome = await request
                await closing_down
        self.assert_refunded_never_dispatched(outcome)

    # handoff failures and explicit cancel

    async def test_failed_handoff_refunds_the_admitted_but_unclaimed_trial(self):
        broken_start = patch.object(
            self.service.tasks, 'start', side_effect=RuntimeError('synthetic handoff failure')
        )
        with broken_start, self.assertRaises(RuntimeError):
            await self.start_now()
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.first_call_status(), 'refunded')
        self.worker_run.assert_not_called()

    async def test_refund_that_cannot_be_stored_keeps_close_failing(self):
        broken_start = patch.object(
            self.service.tasks, 'start', side_effect=OSError('synthetic handoff failure')
        )
        broken_reject = patch.object(
            self.service.trials,
            'reject_unclaimed',
            side_effect=OSError('synthetic storage failure'),
        )
        with broken_start, broken_reject, self.assertRaises(OSError):
            await self.start_now()
        await asyncio.sleep(0)
        self.assertFalse(self.service._operations)
        self.assertEqual(self.first_call_status(), 'reserved')
        self.assertIsNone(self.ledger()[0]['engine_at'])
        # The refund was never written, so every close from now on has to report it.
        self.expect_failed_close = True
        for _attempt in range(2):
            with self.assertRaisesRegex(RuntimeError, SHUTDOWN_INCOMPLETE):
                await self.service.close()

    async def test_explicit_cancel_is_committed_before_the_worker_stops(self):
        trial_id = (await self.start_now())['trial_id']
        await self.worker_has_claimed()
        generation = self.service.trials.get(self.owner, trial_id)['generation']
        cancelled = await self.service.cancel(
            self.owner, trial_id, expected_generation=generation, event_key='owner-service-cancel'
        )
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(self.first_call_status(), 'refunded')
        self.assertFalse(self.service.tasks._tasks)

    async def test_replay_on_a_fresh_service_neither_probes_nor_resumes(self):
        started = await self.start_now()
        await self.worker_has_claimed()
        await self.service.close()
        # A new service over the same storage has to answer the replay from the stored row only.
        successor = S.OwnerTrialService(self.donor.host)
        no_resume = patch.object(
            successor.tasks.runner, 'run', side_effect=AssertionError('No resume')
        )
        no_probe = patch(VERIFY, side_effect=AssertionError('No native probe'))
        try:
            with no_resume, no_probe:
                replayed = await successor.start(self.owner, self.start_payload)
            self.assertEqual(replayed['trial_id'], started['trial_id'])
            self.assertEqual(replayed['status'], 'not_run')
            self.assertEqual(len(self.ledger()), 1)
        finally:
            await successor.close()


if __name__ == '__main__':
    unittest.main()
