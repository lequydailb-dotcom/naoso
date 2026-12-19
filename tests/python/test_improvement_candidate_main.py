"""Candidate routes inside the real app: owner and CSRF gates, plus lazy shutdown wiring."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import test_improvement_trial_service as fixtures
import improvement_candidate_api as API

CANDIDATE_ROUTE_NAMES = {
    'improvement_candidate_contexts',
    'improvement_candidates',
    'improvement_edit_region',
    'improvement_candidate_stage',
    'improvement_candidate_review',
    'improvement_candidate_authorize',
    'improvement_candidate_authority_revoke',
    'improvement_artifact_review',
    'improvement_candidate_baseline_review',
}
PATH_PLACEHOLDERS = ('{candidate_id}', '{authority_id}', '{trial_id}', '{experiment_id}')


def concrete_path(template):
    """Fill every path parameter with a value no real record has."""
    for placeholder in PATH_PLACEHOLDERS:
        template = template.replace(placeholder, 'invalid')
    return template


class CandidateRoutesInMainTests(unittest.TestCase):
    def setUp(self):
        self.main = fixtures.fixtures.H
        self.assertTrue(
            hasattr(self.main, '_improvement_candidate_operations'),
            'Candidate main wiring is missing',
        )
        self.case = fixtures.DashboardServiceTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        stack = self.case.stack
        stack.enter_context(patch.object(self.main, '_IMPROVEMENT_CANDIDATE_OPERATIONS', None))
        stack.enter_context(patch.object(self.main, '_IMPROVEMENT_CANDIDATE_SHUTTING_DOWN', False))
        self.client = TestClient(self.main.app)

    def candidate_routes(self):
        return [
            (route.path, sorted(route.methods)[0])
            for route in self.main.app.routes
            if getattr(route, 'name', '') in CANDIDATE_ROUTE_NAMES
        ]

    def assert_operations_untouched(self):
        self.assertIsNone(self.main._IMPROVEMENT_CANDIDATE_OPERATIONS)

    def test_bearer_token_is_refused_before_any_of_the_nine_routes_resolves(self):
        routes = self.candidate_routes()
        self.assertEqual(len(routes), 9)
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=True),
            patch.object(self.main.cfgmod, 'valid_session', return_value=False),
            patch.object(self.main, '_token_ok', return_value=True),
            patch.object(
                API, 'SkillCandidates', side_effect=AssertionError('Denied before source')
            ),
            patch.object(
                self.main, '_resonance_store', side_effect=AssertionError('Denied before store')
            ),
        ):
            for template, method in routes:
                path = concrete_path(template)
                response = self.client.request(
                    method,
                    path,
                    headers={'Authorization': 'Bearer synthetic-full-token'},
                    content=b'invalid',
                )
                self.assertEqual(response.status_code, 403, (path, response.text))
        self.assert_operations_untouched()

    def test_login_and_csrf_guards_cover_every_candidate_write(self):
        def owner_cookie_only(cookie):
            return cookie == 'owner-cookie'

        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=True),
            patch.object(self.main.cfgmod, 'valid_session', side_effect=owner_cookie_only),
            patch.object(self.main, '_token_ok', return_value=False),
        ):
            self.assertEqual(self.client.get('/improvement-candidates').status_code, 401)
            post_paths = [path for path, method in self.candidate_routes() if method == 'POST']
            for path in post_paths:
                response = self.client.post(
                    path,
                    cookies={'naota_session': 'owner-cookie'},
                    headers={'Origin': 'https://foreign.example'},
                    json={},
                )
                self.assertEqual(response.status_code, 403, (path, response.text))
                self.assertEqual(response.json()['blocked'], 'web_security')
        self.assert_operations_untouched()

    def test_cold_reads_build_no_store_operations_or_trial_engine(self):
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=False),
            patch.object(
                self.main, '_resonance_store', side_effect=AssertionError('No store initialization')
            ),
            patch.object(
                API,
                'CandidateOperations',
                side_effect=AssertionError('No operation owner initialization'),
            ),
            patch.object(
                self.main.improvement_trial_service,
                'dashboard_host',
                side_effect=AssertionError('No engine capture'),
            ),
        ):
            brain = str(self.case.f.brain)
            for path in ('/improvement-candidates', '/improvement-candidate-contexts'):
                response = self.client.get(path, params={'brain': brain})
                self.assertIn(response.status_code, (403, 400, 503))
        self.assert_operations_untouched()

    def test_shutdown_finishes_pending_close_and_runs_before_trials(self):
        build_operations = self.main._improvement_candidate_operations

        async def cancel_during_close():
            owner = await asyncio.to_thread(build_operations)
            self.assertIs(owner, await asyncio.to_thread(build_operations))
            close_started = asyncio.Event()
            allow_close = asyncio.Event()
            real_close = owner.close

            async def slow_close():
                close_started.set()
                await allow_close.wait()
                await real_close()

            with patch.object(owner, 'close', side_effect=slow_close):
                shutdown = asyncio.create_task(self.main._shutdown_improvement_candidates())
                await asyncio.wait_for(close_started.wait(), 5)
                for _ in range(2):
                    shutdown.cancel()
                    await asyncio.sleep(0)
                self.assertFalse(shutdown.done())
                allow_close.set()
                with self.assertRaises(asyncio.CancelledError):
                    await shutdown
            self.assertTrue(owner._closed)
            with self.assertRaises(RuntimeError):
                self.main._improvement_candidate_operations()

        asyncio.run(cancel_during_close())

        order = []

        def recorder(label):
            async def record():
                order.append(label)

            return record

        main = self.main
        unrelated = recorder('other')
        with (
            patch.object(main, '_shutdown_improvement_candidates', new=recorder('candidates')),
            patch.object(main, '_shutdown_improvement_trials', new=recorder('trials')),
            patch.object(main.tasks_feature, 'shutdown', new=unrelated),
            patch.object(main.zalo_personal_channel, 'stop'),
            patch.object(main.owner_channels, 'ALL', []),
            patch.object(main.mcp_client.pool, 'close_all', new=unrelated),
            patch.object(main.terminal.KHO, 'dong_het'),
        ):
            asyncio.run(main._shutdown_mcp_pool())
        self.assertEqual(order[:3], ['candidates', 'trials', 'other'])


if __name__ == '__main__':
    unittest.main()
