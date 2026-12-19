"""HTTP routes of the owner trial API, backed by real encrypted scratch stores.

The FastAPI app here mounts only the trial routes; the main lifespan never runs and no engine is
called. Every dependency the routes may reach is a method of the test that logs its own name and
thread, so each case can say exactly which ones were touched.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib.util
import json
import subprocess
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import test_improvement_host_snapshots as fixtures
import test_improvement_trial_requests as requests_fixture
import improvement_store as IM
from improvement_trial_records import HostContextRecords
from improvement_trial_service import OwnerTrialService

API = (
    importlib.import_module('improvement_trial_api')
    if importlib.util.find_spec('improvement_trial_api')
    else None
)

GENUINE_RUN = subprocess.run
GENUINE_POPEN = subprocess.Popen
ACL_TOOLS = frozenset({'whoami', 'whoami.exe', 'icacls', 'icacls.exe'})
CONTEXT = '/improvement-contexts/experiment-owner'
TRIALS = '/improvement-trials'

# Every route, with a path or body that would be invalid; the owner gate must answer first.
GATED_ROUTES = (
    ('POST', '/improvement-contexts/bad!'),
    ('GET', '/improvement-contexts/bad!'),
    ('POST', '/improvement-contexts/x/revoke'),
    ('POST', '/improvement-contexts/x/snapshots'),
    ('POST', '/improvement-contracts'),
    ('POST', '/improvement-contexts/x/case-sets'),
    ('POST', '/improvement-bundles'),
    ('POST', '/improvement-trials'),
    ('GET', '/improvement-trials/x'),
    ('POST', '/improvement-trials/x/cancel'),
    ('POST', '/improvement-trials/recover'),
    ('POST', '/improvement-trials/x/attempts/invalid/owner-decisions'),
    ('POST', '/improvement-trials/x/attempts/invalid/reevaluate'),
)


def acl_commands_only(genuine, command, *args, **kwargs):
    """Let through the Windows ACL helpers the scratch workspace needs, and nothing else."""
    if Path(command[0]).name.lower() in ACL_TOOLS:
        return genuine(command, *args, **kwargs)
    raise AssertionError('Only scratch workspace ACL metadata commands are permitted')


def brain_lookup(fixture, unknown_message):
    """Map the query names 'brain' and 'other' onto the two brains of a fixture."""
    known = {'brain': fixture.owner, 'other': fixture.other}

    def lookup(value):
        if value not in known:
            raise ValueError(unknown_message)
        return known[value].brain_id

    return lookup


class TrialApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(API, 'Owner trial transport is missing')
        self.host_fx = fixtures.HostSnapshotTests()
        self.host_fx.setUp()
        self.addCleanup(self.host_fx.doCleanups)
        self.assets = self.host_fx.assets
        self.calls = []
        self.event_loop_thread = threading.get_ident()
        self.current_service = None
        self.find_brain = brain_lookup(self.host_fx, 'PRIVATE /unknown/brain')
        self.deps = API.TrialApiDeps(
            read_store=self.read_store,
            write_store=self.write_store,
            resolve_brain=self.resolve_brain,
            owner_session=self.owner_session,
            capture_host=self.capture_host,
            service=self.service,
            active_service=self.active_service,
        )
        app = FastAPI()
        API.register(app, self.deps)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        )
        self.addAsyncCleanup(self.client.aclose)

    # dependencies handed to the routes; each one logs itself

    def log(self, name):
        self.calls.append((name, threading.get_ident()))

    def owner_session(self, request):
        self.log('owner')
        if request.cookies.get('owner') == 'yes':
            return None
        return JSONResponse({'ok': False, 'reason': 'owner_session_required'}, status_code=401)

    def resolve_brain(self, value):
        self.log('brain')
        return self.find_brain(value)

    def read_store(self):
        self.log('read')
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def write_store(self):
        self.log('write')
        return self.assets

    def capture_host(self, selections):
        self.log('host')
        self.selections = selections
        return self.host_fx.host

    def service(self):
        self.log('service')
        if self.current_service is not None:
            return self.current_service
        raise ValueError('unsupported_current_runtime PRIVATE')

    def active_service(self):
        self.log('active')
        return self.current_service

    # helpers

    def touched(self):
        return [name for name, _thread in self.calls]

    def assert_untouched(self, *names):
        for name in names:
            self.assertNotIn(name, self.touched())

    def expect(self, response, status):
        self.assertEqual(response.status_code, status, response.text)

    async def call(self, method, url, **kwargs):
        headers = {'cookie': 'owner=yes', **kwargs.pop('headers', {})}
        return await self.client.request(method, url, headers=headers, **kwargs)

    async def post(self, url, body):
        return await self.call('POST', url, json=body)

    def context_body(self):
        selection = {'source_ref': self.host_fx.ref}
        for key in ('timezone', 'data_period', 'cutoff', 'schema'):
            selection[key] = self.host_fx.metadata[key]
        return {
            'event_key': 'api-create-context',
            'surface': self.host_fx.surface,
            'target_ids': [self.host_fx.target['target_id']],
            'source_selections': [selection],
        }

    def trial_fixture(self, *, terminal=False):
        import test_improvement_trial_results as results_fixture

        harness = results_fixture.TrialResultTests()
        harness.setUp()
        self.addCleanup(harness.f.doCleanups)
        self.addCleanup(harness.doCleanups)
        if terminal:
            # On Windows the scratch workspace is made private through ACL helpers. Nothing that
            # looks like Claude, auth, a version probe or a model may run.
            guarded_run = patch(
                'subprocess.run',
                side_effect=lambda *a, **kw: acl_commands_only(GENUINE_RUN, *a, **kw),
            )
            guarded_popen = patch(
                'subprocess.Popen',
                side_effect=lambda *a, **kw: acl_commands_only(GENUINE_POPEN, *a, **kw),
            )
            with guarded_run, guarded_popen:
                staged, token, _ = harness.staged(supported=True)
                harness.finish(staged, token)
            trial = harness.f.trials.get(harness.f.owner, staged['trial_id'])
        else:
            trial = harness.f.reserve()
        self.assets = harness.f.assets
        self.find_brain = brain_lookup(harness.f, 'unknown_brain')
        self.deps.resolve_brain = self.resolve_brain
        return harness, trial

    def trial_service(self):
        from improvement_trial_host import HostContextStore

        fx = self.host_fx
        host = HostContextStore(
            self.assets,
            context_capture=fx.context_capture,
            selected_engine=lambda: copy.deepcopy(fx.engine),
            target_observer=fx.targets,
            fixture_observer=fx.provider,
        )
        self.current_service = OwnerTrialService(host)
        self.addAsyncCleanup(self.current_service.close)
        return self.current_service

    def trial_status(self, harness, trial):
        return harness.f.trials.get(harness.f.owner, trial['trial_id'])['status']

    def first_ledger_status(self, harness):
        return harness.f.ledger.rows()[0]['status']

    # the owner gate

    async def test_deps_cannot_be_built_without_a_real_owner_gate(self):
        common = dict(
            read_store=lambda: None,
            write_store=lambda: None,
            resolve_brain=lambda value: value,
            capture_host=lambda selections: None,
            service=lambda: None,
            active_service=lambda: None,
        )
        with self.assertRaises(TypeError):
            API.TrialApiDeps(**common)
        with self.assertRaises((TypeError, ValueError)):
            API.TrialApiDeps(**common, owner_session=None)

    async def test_owner_denial_comes_before_body_path_brain_or_any_dependency(self):
        no_body_read = patch.object(
            Request, 'stream', side_effect=AssertionError('Owner denial must not read body')
        )
        with no_body_read:
            for method, path in GATED_ROUTES:
                self.calls.clear()
                response = await self.client.request(
                    method,
                    f'{path}?brain=invalid',
                    content=b'not JSON',
                    headers={'authorization': 'Bearer full-api-token'},
                )
                self.assertEqual(response.status_code, 401, path)
                self.assertEqual(self.touched(), ['owner'])

    async def test_local_owner_policy_and_async_gate_both_work(self):
        self.deps.owner_session = lambda request: None
        self.expect(await self.client.get(CONTEXT), 200)

        async def refuse(request):
            return JSONResponse({'reason': 'owner_session_required'}, status_code=401)

        self.deps.owner_session = refuse
        self.calls.clear()
        response = await self.client.get(CONTEXT)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.calls, [])

    # contexts, snapshots, contracts and bundles

    async def test_context_read_is_read_only_and_off_the_event_loop(self):
        self.calls.clear()
        no_indexing = patch(
            'usage_index.improvement_events', side_effect=AssertionError('No indexing')
        )
        no_capture = patch.object(
            self.host_fx.host, '_snapshot_observe', side_effect=AssertionError('No live capture')
        )
        with no_indexing, no_capture:
            response = await self.call('GET', CONTEXT)
        self.expect(response, 200)
        context = response.json()['context']
        self.assertEqual(context['grant_status'], 'active')
        self.assertEqual(
            set(context['engine_config']), {'provider', 'engine_id', 'model', 'reasoning'}
        )
        for secret in (
            'cli_path',
            str(self.host_fx.root),
            self.host_fx.raw.decode(),
            'Synthetic complete owner instructions',
        ):
            self.assertNotIn(secret, response.text)
        self.assertEqual(self.touched(), ['owner', 'brain', 'read'])
        worker_threads = [thread for name, thread in self.calls if name != 'owner']
        self.assertTrue(all(thread != self.event_loop_thread for thread in worker_threads))

    async def test_cold_store_answers_unavailable_without_writing(self):
        self.deps.read_store = lambda: None
        response = await self.call('GET', '/improvement-contexts/missing')
        self.assertIn(response.status_code, (403, 404))
        self.assert_untouched('write', 'host')
        self.assertFalse(response.json()['ok'])

    async def test_creating_a_context_replays_and_its_snapshot_stays_private(self):
        body = self.context_body()
        # The fixture surface is synthetic on purpose; it does not claim to be a real dashboard.
        body['surface'] = {'kind': 'dashboard', 'session_id': 'session-1', 'language': 'vi'}
        fx = self.host_fx
        passthrough = patch.object(
            fx.host,
            'context_capture',
            lambda principal, surface, targets: fx.context_capture(principal, surface, targets),
        )
        with passthrough:
            first = await self.post('/improvement-contexts/api-experiment', body)
            self.expect(first, 201)
            replay = await self.post('/improvement-contexts/api-experiment', body)
        self.assertEqual(first.json(), replay.json())
        self.assertEqual(self.selections, body['source_selections'])
        self.assertNotIn('cli_path', first.text)

        response = await self.post(
            f'{CONTEXT}/snapshots', {'event_key': 'api-snapshot-capture', 'source_ref': fx.ref}
        )
        self.expect(response, 201)
        self.assertEqual(response.json()['snapshot']['status'], 'sufficient')
        self.assertIsNone(self.selections)
        self.assertNotIn(fx.raw.decode(), response.text)

    async def test_contract_case_set_and_bundle_import_without_side_effects(self):
        fx = self.host_fx
        response = await self.post('/improvement-contracts', requests_fixture.contract())
        self.expect(response, 201)
        contract_id = response.json()['contract']['contract_id']
        snapshot_id = fx.capture()['snapshot_id']
        holdout = {
            'id': 'holdout',
            'family_key': 'family-holdout',
            'split': 'qualification',
            'task': 'Report fixture.',
            'snapshot_ids': [snapshot_id],
            'answer': {'expected': 'PRIVATE OWNER ANSWER'},
        }
        response = await self.post(
            f'{CONTEXT}/case-sets',
            {
                'event_key': 'api-private-case-set',
                'contract_id': contract_id,
                'seed': 11,
                'cases': [holdout],
            },
        )
        self.expect(response, 201)
        self.assertEqual(response.json()['case_set']['counts']['qualification'], 1)
        self.assertNotIn('PRIVATE OWNER ANSWER', response.text)

        revision = fx.target['revision_id']
        response = await self.post(
            '/improvement-bundles', {'event_key': 'api-real-bundle', 'revision_ids': [revision]}
        )
        self.expect(response, 201)
        self.assertEqual(response.json()['bundle']['revision_ids'], [revision])
        for table in ('improvement_case_exposures', 'improvement_qualification', 'agent_calls'):
            self.assertEqual(fx.count(table), 0)

    async def test_revoke_goes_through_records_and_other_brains_stay_closed(self):
        response = await self.post(
            f'{CONTEXT}/revoke', {'event_key': 'api-revoke-context', 'expected_generation': 1}
        )
        self.expect(response, 200)
        self.assertEqual(response.json()['context']['grant_status'], 'revoked')
        self.assert_untouched('host')

        foreign_read = await self.call('GET', f'{CONTEXT}?brain=other')
        self.assertIn(foreign_read.status_code, (403, 404))
        foreign_revoke = await self.post(
            f'{CONTEXT}/revoke?brain=other',
            {'event_key': 'foreign-revoke-1', 'expected_generation': 2},
        )
        self.assertIn(foreign_revoke.status_code, (403, 404))

    async def test_policy_off_or_fake_host_cannot_capture_sources(self):
        fx = self.host_fx
        self.assets.set_policy(fx.owner, 'off', expected_version=0, event_key='api-policy-disabled')
        response = await self.post(
            f'{CONTEXT}/snapshots', {'event_key': 'api-disabled-snapshot', 'source_ref': fx.ref}
        )
        self.expect(response, 403)

        self.deps.capture_host = lambda selections: object()
        response = await self.post(
            f'{CONTEXT}/snapshots', {'event_key': 'api-fake-snapshot', 'source_ref': fx.ref}
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(fx.count('improvement_snapshots'), 0)

    async def test_policy_off_refuses_a_new_bundle_without_event_or_service(self):
        fx = self.host_fx
        self.assets.set_policy(fx.owner, 'off', expected_version=0, event_key='api-disable-bundle')
        events_before = fx.count('improvement_events')
        response = await self.post(
            '/improvement-bundles',
            {'event_key': 'api-new-disabled-bundle', 'revision_ids': [fx.target['revision_id']]},
        )
        self.expect(response, 403)
        self.assertEqual(fx.count('improvement_bundles'), 0)
        self.assertEqual(fx.count('improvement_events'), events_before)
        self.assert_untouched('service')

    # request validation and error shape

    async def test_bad_or_oversized_bodies_stop_before_any_store(self):
        from improvement_trial_requests import MAX_BODY_BYTES

        for raw, status in (
            (b'{"event_key":"abcdefgh","event_key":"ijklmnop"}', 400),
            (b'x' * (MAX_BODY_BYTES + 1), 413),
            (json.dumps({'event_key': 'recover-event', 'engine_config': {}}).encode(), 400),
        ):
            self.calls.clear()
            self.expect(await self.call('POST', f'{TRIALS}/recover', content=raw), status)
            self.assertEqual(self.touched(), ['owner', 'brain'])

    async def test_host_errors_become_a_fixed_reason_without_details(self):
        def broken_store():
            raise OSError('PRIVATE /owner/secret.db native stderr')

        self.deps.read_store = broken_store
        response = await self.call('GET', CONTEXT)
        self.assertEqual(response.status_code, 503)
        for leak in ('PRIVATE', '/owner'):
            self.assertNotIn(leak, response.text)
        self.assertEqual(response.json()['reason'], 'trial_unavailable')

    # starting, recovering and cancelling trials

    async def test_start_without_a_supported_service_is_unavailable(self):
        response = await self.post(TRIALS, requests_fixture.bodies()['start_trial'])
        self.expect(response, 503)
        self.assertNotIn('PRIVATE', response.text)
        self.assert_untouched('write')
        self.assertEqual(self.host_fx.count('agent_calls'), 0)

    async def test_recover_is_idempotent_and_needs_no_live_service(self):
        body = {'event_key': 'api-real-recover'}
        first = await self.post(f'{TRIALS}/recover', body)
        again = await self.post(f'{TRIALS}/recover', body)
        self.expect(first, 200)
        self.assertEqual(first.json(), again.json())
        self.assertEqual(first.json()['recovery'], {'not_run': 0, 'unknown': 0})
        self.assert_untouched('service', 'host')

    async def test_reserved_trial_can_be_read_and_cancelled_cold(self):
        harness, trial = self.trial_fixture()
        trial_url = f"{TRIALS}/{trial['trial_id']}"
        response = await self.call('GET', trial_url)
        self.expect(response, 200)
        self.assertEqual(response.json()['trial']['status'], 'reserved')

        response = await self.post(
            f'{trial_url}/cancel',
            {'event_key': 'api-no-warm-cancel', 'expected_generation': trial['generation']},
        )
        self.expect(response, 200)
        self.assertEqual(response.json()['trial']['status'], 'cancelled')
        self.assertEqual(self.first_ledger_status(harness), 'refunded')
        self.assert_untouched('host', 'service')
        for secret in (
            'cli_path',
            '"engine_config"',
            '"request"',
            'private-answer',
            str(harness.f.root),
        ):
            self.assertNotIn(secret, response.text)

    async def test_active_service_cancel_is_durable_and_scoped_to_the_brain(self):
        harness, trial = self.trial_fixture()
        service = self.trial_service()
        cancel_url = f"{TRIALS}/{trial['trial_id']}/cancel"
        with patch.object(service, 'cancel', wraps=service.cancel) as cancel_spy:
            response = await self.post(
                f'{cancel_url}?brain=other',
                {'event_key': 'api-foreign-cancel', 'expected_generation': trial['generation']},
            )
            self.expect(response, 403)
            self.assertEqual(self.trial_status(harness, trial), 'reserved')
            response = await self.post(
                cancel_url,
                {'event_key': 'api-active-cancel', 'expected_generation': trial['generation']},
            )
        self.expect(response, 200)
        self.assertEqual(response.json()['trial']['status'], 'cancelled')
        self.assertEqual(cancel_spy.call_count, 2)
        self.assertEqual(self.first_ledger_status(harness), 'refunded')

    async def test_start_is_delegated_once_and_returns_the_stored_view(self):
        # Only the transport is exercised; admission and the runner have their own suites.
        harness, trial = self.trial_fixture()
        service = self.trial_service()
        stored_view = API.read_trial(self.assets, harness.f.owner, trial['trial_id'])
        with patch.object(service, 'start', new=AsyncMock(return_value=stored_view)) as start:
            response = await self.post(TRIALS, requests_fixture.bodies()['start_trial'])
        self.expect(response, 202)
        self.assertEqual(response.json()['trial'], stored_view)
        start.assert_awaited_once()
        self.assertEqual(start.call_args.args[0].brain_id, harness.f.owner.brain_id)
        self.assertNotIn('cli_path', response.text)
        self.assertEqual(len(harness.f.ledger.rows()), 1)
        self.assert_untouched('write')

    async def test_cancelled_start_propagates_instead_of_turning_into_an_error(self):
        self.trial_fixture()
        service = self.trial_service()
        cancelled = AsyncMock(side_effect=asyncio.CancelledError())
        with (
            patch.object(service, 'start', new=cancelled),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.post(TRIALS, requests_fixture.bodies()['start_trial'])

    async def test_dropped_http_request_still_finishes_a_committing_cancel(self):
        from improvement_trials import TrialStore

        harness, trial = self.trial_fixture()
        committed, release = threading.Event(), threading.Event()
        genuine_cancel = TrialStore.cancel

        def cancel_then_hold(store, *args, **kwargs):
            row = genuine_cancel(store, *args, **kwargs)
            committed.set()
            release.wait(10)
            return row

        body = {'event_key': 'api-committing-cancel', 'expected_generation': trial['generation']}
        with patch.object(TrialStore, 'cancel', cancel_then_hold):
            pending = asyncio.create_task(self.post(f"{TRIALS}/{trial['trial_id']}/cancel", body))
            self.assertTrue(await asyncio.to_thread(committed.wait, 5))
            # Cancel twice: the request has to keep waiting for the storage work it owns.
            pending.cancel()
            await asyncio.sleep(0.02)
            pending.cancel()
            self.assertFalse(pending.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertEqual(self.trial_status(harness, trial), 'cancelled')
        self.assertEqual(self.first_ledger_status(harness), 'refunded')

    # owner decisions on finished trials

    async def test_owner_decision_and_reevaluation_on_a_finished_trial(self):
        harness, trial = self.trial_fixture(terminal=True)
        attempt_url = f"{TRIALS}/{trial['trial_id']}/attempts/1"
        report = harness.results.read(harness.f.owner, trial['trial_id'], 1)
        owner_criterion = next(
            criterion['id']
            for criterion in report['evaluation']['criteria']
            if criterion['kind'] == 'owner_confirm'
        )
        ledger_before = copy.deepcopy(harness.f.ledger.rows())
        decision = {
            'event_key': 'api-owner-decision',
            'criterion_id': owner_criterion,
            'verdict': 'pass',
            'output_hash': report['artifact_hash'],
            'contract_hash': report['contract_hash'],
            'expected_generation': trial['generation'],
        }
        response = await self.post(f'{attempt_url}/owner-decisions', decision)
        self.expect(response, 200)
        generation = response.json()['trial']['generation']
        self.expect(await self.post(f'{attempt_url}/owner-decisions', decision), 200)

        response = await self.post(
            f'{attempt_url}/reevaluate',
            {'event_key': 'api-owner-reevaluate', 'expected_generation': generation},
        )
        self.expect(response, 200)
        self.assertEqual(response.json()['trial']['evaluation']['business_verdict'], 'pass')
        self.assertEqual(harness.f.ledger.rows(), ledger_before)
        for secret in ('private-answer', 'output_manifest'):
            self.assertNotIn(secret, response.text)
        self.assert_untouched('host', 'service')

    async def test_stale_decision_and_bad_attempt_paths_get_fixed_errors(self):
        _harness, trial = self.trial_fixture(terminal=True)
        trial_url = f"{TRIALS}/{trial['trial_id']}"
        response = await self.post(
            f'{trial_url}/attempts/1/owner-decisions',
            {
                'event_key': 'api-stale-owner-decision',
                'criterion_id': 'owner',
                'verdict': 'pass',
                'output_hash': 'a' * 64,
                'contract_hash': 'b' * 64,
                'expected_generation': 999,
            },
        )
        self.expect(response, 409)
        self.assertEqual(response.json()['reason'], 'trial_conflict')
        for path in (f'{trial_url}/attempts/0/reevaluate', f'{TRIALS}/bad!/attempts/1/reevaluate'):
            response = await self.post(
                path, {'event_key': 'api-invalid-path', 'expected_generation': 1}
            )
            self.expect(response, 400)


if __name__ == '__main__':
    unittest.main()
