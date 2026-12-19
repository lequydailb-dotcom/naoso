"""Rebuilding the experiment service on a retained host.

A rebuilt service may swap in a fresh view resolver only when every earlier lifetime that bound
the old one is fully and successfully closed. Anything less keeps the old resolver bound.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import unittest
from unittest.mock import patch

import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_experiment_service import ExperimentService
from improvement_trial_service import OwnerTrialService
from improvement_views import EffectiveViews
import test_improvement_view_next as next_fixtures
import test_improvement_view_sources as sources

SUPPORTED_PROBE = {'supported': True, 'capability_hash': 'c' * 64}


def _supported_native_probe():
    return patch.object(ClaudeTrialAdapter, 'verify', return_value=SUPPORTED_PROBE)


class ViewLifespanTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    owned_service = next_fixtures.ViewNextTests.owned_service
    admit = next_fixtures.ViewNextTests.admit

    def _rebuild_service(self):
        trial_service = OwnerTrialService(self.host)
        self.addAsyncCleanup(trial_service.close)
        experiments = ExperimentService(self.f.plans, trial_service)
        self.addAsyncCleanup(experiments.close)
        return experiments

    async def _fully_closed_previous(self):
        previous, metadata = self.owned_service()
        await previous.close()
        await previous.trial_service.close()
        return previous, metadata

    def _admit_with_probe(self, experiments, event_key):
        with _supported_native_probe():
            return self.admit(experiments, key=event_key)

    def _assert_old_resolver_still_bound(self, previous):
        self.assertIs(self.host._views, previous.views)
        self.assertIs(self.f.plans.admission.trials._views, previous.views)
        fresh_views = EffectiveViews(self.f.plans, previous.semantic)
        with self.assertRaisesRegex(IM.ConflictError, 'already_bound'):
            self.host.bind_views(fresh_views)
        with self.assertRaisesRegex(IM.ConflictError, 'already_bound'):
            self.f.plans.admission.trials.bind_views(fresh_views)

    async def test_rebuilt_owner_can_use_frozen_views_after_both_prior_lifetimes_close(self):
        previous, metadata = await self._fully_closed_previous()
        rebuilt = self._rebuild_service()
        admitted = self._admit_with_probe(rebuilt, 'view-lifetime-rebuilt-current-admission')
        self.assertEqual(admitted.request['view']['binding_hash'], metadata['binding_hash'])
        self.assertIsNot(rebuilt.views, previous.views)
        self.assertIs(rebuilt.views.semantic, rebuilt.semantic)
        self.assertIs(rebuilt.trials._views, rebuilt.views)
        self.assertIs(self.host._views, rebuilt.views)

    async def test_closed_role_with_live_owner_cannot_replace_its_bound_resolver(self):
        previous, metadata = self.owned_service()
        await previous.close()
        self.assertFalse(previous.trial_service._closed)
        counts_before = self.counts()
        with (
            patch.object(
                self.assets.blobs,
                'read',
                side_effect=AssertionError('Busy construction cannot decrypt'),
            ),
            patch.object(
                ClaudeTrialAdapter,
                'verify',
                side_effect=AssertionError('Busy construction cannot probe'),
            ),
            self.assertRaisesRegex(IM.ConflictError, 'view_lifetime_unavailable'),
        ):
            self._rebuild_service()
        # The refused rebuild left no trace behind.
        self.assertEqual(self.counts(), counts_before)
        self._assert_old_resolver_still_bound(previous)

        # Once the owner closes too, the rebuild goes through.
        await previous.trial_service.close()
        rebuilt = self._rebuild_service()
        admitted = self._admit_with_probe(rebuilt, 'view-lifetime-admit-after-explicit-refusal')
        self.assertEqual(admitted.request['view']['binding_hash'], metadata['binding_hash'])
        self.assertIs(rebuilt.views.semantic, rebuilt.semantic)

    async def test_missing_pending_cancelled_or_failed_owner_close_never_allows_rebinding(self):
        previous, _ = await self._fully_closed_previous()
        owner_service = previous.trial_service
        successful_close = owner_service._closing
        loop = asyncio.get_running_loop()
        pending_close = loop.create_future()
        cancelled_close = loop.create_future()
        cancelled_close.cancel()
        failed_close = loop.create_future()
        failed_close.set_exception(
            RuntimeError('Synthetic incomplete cleanup; never a successful close')
        )
        try:
            # Pretend the owner's close is in each unfinished or unsuccessful state in turn.
            for close_state in (None, pending_close, cancelled_close, failed_close):
                with self.subTest(closing=close_state):
                    owner_service._closing = close_state
                    with self.assertRaisesRegex(IM.ConflictError, 'view_lifetime_unavailable'):
                        self._rebuild_service()
                    self._assert_old_resolver_still_bound(previous)
        finally:
            owner_service._closing = successful_close
            pending_close.cancel()
            failed_close.exception()

    async def test_live_semantic_remains_usable_when_only_original_owner_is_closed(self):
        previous, metadata = self.owned_service()
        await previous.trial_service.close()
        self.assertFalse(previous.semantic._closed)
        rebuilt = self._rebuild_service()
        # The semantic service is still alive, so the rebuild reuses its resolver.
        self.assertIs(rebuilt.views, previous.views)
        admitted = self._admit_with_probe(rebuilt, 'view-lifetime-live-semantic-new-owner')
        self.assertEqual(admitted.request['view']['binding_hash'], metadata['binding_hash'])


if __name__ == '__main__':
    unittest.main()
