"""Owned next admission above the real brain barrier, Trials and CallLedger."""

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


class ViewNextTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def owned_service(self):
        meta_info = self.freeze(self.views_service())
        owner_svc = OwnerTrialService(self.host)
        self.addAsyncCleanup(owner_svc.close)
        svc = ExperimentService(self.f.plans, owner_svc)
        self.addAsyncCleanup(svc.close)
        return svc, meta_info

    def admit(self, service, key='view-next-owner-admission', generation=None):
        return service.view_admission.admit_next(
            self.owner,
            self.comparison['experiment_id'],
            self.comparison['id'],
            expected_generation=self.generation() if generation is None else generation,
            event_key=key,
        )

    async def test_next_derives_actual_v4_cell_and_reserves_once_in_existing_ledger(self):
        svc, meta_info = self.owned_service()
        prior = self.counts()[-1]
        with patch.object(
            ClaudeTrialAdapter,
            'verify',
            return_value={'supported': True, 'capability_hash': 'c' * 64},
        ):
            accepted = self.admit(svc)
        self.assertEqual(accepted.request['version'], 4)
        self.assertEqual(accepted.request['lineage']['cell_position'], 0)
        self.assertEqual(accepted.request['view']['binding_hash'], meta_info['binding_hash'])
        self.assertEqual(self.counts()[-1], prior + 1)
        with closing(self.assets.store._conn()) as conn:
            invocation = conn.execute(
                'SELECT c.* FROM agent_calls c JOIN improvement_trial_attempts a ON a.call_id=c.id '
                'WHERE a.trial_id=? AND a.brain_id=?',
                (accepted.trial_id, self.owner.brain_id),
            ).fetchone()
        self.assertEqual(invocation['purpose'], 'improve_probe')
        self.assertIsNone(invocation['engine_at'])

    async def test_pending_next_denies_before_plaintext_or_native_preflight(self):
        svc, _ = self.owned_service()
        with patch.object(
            ClaudeTrialAdapter,
            'verify',
            return_value={'supported': True, 'capability_hash': 'c' * 64},
        ):
            self.admit(svc)
        tallies = self.counts()
        with (
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Pending cell cannot decrypt')
            ),
            patch.object(
                ClaudeTrialAdapter,
                'verify',
                side_effect=AssertionError('Pending cell cannot probe'),
            ),
            self.assertRaisesRegex(IM.ConflictError, 'pending|busy'),
        ):
            self.admit(svc, key='view-next-deny-second-pending')
        self.assertEqual(self.counts(), tallies)

    async def test_foreign_brain_barrier_denies_before_plaintext_but_exact_replay_is_cold(self):
        svc, _ = self.owned_service()
        epoch = self.generation()
        handle = svc.trials.workspace.acquire_brain_execution(self.owner.brain_id)
        self.assertIsNotNone(handle)
        try:
            with (
                patch.object(
                    self.assets.blobs,
                    'read',
                    side_effect=AssertionError('Busy admission cannot decrypt'),
                ),
                self.assertRaisesRegex(IM.ConflictError, 'busy'),
            ):
                self.admit(svc, key='view-next-before-foreign-release')
        finally:
            handle.close()
        with patch.object(
            ClaudeTrialAdapter,
            'verify',
            return_value={'supported': True, 'capability_hash': 'c' * 64},
        ):
            accepted = self.admit(svc, generation=epoch)
        self.host.revoke(
            self.owner,
            self.comparison['experiment_id'],
            expected_generation=1,
            event_key='view-next-replay-revoke',
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='view-next-replay-off'
        )
        handle = svc.trials.workspace.acquire_brain_execution(self.owner.brain_id)
        self.assertIsNotNone(handle)
        try:
            with (
                patch.object(
                    self.assets.blobs, 'read', side_effect=AssertionError('Replay cannot decrypt')
                ),
                patch.object(
                    ClaudeTrialAdapter, 'verify', side_effect=AssertionError('Replay cannot probe')
                ),
            ):
                self.assertEqual(self.admit(svc, generation=epoch), accepted)
        finally:
            handle.close()

    async def test_two_concurrent_owner_keys_cannot_reserve_two_immutable_cells(self):
        svc, _ = self.owned_service()
        tallies = self.counts()
        joined, release = threading.Event(), threading.Event()

        def slow_confirm(_bridge):
            joined.set()
            if not release.wait(10):
                raise AssertionError('Native preflight was not released')
            return {'supported': True, 'capability_hash': 'c' * 64}

        with patch.object(ClaudeTrialAdapter, 'verify', slow_confirm):
            leading = asyncio.create_task(asyncio.to_thread(self.admit, svc))
            try:
                self.assertTrue(await asyncio.to_thread(joined.wait, 10))
                with self.assertRaisesRegex(IM.ConflictError, 'busy|pending'):
                    await asyncio.to_thread(self.admit, svc, key='view-next-concurrent-other-key')
            finally:
                release.set()
            accepted = await asyncio.wait_for(leading, 15)
        self.assertEqual(accepted.request['lineage']['cell_position'], 0)
        self.assertEqual(self.counts()[-1], tallies[-1] + 1)

    async def test_revocation_during_native_preflight_cannot_commit_any_new_call(self):
        svc, _ = self.owned_service()
        tallies = self.counts()

        def withdraw(_adapter):
            self.host.revoke(
                self.owner,
                self.comparison['experiment_id'],
                expected_generation=1,
                event_key='view-next-during-preflight-revoke',
            )
            return {'supported': True, 'capability_hash': 'c' * 64}

        with (
            patch.object(ClaudeTrialAdapter, 'verify', withdraw),
            self.assertRaises((PermissionError, IM.ConflictError)),
        ):
            self.admit(svc)
        self.assertEqual(self.counts(), tallies)

    async def test_owner_service_hands_exact_real_v4_reservation_to_existing_task_dispatcher(self):
        svc, meta_info = self.owned_service()
        # Native execution is the job of Task4. This synthetic handoff only spies on the real durable
        # admission and never invents a Trial or Call.
        route = AsyncMock(return_value=None)
        with (
            patch.object(
                ClaudeTrialAdapter,
                'verify',
                return_value={'supported': True, 'capability_hash': 'c' * 64},
            ),
            patch.object(svc.tasks, 'start', route),
        ):
            outcome = await svc.next(
                self.owner,
                self.comparison['experiment_id'],
                self.comparison['id'],
                expected_generation=self.generation(),
                event_key='view-next-service-real-handoff',
            )
        route.assert_awaited_once()
        req = route.call_args.args[1]
        self.assertEqual(req['version'], 4)
        self.assertEqual(req['view']['binding_hash'], meta_info['binding_hash'])
        self.assertEqual(outcome['effective_view'], req['view'])
        self.assertEqual(svc.trials.get(self.owner, outcome['trial_id'])['request'], req)

    async def test_cancelled_http_preflight_remains_owned_until_stop_settles(self):
        svc, _ = self.owned_service()
        tallies = self.counts()
        joined, release = threading.Event(), threading.Event()

        def slow_confirm(_bridge):
            joined.set()
            if not release.wait(10):
                raise AssertionError('Owned preflight was not released')
            return {'supported': True, 'capability_hash': 'c' * 64}

        with patch.object(ClaudeTrialAdapter, 'verify', slow_confirm):
            req = asyncio.create_task(
                svc.next(
                    self.owner,
                    self.comparison['experiment_id'],
                    self.comparison['id'],
                    expected_generation=self.generation(),
                    event_key='view-next-http-cancel-during-preflight',
                )
            )
            try:
                self.assertTrue(await asyncio.to_thread(joined.wait, 10))
                req.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await req
                halted = asyncio.create_task(
                    svc.cancel(
                        self.owner,
                        self.comparison['experiment_id'],
                        expected_generation=self.generation(),
                        event_key='view-next-stop-cancelled-http',
                    )
                )
                for _ in range(200):
                    if (
                        self.f.plans.records.get(self.owner, self.comparison['experiment_id'])[
                            'phase'
                        ]
                        == 'stopping'
                    ):
                        break
                    await asyncio.sleep(0.005)
                self.assertEqual(
                    self.f.plans.records.get(self.owner, self.comparison['experiment_id'])['phase'],
                    'stopping',
                )
                self.assertFalse(halted.done())
            finally:
                release.set()
            outcome = await asyncio.wait_for(halted, 15)
        self.assertEqual(outcome['current']['phase'], 'cancelled')
        self.assertEqual(self.counts(), tallies)


if __name__ == '__main__':
    unittest.main()
