"""HTTP controls for freezing and checking an experiment's views.

They only ever reveal metadata. Fresh evidence about the current sources is reported, never
treated as permission, and every refusal happens before the service factory is touched.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import threading
import unittest
from unittest.mock import patch

import test_improvement_view_sources as sources
import test_improvement_workflow_api as api_fixtures
from improvement_claude import ClaudeTrialAdapter

VIEW_ACTIONS = ('view-freeze', 'view-evidence')
# Fields a caller might send to vouch for itself; the controls must reject all of them.
CALLER_PROOFS = {
    'allow_unknown': True,
    'native_ready': True,
    'variant': 'candidate',
    'view_hash': 'a' * 64,
}
HIDDEN_FROM_PROJECTION = (
    'cli_path',
    'private-owner-answer',
    'protected_content',
    '"content"',
    'native_ready',
)


def _forbid_decrypt(assets, message):
    return patch.object(assets.blobs, 'read', side_effect=AssertionError(message))


class ViewApiTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    # Borrowed HTTP harness; `mount` calls back into `resolve_brain` and fills `factory_calls`.
    mount = api_fixtures.WorkflowApiTests.mount
    owner_session = api_fixtures.WorkflowApiTests.owner_session
    service_factory = api_fixtures.WorkflowApiTests.service_factory
    read_store = api_fixtures.WorkflowApiTests.read_store
    request = api_fixtures.WorkflowApiTests.request
    post = api_fixtures.WorkflowApiTests.post

    def resolve_brain(self, brain):
        self.factory_calls.append(('brain', threading.get_ident()))
        return self.owner.brain_id if brain == 'brain' else self.owner.brain_id + '-ungranted'

    async def asyncSetUp(self):
        await sources.SourceFixture.asyncSetUp(self)
        self.mount()

    def _body(self, event_key, generation=None):
        return {
            'comparison_id': self.comparison['id'],
            'expected_generation': self.generation() if generation is None else generation,
            'event_key': event_key,
        }

    def _factories_used(self):
        return [name for name, _ in self.factory_calls]

    def _experiment_path(self, suffix):
        return '/improvement-experiments/' + self.comparison['experiment_id'] + suffix

    async def test_view_routes_deny_token_before_brain_body_or_service_factory(self):
        routes = [('POST', '/improvement-experiments/invalid/' + action) for action in VIEW_ACTIONS]
        routes.append(('GET', '/improvement-experiments/invalid/views/invalid'))
        for method, path in routes:
            self.factory_calls.clear()
            response = await self.client.request(
                method,
                path + '?brain=foreign',
                content=b'invalid',
                headers={'authorization': 'Bearer synthetic-full-token'},
            )
            self.assertEqual(response.status_code, 403, (path, response.text))
            self.assertEqual(self.factory_calls, [])

    async def test_closed_view_controls_reject_caller_proofs_before_service(self):
        for action in VIEW_ACTIONS:
            self.factory_calls.clear()
            body = self._body('deny-view-caller-proof') | CALLER_PROOFS
            response = await self.post(action, **body)
            self.assertEqual(response.status_code, 400, response.text)
            self.assertNotIn('service', self._factories_used())

    async def test_actual_publication_current_projection_and_cold_history_after_revoke_and_off(
        self,
    ):
        skill_file = self.f.f.f.skill
        skill_bytes = skill_file.read_bytes()
        counts_before = self.counts()
        generation = self.generation()
        freeze_body = self._body('http-publish-exact-views', generation)

        no_native = AssertionError('View controls cannot probe/query native')
        with patch.object(ClaudeTrialAdapter, 'verify', side_effect=no_native):
            frozen = await self.post('view-freeze', **freeze_body)
            self.assertEqual(frozen.status_code, 200, frozen.text)
            self.assertEqual(frozen.json()['result']['generation'], generation + 1)
            self.assertEqual(self.counts(), (2, 2, 1, counts_before[-1]))
            evidence_body = self._body('http-check-current-views')
            evidence = await self.post('view-evidence', **evidence_body)
            self.assertEqual(evidence.status_code, 200, evidence.text)

        binding = self.service.views.read_existing(self.owner, self.comparison['id'])
        projection = evidence.json()['result']
        self.assertEqual(projection['view_binding'], binding)
        self.assertEqual(projection['evidence_scope'], 'current_view_sources_and_semantics')
        self.assertEqual(
            set(projection['observational_unknowns']), {'actual_reasoning', 'actual_input_use'}
        )
        serialized = json.dumps(projection)
        for hidden in HIDDEN_FROM_PROJECTION:
            self.assertNotIn(hidden, serialized)
        self.assertEqual(skill_file.read_bytes(), skill_bytes)

        # Withdraw the grant and switch the policy off; only history may still be read.
        self.host.revoke(
            self.owner,
            self.comparison['experiment_id'],
            expected_generation=1,
            event_key='http-revoke-view-grant',
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='http-view-policy-off'
        )
        with _forbid_decrypt(self.assets, 'Historical freeze replay cannot decrypt'):
            replayed = await self.post('view-freeze', **freeze_body)
            self.assertEqual(replayed.json(), frozen.json())
        refused = await self.post('view-evidence', **evidence_body)
        self.assertEqual(refused.status_code, 403, refused.text)
        with _forbid_decrypt(self.assets, 'Cold metadata cannot decrypt'):
            self.factory_calls.clear()
            history = await self.request(
                'GET', self._experiment_path('/views/' + self.comparison['id'])
            )
            self.assertEqual(history.status_code, 200, history.text)
            self.assertEqual(history.json()['view_binding'], binding)
            self.assertNotIn('service', self._factories_used())

    async def test_foreign_url_or_brain_cannot_freeze_a_valid_comparison(self):
        counts_before = self.counts()
        foreign_paths = (
            '/improvement-experiments/missing-experiment/view-freeze',
            self._experiment_path('/view-freeze?brain=other'),
        )
        with _forbid_decrypt(self.assets, 'Foreign scope cannot decrypt'):
            for path in foreign_paths:
                response = await self.request(
                    'POST', path, json=self._body('deny-foreign-view-scope')
                )
                self.assertEqual(response.status_code, 403, (path, response.text))
        self.assertEqual(self.counts(), counts_before)

    async def test_cancelled_http_publication_stays_owned_and_stop_waits_for_source_thread(self):
        freeze_entered = threading.Event()
        release = threading.Event()
        freeze_thread_done = threading.Event()
        real_freeze = self.service.views.freeze_comparison
        real_finish_stop = self.service._finish_stop
        generation = self.generation()

        def held_freeze(*args, **kwargs):
            freeze_entered.set()
            try:
                if not release.wait(15):
                    raise AssertionError('Test source thread was not released')
                return real_freeze(*args, **kwargs)
            finally:
                freeze_thread_done.set()

        def finish_stop_after_thread(*args, **kwargs):
            self.assertTrue(
                freeze_thread_done.is_set(),
                'Stop must join its owned view source thread before final settlement',
            )
            return real_finish_stop(*args, **kwargs)

        with (
            patch.object(self.service.views, 'freeze_comparison', side_effect=held_freeze),
            patch.object(self.service, '_finish_stop', side_effect=finish_stop_after_thread),
        ):
            freeze_body = self._body('http-owned-blocked-view-freeze', generation)
            http_task = asyncio.create_task(self.post('view-freeze', **freeze_body))
            stop_task = None
            try:
                self.assertTrue(await asyncio.to_thread(freeze_entered.wait, 5))
                http_task.cancel()
                stop_task = asyncio.create_task(
                    self.service.cancel(
                        self.owner,
                        self.comparison['experiment_id'],
                        expected_generation=generation,
                        event_key='stop-during-owned-view-freeze',
                    )
                )
                # While the source thread is held, stop must keep waiting for it.
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(stop_task), 5)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await http_task
            stopped = await stop_task
            self.assertEqual(stopped['current']['phase'], 'cancelled')
        self.assertTrue(freeze_thread_done.is_set())
        self.assertEqual(self.counts()[:3], (0, 0, 0))


if __name__ == '__main__':
    unittest.main()
