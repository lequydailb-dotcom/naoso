"""How the real FastAPI app wires in the owner trial service.

Covers the owner-session and CSRF gates in front of every improvement route, lazy creation of a
single service, and the shutdown order that closes trials before any other long-lived resource.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import test_improvement_trial_service as fixtures
from fastapi.testclient import TestClient
import improvement_trial_service as S

IMPROVEMENT_ROUTE_PREFIXES = (
    '/improvement-contexts',
    '/improvement-trials',
    '/improvement-contracts',
    '/improvement-bundles',
)
PATH_PLACEHOLDERS = (('{experiment_id}', 'exp'), ('{trial_id}', 'trial'), ('{attempt}', '1'))


def _fill_path(template):
    for placeholder, value in PATH_PLACEHOLDERS:
        template = template.replace(placeholder, value)
    return template


def _forbidden(message):
    """A side effect that fails the test if the patched factory is ever reached."""
    return AssertionError(message)


class MainTrialTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(
            hasattr(fixtures.fixtures.H, '_improvement_trial_service'),
            'Owner trial main wiring is missing',
        )
        self.service_case = fixtures.DashboardServiceTests()
        self.service_case.setUp()
        self.addCleanup(self.service_case.doCleanups)
        self.main = self.service_case.host
        # Every test starts with no service built and no shutdown in progress.
        for attribute, value in (
            ('_IMPROVEMENT_TRIAL_SERVICE', None),
            ('_IMPROVEMENT_TRIAL_SHUTTING_DOWN', False),
        ):
            self.service_case.stack.enter_context(patch.object(self.main, attribute, value))
        self.service_case.stack.enter_context(
            patch.object(self.main, '_resonance_store', return_value=self.service_case.assets.store)
        )
        self.client = TestClient(self.main.app)

    def _improvement_endpoints(self):
        endpoints = []
        for route in self.main.app.routes:
            path = getattr(route, 'path', '')
            if not path.startswith(IMPROVEMENT_ROUTE_PREFIXES):
                continue
            if getattr(route, 'name', '') == 'improvement_artifact_review':
                continue
            endpoints.append((path, sorted(route.methods)[0]))
        return endpoints

    def test_cold_get_uses_existing_metadata_without_source_or_service_factories(self):
        brain_param = {'brain': str(self.service_case.f.brain)}
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=False),
            patch.object(
                S, 'dashboard_host', side_effect=_forbidden('No source capture')
            ) as source_factory,
            patch.object(
                self.main, '_resonance_store', side_effect=_forbidden('No store initialization')
            ) as store_factory,
            patch.object(
                S, 'OwnerTrialService', side_effect=_forbidden('No service initialization')
            ) as service_factory,
        ):
            for path in ('/improvement-contexts/missing', '/improvement-trials/missing'):
                response = self.client.get(path, params=brain_param)
                self.assertIn(response.status_code, (403, 503), response.text)
                self.assertNotIn('cli_path', response.text)
            source_factory.assert_not_called()
            store_factory.assert_not_called()
            service_factory.assert_not_called()
        self.assertIsNone(self.main._IMPROVEMENT_TRIAL_SERVICE)

    def test_api_token_cannot_replace_real_owner_session_for_any_new_route(self):
        endpoints = self._improvement_endpoints()
        self.assertEqual(len(endpoints), 13)
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=True),
            patch.object(self.main.cfgmod, 'valid_session', return_value=False),
            patch.object(self.main, '_token_ok', return_value=True),
            patch.object(
                S, 'dashboard_host', side_effect=_forbidden('Denied before source factory')
            ),
        ):
            for template, method in endpoints:
                path = _fill_path(template)
                response = self.client.request(
                    method,
                    path,
                    headers={'Authorization': 'Bearer synthetic-full-token'},
                    content=b'malformed JSON',
                )
                self.assertEqual(response.status_code, 403, (path, response.text))
        self.assertIsNone(self.main._IMPROVEMENT_TRIAL_SERVICE)

    def test_existing_global_auth_and_csrf_still_precede_owner_trial_actions(self):
        with (
            patch.object(self.main.cfgmod, 'gate_active', return_value=True),
            patch.object(
                self.main.cfgmod,
                'valid_session',
                side_effect=lambda cookie: cookie == 'owner-cookie',
            ),
            patch.object(self.main, '_token_ok', return_value=False),
            patch.object(
                S, 'dashboard_host', side_effect=_forbidden('No capture on denied request')
            ),
        ):
            # No session at all: plain 401.
            self.assertEqual(self.client.get('/improvement-trials/missing').status_code, 401)
            # A valid owner cookie sent from a foreign origin: the CSRF guard answers first.
            response = self.client.post(
                '/improvement-trials',
                cookies={'naota_session': 'owner-cookie'},
                headers={'Origin': 'https://foreign.example'},
                json={'event_key': 'csrf-denied-event'},
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()['blocked'], 'web_security')
        self.assertIsNone(self.main._IMPROVEMENT_TRIAL_SERVICE)

    def test_concurrent_explicit_factory_retains_one_actual_service_without_probes(self):
        with patch.object(S, 'OwnerTrialService', wraps=S.OwnerTrialService) as constructor:
            with ThreadPoolExecutor(max_workers=3) as pool:
                services = list(
                    pool.map(lambda _: self.main._improvement_trial_service(), range(3))
                )
        self.assertTrue(all(service is services[0] for service in services))
        self.assertEqual(constructor.call_count, 1)
        self.assertIs(self.main._improvement_trial_active_service(), services[0])
        asyncio.run(self.main._shutdown_improvement_trials())
        with self.assertRaises(RuntimeError):
            self.main._improvement_trial_service()

    def test_trial_close_precedes_other_shutdown_lifetimes(self):
        shutdown_order = []

        def recorder(label):
            async def record():
                shutdown_order.append(label)

            return record

        with (
            patch.object(self.main, '_shutdown_improvement_trials', new=recorder('trials')),
            patch.object(self.main.tasks_feature, 'shutdown', new=recorder('kanban')),
            patch.object(self.main.zalo_personal_channel, 'stop'),
            patch.object(self.main.owner_channels, 'ALL', []),
            patch.object(self.main.mcp_client.pool, 'close_all', new=recorder('mcp')),
            patch.object(self.main.terminal.KHO, 'dong_het'),
        ):
            asyncio.run(self.main._shutdown_mcp_pool())
        self.assertEqual(shutdown_order[:3], ['trials', 'kanban', 'mcp'])

    def test_shutdown_does_not_block_event_loop_on_inflight_factory_lock(self):
        constructing = threading.Event()
        release = threading.Event()
        real_service = S.OwnerTrialService

        def slow_constructor(host):
            constructing.set()
            if not release.wait(6):
                raise AssertionError('Test constructor gate timed out')
            return real_service(host)

        async def scenario():
            build_task = asyncio.create_task(
                asyncio.to_thread(self.main._improvement_trial_service)
            )
            self.assertTrue(await asyncio.to_thread(constructing.wait, 5))
            # The timer is only a deadlock escape hatch. While the constructor still holds the
            # factory lock, shutdown must hand control back to the loop before the timer fires.
            escape_timer = threading.Timer(5, release.set)
            escape_timer.start()
            shutdown_task = asyncio.create_task(self.main._shutdown_improvement_trials())
            try:
                await asyncio.sleep(0)
                self.assertFalse(
                    release.is_set(), 'Shutdown blocked its event loop on the factory lock'
                )
                self.assertFalse(shutdown_task.done())
            finally:
                release.set()
                escape_timer.cancel()
                await build_task
                await shutdown_task

        with patch.object(S, 'OwnerTrialService', side_effect=slow_constructor):
            asyncio.run(scenario())

    def test_repeated_shutdown_cancellation_waits_for_actual_service_close(self):
        service = self.main._improvement_trial_service()

        async def scenario():
            close_entered = asyncio.Event()
            close_release = asyncio.Event()
            real_close = service.close

            async def delayed_close():
                close_entered.set()
                await close_release.wait()
                return await real_close()

            with patch.object(service, 'close', side_effect=delayed_close):
                shutdown_task = asyncio.create_task(self.main._shutdown_improvement_trials())
                await asyncio.wait_for(close_entered.wait(), 5)
                # Two cancellations in a row still must not cut the close short.
                for _ in range(2):
                    shutdown_task.cancel()
                    await asyncio.sleep(0)
                self.assertFalse(shutdown_task.done())
                close_release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await shutdown_task
            self.assertTrue(service._closed)
            self.assertTrue(service.tasks._closed)
            with self.assertRaises(RuntimeError):
                self.main._improvement_trial_service()

        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
