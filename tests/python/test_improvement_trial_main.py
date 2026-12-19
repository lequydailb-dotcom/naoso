"""The owner trial service as the real FastAPI app wires it in.

Three things are checked here: every improvement route sits behind the owner session and CSRF
gates, the app builds exactly one service and only when asked, and on shutdown trials are closed
first, before the other long-lived resources go away.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import contextlib
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import improvement_trial_service as S
import test_improvement_trial_service as fixtures
from fastapi.testclient import TestClient

GUARDED_PREFIXES = (
    '/improvement-contexts',
    '/improvement-trials',
    '/improvement-contracts',
    '/improvement-bundles',
)
# Values substituted into route templates so every endpoint can actually be requested.
SAMPLE_PATH_VALUES = {'{experiment_id}': 'exp', '{trial_id}': 'trial', '{attempt}': '1'}
EXPECTED_GUARDED_ENDPOINTS = 13


def concrete_path(template):
    for marker, sample in SAMPLE_PATH_VALUES.items():
        template = template.replace(marker, sample)
    return template


def must_not_run(target, name, why):
    """Patch `target.name` so that reaching it fails the test with `why`."""
    return patch.object(target, name, side_effect=AssertionError(why))


class MainTrialTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(
            hasattr(fixtures.fixtures.H, '_improvement_trial_service'),
            'Owner trial main wiring is missing',
        )
        service_case = fixtures.DashboardServiceTests()
        service_case.setUp()
        self.addCleanup(service_case.doCleanups)
        self.service_case = service_case
        self.main = service_case.host
        enter = service_case.stack.enter_context
        # Start every test from a clean slate: no service yet, no shutdown under way.
        enter(patch.object(self.main, '_IMPROVEMENT_TRIAL_SERVICE', None))
        enter(patch.object(self.main, '_IMPROVEMENT_TRIAL_SHUTTING_DOWN', False))
        enter(patch.object(self.main, '_resonance_store', return_value=service_case.assets.store))
        self.client = TestClient(self.main.app)

    @contextlib.contextmanager
    def _within(self, *managers):
        """Hold every one of `managers` open for the body of a single `with`."""
        with contextlib.ExitStack() as stack:
            for manager in managers:
                stack.enter_context(manager)
            yield

    def _auth_gate(self, session_check, token_ok):
        return (
            patch.object(self.main.cfgmod, 'gate_active', return_value=True),
            patch.object(self.main.cfgmod, 'valid_session', **session_check),
            patch.object(self.main, '_token_ok', return_value=token_ok),
        )

    def _guarded_endpoints(self):
        """(path template, first method) for each improvement route except the artifact review."""
        found = []
        for route in self.main.app.routes:
            template = getattr(route, 'path', '')
            reviewed_elsewhere = getattr(route, 'name', '') == 'improvement_artifact_review'
            if template.startswith(GUARDED_PREFIXES) and not reviewed_elsewhere:
                found.append((template, sorted(route.methods)[0]))
        return found

    def _assert_no_service_built(self):
        self.assertIsNone(self.main._IMPROVEMENT_TRIAL_SERVICE)

    # -- gates in front of the routes -------------------------------------------------------

    def test_open_gate_read_uses_stored_metadata_and_builds_nothing(self):
        query = {'brain': str(self.service_case.f.brain)}
        source_factory = must_not_run(S, 'dashboard_host', 'No source capture')
        store_factory = must_not_run(self.main, '_resonance_store', 'No store initialization')
        service_factory = must_not_run(S, 'OwnerTrialService', 'No service initialization')
        with patch.object(self.main.cfgmod, 'gate_active', return_value=False):
            with source_factory as sources, store_factory as stores, service_factory as services:
                for path in ('/improvement-contexts/missing', '/improvement-trials/missing'):
                    reply = self.client.get(path, params=query)
                    self.assertIn(reply.status_code, (403, 503), reply.text)
                    self.assertNotIn('cli_path', reply.text)
                sources.assert_not_called()
                stores.assert_not_called()
                services.assert_not_called()
        self._assert_no_service_built()

    def test_bearer_token_alone_is_refused_on_every_guarded_route(self):
        endpoints = self._guarded_endpoints()
        self.assertEqual(len(endpoints), EXPECTED_GUARDED_ENDPOINTS)
        gate = self._auth_gate({'return_value': False}, token_ok=True)
        no_capture = must_not_run(S, 'dashboard_host', 'Denied before source factory')
        token_header = {'Authorization': 'Bearer synthetic-full-token'}
        with self._within(*gate, no_capture):
            for template, method in endpoints:
                path = concrete_path(template)
                reply = self.client.request(
                    method, path, headers=token_header, content=b'malformed JSON'
                )
                self.assertEqual(reply.status_code, 403, (path, reply.text))
        self._assert_no_service_built()

    def test_login_and_csrf_checks_answer_before_any_trial_action(self):
        owner_cookie_only = {'side_effect': lambda cookie: cookie == 'owner-cookie'}
        gate = self._auth_gate(owner_cookie_only, token_ok=False)
        no_capture = must_not_run(S, 'dashboard_host', 'No capture on denied request')
        with self._within(*gate, no_capture):
            # Without any session the app replies 401.
            self.assertEqual(self.client.get('/improvement-trials/missing').status_code, 401)
            # The owner's cookie from another site is stopped by the CSRF guard.
            reply = self.client.post(
                '/improvement-trials',
                cookies={'naota_session': 'owner-cookie'},
                headers={'Origin': 'https://foreign.example'},
                json={'event_key': 'csrf-denied-event'},
            )
            self.assertEqual(reply.status_code, 403)
            self.assertEqual(reply.json()['blocked'], 'web_security')
        self._assert_no_service_built()

    # -- building and shutting down the single service --------------------------------------

    def test_parallel_requests_share_one_service_until_shutdown(self):
        build = self.main._improvement_trial_service
        with patch.object(S, 'OwnerTrialService', wraps=S.OwnerTrialService) as constructor:
            with ThreadPoolExecutor(max_workers=3) as pool:
                built = list(pool.map(lambda _: build(), range(3)))
        first = built[0]
        self.assertTrue(all(each is first for each in built))
        self.assertEqual(constructor.call_count, 1)
        self.assertIs(self.main._improvement_trial_active_service(), first)
        asyncio.run(self.main._shutdown_improvement_trials())
        with self.assertRaises(RuntimeError):
            build()

    def test_trials_close_before_kanban_and_mcp(self):
        closed = []

        def noting(label):
            async def note():
                closed.append(label)

            return note

        shutdown_patches = (
            patch.object(self.main, '_shutdown_improvement_trials', new=noting('trials')),
            patch.object(self.main.tasks_feature, 'shutdown', new=noting('kanban')),
            patch.object(self.main.zalo_personal_channel, 'stop'),
            patch.object(self.main.owner_channels, 'ALL', []),
            patch.object(self.main.mcp_client.pool, 'close_all', new=noting('mcp')),
            patch.object(self.main.terminal.KHO, 'dong_het'),
        )
        with self._within(*shutdown_patches):
            asyncio.run(self.main._shutdown_mcp_pool())
        self.assertEqual(closed[:3], ['trials', 'kanban', 'mcp'])

    def test_shutdown_yields_to_the_loop_while_a_build_holds_the_lock(self):
        building = threading.Event()
        unblock = threading.Event()
        genuine_class = S.OwnerTrialService

        def stalled_build(host):
            building.set()
            if not unblock.wait(6):
                raise AssertionError('Test constructor gate timed out')
            return genuine_class(host)

        async def run_case():
            builder = asyncio.create_task(asyncio.to_thread(self.main._improvement_trial_service))
            self.assertTrue(await asyncio.to_thread(building.wait, 5))
            # The timer only exists so a real deadlock cannot hang the suite. With the build
            # still holding the lock, shutdown has to give the loop back before it fires.
            safety_timer = threading.Timer(5, unblock.set)
            safety_timer.start()
            closer = asyncio.create_task(self.main._shutdown_improvement_trials())
            try:
                await asyncio.sleep(0)
                self.assertFalse(
                    unblock.is_set(), 'Shutdown blocked its event loop on the factory lock'
                )
                self.assertFalse(closer.done())
            finally:
                unblock.set()
                safety_timer.cancel()
                await builder
                await closer

        with patch.object(S, 'OwnerTrialService', side_effect=stalled_build):
            asyncio.run(run_case())

    def test_cancelling_shutdown_twice_still_waits_for_the_close(self):
        live = self.main._improvement_trial_service()

        async def run_case():
            closing = asyncio.Event()
            may_finish = asyncio.Event()
            genuine_close = live.close

            async def held_close():
                closing.set()
                await may_finish.wait()
                return await genuine_close()

            with patch.object(live, 'close', side_effect=held_close):
                closer = asyncio.create_task(self.main._shutdown_improvement_trials())
                await asyncio.wait_for(closing.wait(), 5)
                # Even a second cancel in a row must not abandon the close half way.
                for _ in range(2):
                    closer.cancel()
                    await asyncio.sleep(0)
                self.assertFalse(closer.done())
                may_finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await closer
            self.assertTrue(live._closed)
            self.assertTrue(live.tasks._closed)
            with self.assertRaises(RuntimeError):
                self.main._improvement_trial_service()

        asyncio.run(run_case())


if __name__ == '__main__':
    unittest.main()
