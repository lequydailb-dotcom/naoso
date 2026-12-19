"""Admitting the next owned cell through the real brain barrier, Trials and CallLedger.

Other suites borrow ``ViewNextTests.owned_service`` and ``ViewNextTests.admit``, so both
stay self-contained and only lean on ``SourceFixture`` plus module-level helpers.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import threading
import unittest
from contextlib import closing
from unittest.mock import patch, AsyncMock

import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_experiment_service import ExperimentService
from improvement_trial_service import OwnerTrialService
import test_improvement_view_sources as sources

DEFAULT_ADMISSION_KEY = 'view-next-owner-admission'
ATTEMPT_CALL_SQL = (
    'SELECT c.* FROM agent_calls c JOIN improvement_trial_attempts a ON a.call_id=c.id '
    'WHERE a.trial_id=? AND a.brain_id=?'
)


def native_supported():
    """Patch the native preflight so it reports a supported engine."""
    capability = {'supported': True, 'capability_hash': 'c' * 64}
    return patch.object(ClaudeTrialAdapter, 'verify', return_value=capability)


def native_forbidden(reason):
    """Patch the native preflight so reaching it fails the test loudly."""
    return patch.object(ClaudeTrialAdapter, 'verify', side_effect=AssertionError(reason))


def blob_reads_forbidden(fixture, reason):
    """Any attempt to decrypt an asset blob fails the test with ``reason``."""
    return patch.object(fixture.assets.blobs, 'read', side_effect=AssertionError(reason))


def gated_verify(preflight_started, preflight_may_finish, timeout_reason):
    """A preflight that signals ``preflight_started`` and then blocks until ``preflight_may_finish`` is set."""

    def verify(_adapter):
        preflight_started.set()
        released = preflight_may_finish.wait(10)
        if not released:
            raise AssertionError(timeout_reason)
        return {'supported': True, 'capability_hash': 'c' * 64}

    return verify


class ViewNextTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def owned_service(self):
        metadata = self.freeze(self.views_service())
        trial_owner = OwnerTrialService(self.host)
        self.addAsyncCleanup(trial_owner.close)
        experiments = ExperimentService(self.f.plans, trial_owner)
        self.addAsyncCleanup(experiments.close)
        return experiments, metadata

    def admit(self, service, key=DEFAULT_ADMISSION_KEY, generation=None):
        if generation is None:
            generation = self.generation()
        return service.view_admission.admit_next(
            self.owner,
            self.comparison['experiment_id'],
            self.comparison['id'],
            expected_generation=generation,
            event_key=key,
        )

    def request_next(self, experiments, event_key):
        return experiments.next(
            self.owner,
            self.comparison['experiment_id'],
            self.comparison['id'],
            expected_generation=self.generation(),
            event_key=event_key,
        )

    def experiment_phase(self):
        return self.f.plans.records.get(self.owner, self.comparison['experiment_id'])['phase']

    def revoke_experiment(self, event_key):
        self.host.revoke(
            self.owner,
            self.comparison['experiment_id'],
            expected_generation=1,
            event_key=event_key,
        )

    async def test_first_admission_reserves_one_v4_cell_call_in_the_shared_ledger(self):
        experiments, metadata = self.owned_service()
        ledger_before = self.counts()[-1]
        with native_supported():
            reservation = self.admit(experiments)
        lineage = reservation.request['lineage']
        self.assertEqual(reservation.request['version'], 4)
        self.assertEqual(lineage['cell_position'], 0)
        self.assertEqual(reservation.request['view']['binding_hash'], metadata['binding_hash'])
        self.assertEqual(self.counts()[-1], ledger_before + 1)
        with closing(self.assets.store._conn()) as connection:
            reserved_call = connection.execute(
                ATTEMPT_CALL_SQL, (reservation.trial_id, self.owner.brain_id)
            ).fetchone()
        self.assertEqual(reserved_call['purpose'], 'improve_probe')
        self.assertIsNone(reserved_call['engine_at'])

    async def test_second_admission_while_pending_is_refused_before_decrypt_or_probe(self):
        experiments, _ = self.owned_service()
        with native_supported():
            self.admit(experiments)
        snapshot = self.counts()
        with (
            blob_reads_forbidden(self, 'Pending cell cannot decrypt'),
            native_forbidden('Pending cell cannot probe'),
            self.assertRaisesRegex(IM.ConflictError, 'pending|busy'),
        ):
            self.admit(experiments, key='view-next-deny-second-pending')
        self.assertEqual(self.counts(), snapshot)

    async def test_held_brain_barrier_refuses_admission_but_same_key_replay_reads_cold(self):
        experiments, _ = self.owned_service()
        frozen_generation = self.generation()
        barrier = experiments.trials.workspace.acquire_brain_execution(self.owner.brain_id)
        self.assertIsNotNone(barrier)
        try:
            with (
                blob_reads_forbidden(self, 'Busy admission cannot decrypt'),
                self.assertRaisesRegex(IM.ConflictError, 'busy'),
            ):
                self.admit(experiments, key='view-next-before-foreign-release')
        finally:
            barrier.close()

        with native_supported():
            reservation = self.admit(experiments, generation=frozen_generation)
        # Revoke the experiment and switch the policy off: a replay of the same key must
        # still answer from durable state, touching neither blobs nor the engine.
        self.revoke_experiment('view-next-replay-revoke')
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='view-next-replay-off'
        )
        barrier = experiments.trials.workspace.acquire_brain_execution(self.owner.brain_id)
        self.assertIsNotNone(barrier)
        try:
            with (
                blob_reads_forbidden(self, 'Replay cannot decrypt'),
                native_forbidden('Replay cannot probe'),
            ):
                self.assertEqual(self.admit(experiments, generation=frozen_generation), reservation)
        finally:
            barrier.close()

    async def test_parallel_admissions_with_different_keys_reserve_only_one_cell(self):
        experiments, _ = self.owned_service()
        snapshot = self.counts()
        preflight_started = threading.Event()
        preflight_may_finish = threading.Event()
        verify = gated_verify(
            preflight_started, preflight_may_finish, 'Native preflight was not released'
        )

        with patch.object(ClaudeTrialAdapter, 'verify', verify):
            winner = asyncio.create_task(asyncio.to_thread(self.admit, experiments))
            try:
                self.assertTrue(await asyncio.to_thread(preflight_started.wait, 10))
                with self.assertRaisesRegex(IM.ConflictError, 'busy|pending'):
                    await asyncio.to_thread(
                        self.admit, experiments, key='view-next-concurrent-other-key'
                    )
            finally:
                preflight_may_finish.set()
            reservation = await asyncio.wait_for(winner, 15)
        self.assertEqual(reservation.request['lineage']['cell_position'], 0)
        self.assertEqual(self.counts()[-1], snapshot[-1] + 1)

    async def test_revoking_mid_preflight_leaves_the_ledger_untouched(self):
        experiments, _ = self.owned_service()
        snapshot = self.counts()

        def revoke_then_report_supported(_adapter):
            self.revoke_experiment('view-next-during-preflight-revoke')
            return {'supported': True, 'capability_hash': 'c' * 64}

        with (
            patch.object(ClaudeTrialAdapter, 'verify', revoke_then_report_supported),
            self.assertRaises((PermissionError, IM.ConflictError)),
        ):
            self.admit(experiments)
        self.assertEqual(self.counts(), snapshot)

    async def test_service_next_passes_the_stored_v4_request_to_the_task_dispatcher(self):
        experiments, metadata = self.owned_service()
        # Running the engine belongs to Task4. Here we only intercept the hand-off so the
        # real durable admission is observed without inventing a Trial or a Call.
        task_start = AsyncMock(return_value=None)
        with native_supported(), patch.object(experiments.tasks, 'start', task_start):
            outcome = await self.request_next(experiments, 'view-next-service-real-handoff')
        task_start.assert_awaited_once()
        handed_request = task_start.call_args.args[1]
        self.assertEqual(handed_request['version'], 4)
        self.assertEqual(handed_request['view']['binding_hash'], metadata['binding_hash'])
        self.assertEqual(outcome['effective_view'], handed_request['view'])
        stored_trial = experiments.trials.get(self.owner, outcome['trial_id'])
        self.assertEqual(stored_trial['request'], handed_request)

    async def test_cancelled_http_call_keeps_preflight_owned_until_stop_finishes(self):
        experiments, _ = self.owned_service()
        snapshot = self.counts()
        preflight_started = threading.Event()
        preflight_may_finish = threading.Event()
        verify = gated_verify(
            preflight_started, preflight_may_finish, 'Owned preflight was not released'
        )

        with patch.object(ClaudeTrialAdapter, 'verify', verify):
            http_call = asyncio.create_task(
                self.request_next(experiments, 'view-next-http-cancel-during-preflight')
            )
            try:
                self.assertTrue(await asyncio.to_thread(preflight_started.wait, 10))
                http_call.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await http_call
                stop = asyncio.create_task(
                    experiments.cancel(
                        self.owner,
                        self.comparison['experiment_id'],
                        expected_generation=self.generation(),
                        event_key='view-next-stop-cancelled-http',
                    )
                )
                # Poll briefly until the stop request has moved the experiment into stopping.
                for _ in range(200):
                    if self.experiment_phase() == 'stopping':
                        break
                    await asyncio.sleep(0.005)
                self.assertEqual(self.experiment_phase(), 'stopping')
                self.assertFalse(stop.done())
            finally:
                preflight_may_finish.set()
            settled = await asyncio.wait_for(stop, 15)
        self.assertEqual(settled['current']['phase'], 'cancelled')
        self.assertEqual(self.counts(), snapshot)


if __name__ == '__main__':
    unittest.main()
