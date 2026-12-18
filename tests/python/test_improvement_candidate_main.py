"""Candidate routes inside the real app: owner and CSRF gates, plus lazy start and shutdown."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import test_improvement_trial_service as scaffolds
import improvement_candidate_api as API

# Endpoint names of the nine candidate routes main.py registers.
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
PATH_PARAMETERS = ('{candidate_id}', '{authority_id}', '{trial_id}', '{experiment_id}')


def concrete_path(template):
    """Fill every path parameter with a value no real record has."""
    for parameter in PATH_PARAMETERS:
        template = template.replace(parameter, 'invalid')
    return template


class MainCandidateTests(unittest.TestCase):
    def setUp(self):
        self.main = scaffolds.fixtures.H
        self.assertTrue(
            hasattr(self.main, '_improvement_candidate_operations'),
            'Candidate main wiring is missing',
        )
        self.f = scaffolds.DashboardServiceTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.stack = self.f.stack
        # Start every test with no operations owner and not shutting down.
        self.stack.enter_context(patch.object(self.main, '_IMPROVEMENT_CANDIDATE_OPERATIONS', None))
        self.stack.enter_context(
            patch.object(self.main, '_IMPROVEMENT_CANDIDATE_SHUTTING_DOWN', False)
        )
        self.client = TestClient(self.main.app)

    def routes(self):
        return [
            (route.path, sorted(route.methods)[0])
            for route in self.main.app.routes
            if getattr(route, 'name', '') in CANDIDATE_ROUTE_NAMES
        ]

    def assert_owner_never_built(self):
        self.assertIsNone(self.main._IMPROVEMENT_CANDIDATE_OPERATIONS)

    def test_api_token_is_rejected_prior_all_nine_route_dependencies(self):
        routes = self.routes()
        self.assertEqual(len(routes), 9)
        # A valid API token but no browser session: refused before any dependency is touched.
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
                reply = self.client.request(
                    method,
                    path,
                    headers={'Authorization': 'Bearer synthetic-full-token'},
                    content=b'invalid',
                )
                self.assertEqual(reply.status_code, 403, (path, reply.text))
        self.assert_owner_never_built()

    def test_actual_global_auth_and_csrf_protect_candidate_mutations(self):
        def only_owner_cookie(cookie):
            return cookie == 'owner-cookie'

        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=True),
            patch.object(self.main.cfgmod, 'valid_session', side_effect=only_owner_cookie),
            patch.object(self.main, '_token_ok', return_value=False),
        ):
            self.assertEqual(self.client.get('/improvement-candidates').status_code, 401)
            post_paths = [path for path, method in self.routes() if method == 'POST']
            for path in post_paths:
                # The owner's cookie, but sent from a foreign origin.
                reply = self.client.post(
                    path,
                    cookies={'naota_session': 'owner-cookie'},
                    headers={'Origin': 'https://foreign.example'},
                    json={},
                )
                self.assertEqual(reply.status_code, 403, (path, reply.text))
                self.assertEqual(reply.json()['blocked'], 'web_security')
        self.assert_owner_never_built()

    def test_cold_reads_do_not_initialize_store_operations_or_trial_engine(self):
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
            for path in ('/improvement-candidates', '/improvement-candidate-contexts'):
                reply = self.client.get(path, params={'brain': str(self.f.f.brain)})
                self.assertIn(reply.status_code, (403, 400, 503))
        self.assert_owner_never_built()

    def test_shutdown_retains_pending_work_and_closes_prior_trial_lifetimes(self):
        async def shutdown_waits_for_close():
            get_owner = self.main._improvement_candidate_operations
            owner = await asyncio.to_thread(get_owner)
            self.assertIs(owner, await asyncio.to_thread(get_owner))
            close_started = asyncio.Event()
            release_close = asyncio.Event()
            real_close = owner.close

            async def slow_close():
                close_started.set()
                await release_close.wait()
                await real_close()

            with patch.object(owner, 'close', side_effect=slow_close):
                shutdown = asyncio.create_task(self.main._shutdown_improvement_candidates())
                await asyncio.wait_for(close_started.wait(), 5)
                # Cancelling twice must not abandon the close that is still running.
                for _ in range(2):
                    shutdown.cancel()
                    await asyncio.sleep(0)
                self.assertFalse(shutdown.done())
                release_close.set()
                with self.assertRaises(asyncio.CancelledError):
                    await shutdown
            self.assertTrue(owner._closed)
            with self.assertRaises(RuntimeError):
                self.main._improvement_candidate_operations()

        asyncio.run(shutdown_waits_for_close())

        shutdown_order = []

        def recorder(label):
            async def record():
                shutdown_order.append(label)

            return record

        with (
            patch.object(self.main, '_shutdown_improvement_candidates', new=recorder('candidates')),
            patch.object(self.main, '_shutdown_improvement_trials', new=recorder('trials')),
            patch.object(self.main.tasks_feature, 'shutdown', new=recorder('other')),
            patch.object(self.main.zalo_personal_channel, 'stop'),
            patch.object(self.main.owner_channels, 'ALL', []),
            patch.object(self.main.mcp_client.pool, 'close_all', new=recorder('other')),
            patch.object(self.main.terminal.KHO, 'dong_het'),
        ):
            asyncio.run(self.main._shutdown_mcp_pool())
        self.assertEqual(shutdown_order[:3], ['candidates', 'trials', 'other'])


if __name__ == '__main__':
    unittest.main()
