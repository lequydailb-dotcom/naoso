"""Experiment wiring in the real main app: auth gate, lazy shared services, shutdown order."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import test_improvement_trial_service as trial_service_fixture

EXPERIMENT_ROUTE_PREFIXES = (
    '/improvement-experiments',
    '/improvement-comparison-reports',
    '/improvement-operations',
)
EXPECTED_ROUTE_COUNT = 34
NEWER_ROUTES = {
    ('/improvement-experiments/{experiment_id}/view-freeze', 'POST'),
    ('/improvement-experiments/{experiment_id}/view-evidence', 'POST'),
    ('/improvement-experiments/{experiment_id}/views/{comparison_id}', 'GET'),
    ('/improvement-experiments/{experiment_id}/compose-outcomes', 'GET'),
}
ALL_ID_PLACEHOLDERS = ('{experiment_id}', '{report_id}', '{candidate_id}', '{operation_id}')
POST_ID_PLACEHOLDERS = ('{experiment_id}', '{candidate_id}', '{operation_id}')
COLD_GET_PATHS = (
    '/improvement-experiments',
    '/improvement-experiments/missing',
    '/improvement-comparison-reports/missing',
    '/improvement-experiments/missing/preparation',
    '/improvement-experiments/missing/operations',
    '/improvement-operations/missing',
    '/improvement-candidates/missing/semantic-history',
    '/improvement-experiments/missing/views/missing',
    '/improvement-experiments/missing/compose-consents',
    '/improvement-experiments/missing/compositions',
    '/improvement-experiments/missing/policy',
    '/improvement-experiments/missing/compose-outcomes',
)


def fill_placeholders(path, placeholders):
    for placeholder in placeholders:
        path = path.replace(placeholder, 'invalid')
    return path


def _forbid(target, attribute, message):
    return patch.object(target, attribute, side_effect=AssertionError(message))


class MainExperimentTests(unittest.TestCase):
    def setUp(self):
        self.main = trial_service_fixture.fixtures.H
        self.assertTrue(
            hasattr(self.main, '_improvement_experiment_service'),
            'Experiment main wiring is absent',
        )
        self.dashboard = trial_service_fixture.DashboardServiceTests()
        self.dashboard.setUp()
        self.addCleanup(self.dashboard.doCleanups)
        self.stack = self.dashboard.stack
        # Start every test with no services built and not shutting down.
        fresh_module_state = (
            ('_IMPROVEMENT_TRIAL_SERVICE', None),
            ('_IMPROVEMENT_EXPERIMENT_SERVICE', None),
            ('_IMPROVEMENT_TRIAL_SHUTTING_DOWN', False),
        )
        for attribute, value in fresh_module_state:
            self.stack.enter_context(patch.object(self.main, attribute, value))
        self.stack.enter_context(
            patch.object(self.main, '_resonance_store', return_value=self.dashboard.assets.store)
        )
        self.client = TestClient(self.main.app)

    def experiment_routes(self):
        routes = []
        for route in self.main.app.routes:
            path = getattr(route, 'path', '')
            if path.startswith(EXPERIMENT_ROUTE_PREFIXES) or path.endswith('/semantic-history'):
                routes.append((route.path, sorted(route.methods)[0]))
        return routes

    def test_all_experiment_routes_deny_token_before_factories_and_preserve_csrf(self):
        routes = self.experiment_routes()
        self.assertEqual(len(routes), EXPECTED_ROUTE_COUNT)
        self.assertTrue(NEWER_ROUTES <= set(routes))

        # A valid API token alone is refused on every route, before the store is touched.
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=True),
            patch.object(self.main.cfgmod, 'valid_session', return_value=False),
            patch.object(self.main, '_token_ok', return_value=True),
            _forbid(self.main, '_resonance_store', 'Denied before store'),
        ):
            for template, method in routes:
                path = fill_placeholders(template, ALL_ID_PLACEHOLDERS)
                response = self.client.request(
                    method,
                    path,
                    headers={'Authorization': 'Bearer synthetic-token'},
                    content=b'invalid',
                )
                self.assertEqual(response.status_code, 403, (path, response.text))

        # A real owner cookie sent from a foreign origin is blocked as cross-site.
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=True),
            patch.object(
                self.main.cfgmod,
                'valid_session',
                side_effect=lambda cookie: cookie == 'owner-cookie',
            ),
            patch.object(self.main, '_token_ok', return_value=False),
        ):
            self.assertEqual(self.client.get('/improvement-experiments').status_code, 401)
            for template, method in routes:
                if method != 'POST':
                    continue
                path = fill_placeholders(template, POST_ID_PLACEHOLDERS)
                response = self.client.post(
                    path,
                    cookies={'naota_session': 'owner-cookie'},
                    headers={'Origin': 'https://foreign.example'},
                    json={'event_key': 'csrf-denied-event'},
                )
                self.assertEqual(response.status_code, 403, path)
                self.assertEqual(response.json()['blocked'], 'web_security', path)
        self.assertIsNone(self.main._IMPROVEMENT_EXPERIMENT_SERVICE)

    def test_cold_metadata_does_not_construct_experiment_or_attempt_run_service(self):
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=False),
            _forbid(self.main, '_resonance_store', 'Cold GET cannot initialize store'),
        ):
            for path in COLD_GET_PATHS:
                response = self.client.get(path, params={'brain': str(self.dashboard.f.brain)})
                self.assertIn(response.status_code, (200, 403, 503), response.text)
                self.assertNotIn('cli_path', response.text)
        self.assertIsNone(self.main._IMPROVEMENT_EXPERIMENT_SERVICE)
        self.assertIsNone(self.main._IMPROVEMENT_TRIAL_SERVICE)

    def test_registered_compose_revoke_uses_existing_writer_after_cold_scope(self):
        import improvement_store as IM
        import test_improvement_compose_permissions as permissions

        consent = permissions.ComposePermissionTests()
        consent.setUp()
        self.addCleanup(consent.doCleanups)
        consent.saved = consent.authorize()
        consent.assets.set_policy(
            consent.owner, 'off', expected_version=0, event_key='main-off-before-compose-revoke'
        )
        cold_reads = []
        writer_opens = []

        def read_existing(path, blobs):
            cold_reads.append(path)
            return IM.read_existing(consent.store.path, consent.assets.blobs)

        def open_writer():
            writer_opens.append(True)
            return consent.store

        experiment_route = '/improvement-experiments/' + consent.saved['experiment_id']
        brain = {'brain': consent.owner.brain_id}
        revoke_body = {
            'authorization_id': consent.saved['authorization_id'],
            'expected_generation': 1,
            'event_key': 'actual-main-compose-revoke',
        }
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=False),
            patch.object(self.main, '_read_improvement_existing', side_effect=read_existing),
            patch.object(self.main, '_resonance_store', side_effect=open_writer),
            _forbid(self.main, '_improvement_experiment_service', 'Cold cannot construct service'),
            _forbid(self.main, '_improvement_trial_service', 'Cold cannot construct trial service'),
            patch.object(self.main, 'RevisionBlobs', return_value=consent.assets.blobs),
            _forbid(consent.assets.blobs, 'read', 'Revoke cannot decrypt'),
        ):
            client = TestClient(self.main.app, base_url='http://127.0.0.1')
            self.addCleanup(client.close)
            outcomes = client.get(experiment_route + '/compose-outcomes', params=brain)
            self.assertEqual(outcomes.status_code, 200, outcomes.text)
            self.assertEqual(outcomes.json()['outcomes'], [])
            self.assertEqual(writer_opens, [])

            wrong_experiment = client.post(
                '/improvement-experiments/foreign-experiment/compose-revoke',
                params=brain,
                json=revoke_body,
            )
            self.assertEqual(wrong_experiment.status_code, 403, wrong_experiment.text)
            self.assertEqual(writer_opens, [])

            revoked = client.post(
                experiment_route + '/compose-revoke', params=brain, json=revoke_body
            )
            self.assertEqual(revoked.status_code, 200, revoked.text)
            self.assertEqual(revoked.json()['result']['status'], 'revoked')
        # Read cold first, then opened the writer exactly once for the real revoke.
        self.assertTrue(cold_reads)
        self.assertEqual(len(writer_opens), 1)
        self.assertIsNone(self.main._IMPROVEMENT_EXPERIMENT_SERVICE)
        self.assertIsNone(self.main._IMPROVEMENT_TRIAL_SERVICE)

    def test_shutdown_drains_experiment_before_shared_attempt_run_service_and_fences_factories(
        self,
    ):
        service = self.main._improvement_experiment_service()
        # One shared trial service and one shared operation task pool behind everything.
        self.assertIs(service.trial_service, self.main._improvement_trial_service())
        self.assertIs(service.tasks, self.main._improvement_trial_service().tasks)
        self.assertIs(service.execution.trial_service, service.trial_service)
        self.assertIs(service.execution.workspace.brain_barrier, service.trials.workspace)
        self.assertIs(service.proposals.tasks, service.operation_tasks)
        self.assertIs(service.semantic.tasks, service.operation_tasks)
        self.assertIs(service.composer.tasks, service.operation_tasks)
        self.assertIs(service.composer.execution, service.execution)

        close_order = []
        real_experiment_close = service.close
        real_trial_close = service.trial_service.close

        async def close_experiments():
            close_order.append('experiments')
            return await real_experiment_close()

        async def close_trials():
            close_order.append('trials')
            return await real_trial_close()

        with (
            patch.object(service, 'close', side_effect=close_experiments),
            patch.object(service.trial_service, 'close', side_effect=close_trials),
        ):
            asyncio.run(self.main._shutdown_improvement_trials())
        self.assertEqual(close_order, ['experiments', 'trials'])
        self.assertTrue(service._closed)
        self.assertTrue(service.proposals._closed)
        self.assertTrue(service.semantic._closed)
        self.assertTrue(service.composer._closed)
        self.assertTrue(service.operation_tasks._closed)
        # After shutdown the factory refuses to build a new service.
        with self.assertRaises(RuntimeError):
            self.main._improvement_experiment_service()


if __name__ == '__main__':
    unittest.main()
