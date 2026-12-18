"""The compose controls over real ASGI owner routes.

Reads (GET) and revokes must be served from cold metadata: they may never build the live service.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import threading
import unittest
from contextlib import closing
from unittest.mock import patch
import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
import improvement_store as IM
from improvement_experiment_api import register, ExperimentApiDeps
import test_improvement_compose_controls as controls

OVERSIZED_BODY = b' ' * (2 * 1024 * 1024 + 1)
COLD_LISTINGS = (('/compose-consents', 'consents'), ('/compositions', 'compositions'))


class ComposeApiTests(controls.ComposeControlsTests):
    # Inherits the fixture only; the parent's own tests are blanked out at the bottom of this file.

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Every dependency the routes pull is logged here so tests can assert what was touched.
        self.calls = []
        self.live_service_allowed = True
        other_brain = self.scaffold.f.f.f.host_files.other.brain_id

        def read_store():
            self.calls.append('read')
            return IM.read_existing(self.assets.store.path, self.assets.blobs)

        def write_store():
            self.calls.append('write')
            return self.assets

        def live_service():
            self.calls.append('service')
            if not self.live_service_allowed:
                raise AssertionError('Cold replay cannot construct a live service')
            return self.service

        def resolve_brain(brain):
            self.calls.append('brain')
            return self.owner.brain_id if brain == 'brain' else other_brain

        def owner_session(request):
            self.calls.append('owner')
            if request.cookies.get('owner') != 'yes':
                return JSONResponse({'reason': 'owner_session_required'}, status_code=403)

        self.app = FastAPI()
        deps = ExperimentApiDeps(
            read_store=read_store,
            resolve_brain=resolve_brain,
            owner_session=owner_session,
            service=live_service,
            write_store=write_store,
        )
        register(self.app, deps)
        transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(transport=transport, base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)
        self.base = '/improvement-experiments/' + self.experiment

    async def request(self, method, route, **kwargs):
        """Call a route of this experiment as the signed-in owner."""
        return await self.client.request(
            method, self.base + route, headers={'cookie': 'owner=yes'}, **kwargs
        )

    async def post_compose(self):
        body = self.payload(authorization_id=self.saved['authorization_id'])
        return await self.request('POST', '/compose', json=body)

    def go_cold(self):
        """From here on, building the live service is a test failure."""
        self.live_service_allowed = False
        self.calls.clear()

    async def test_api_closed_routes_owner_limits_and_path_scope(self):
        for operation in controls.ALL_CONTROLS:
            body = self.payload()
            if operation in controls.CONTROLS_NEEDING_GRANT:
                body['authorization_id'] = self.saved['authorization_id']
            # No owner cookie and a foreign brain: refused before anything runs.
            anonymous = await self.client.post(
                self.base + '/' + operation + '?brain=other', json=body
            )
            self.assertEqual(anonymous.status_code, 403, anonymous.text)
            self.calls.clear()
            extra_field = await self.request(
                'POST', '/' + operation, json={**body, 'input_hash': 'a' * 64}
            )
            self.assertEqual(extra_field.status_code, 400, extra_field.text)
            self.assertNotIn('service', self.calls)
        oversized = await self.request('POST', '/compose-preview', content=OVERSIZED_BODY)
        self.assertEqual(oversized.status_code, 413)
        unknown = await self.request('POST', '/compose-arbitrary', json=self.payload())
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(self.operations(), [])

    async def test_api_preview_authorize_revoke_and_separate_cold_policy_history(self):
        consent_body = self.payload(event_key='http-explicit-compose-consent')
        preview = await self.request('POST', '/compose-preview', json=self.payload())
        self.assertEqual(preview.status_code, 200, preview.text)
        consent = await self.request('POST', '/compose-authorize', json=consent_body)
        self.assertEqual(consent.status_code, 200, consent.text)
        grant = consent.json()['result']['authorization_id']
        record_before = self.service.records.get(self.owner, self.experiment)

        self.go_cold()
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='http-off-before-cold-metadata'
        )
        self.calls.clear()
        with (
            self.refuse_decrypt('GET cannot decrypt'),
            patch(
                'improvement_experiment_service.ExperimentService.__init__',
                side_effect=AssertionError('GET cannot construct service'),
            ),
            patch('improvement_store.ensure', side_effect=AssertionError('GET cannot migrate')),
        ):
            for route, key in (*COLD_LISTINGS, ('/policy', 'policy')):
                listing = await self.request('GET', route)
                self.assertEqual(listing.status_code, 200, listing.text)
                self.assertIn(key, listing.json())
                self.assertNotIn(self.owner.brain_id, listing.text)
            revoke_body = self.payload(
                authorization_id=grant,
                expected_generation=1,
                event_key='http-cold-revoke-compose',
            )
            revoked = await self.request('POST', '/compose-revoke', json=revoke_body)
            self.assertEqual(revoked.status_code, 200, revoked.text)
            self.assertEqual(revoked.json()['result']['status'], 'revoked')
            # Re-sending the original consent event replays the now revoked grant.
            replay = await self.request('POST', '/compose-authorize', json=consent_body)
            self.assertEqual(replay.status_code, 200, replay.text)
            replayed = replay.json()['result']
            self.assertEqual((replayed['generation'], replayed['status']), (2, 'revoked'))
        self.assertNotIn('service', self.calls)
        self.assertEqual(self.calls.count('write'), 1)
        self.assertEqual(self.service.records.get(self.owner, self.experiment), record_before)

        # An older schema version hides the history and blocks revoking.
        with closing(self.scaffold.store._conn()) as connection:
            connection.execute('UPDATE improvement_schema SET version=7 WHERE id=1')
            connection.commit()
        for route, key in COLD_LISTINGS:
            listing = await self.request('GET', route)
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual(listing.json()[key], [])
        self.calls.clear()
        stale_revoke = self.payload(
            authorization_id=self.saved['authorization_id'],
            expected_generation=1,
            event_key='old-schema-cannot-revoke',
        )
        refused = await self.request('POST', '/compose-revoke', json=stale_revoke)
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn('write', self.calls)
        foreign = await self.request('GET', '/compose-consents?brain=other')
        self.assertEqual(foreign.status_code, 403)

    async def test_api_actual_publication_and_cold_composition_metadata(self):
        self.synthetic_native()
        composed = await self.post_compose()
        self.assertEqual(composed.status_code, 200, composed.text)
        result = composed.json()['result']
        self.assertEqual(result['status'], 'keep_base')

        self.go_cold()
        with self.refuse_decrypt('History cannot decrypt'):
            replay = await self.post_compose()
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()['result'], result)
            listing = await self.request('GET', '/compositions')
        self.assertEqual(listing.status_code, 200, listing.text)
        (entry,) = listing.json()['compositions']
        self.assertEqual(entry['composition_id'], result['composition_id'])
        self.assertEqual(entry['outcome'], 'keep_base')
        self.assertFalse(entry['business_proof'])
        self.assertNotIn('service', self.calls)
        self.assertEqual(self.scaffold.queries, 1)

    async def test_api_same_event_joins_live_owner_instead_of_returning_interrupted_start(self):
        self.synthetic_native()
        from improvement_compose_permissions import ComposePermissions

        worker_ready = asyncio.Event()
        release_worker = asyncio.Event()
        start_replayed = threading.Event()
        real_replay_control = ComposePermissions.replay_control

        def replay_control_watching_for_start(metadata, *args, **kwargs):
            result = real_replay_control(metadata, *args, **kwargs)
            if result[0] and result[1].get('status') == 'operation_recorded':
                start_replayed.set()
            return result

        async def hold_until_released():
            worker_ready.set()
            await release_worker.wait()

        runner = self.service.operation_tasks.runner
        runner.adapter_factory = controls.adapter_factory_pausing_at_worker_ready(
            runner.adapter_factory, hold_until_released
        )
        with patch.object(ComposePermissions, 'replay_control', replay_control_watching_for_start):
            first = asyncio.create_task(self.post_compose())
            await asyncio.wait_for(worker_ready.wait(), 20)
            duplicate = asyncio.create_task(self.post_compose())
            try:
                self.assertTrue(await asyncio.to_thread(start_replayed.wait, 5))
                await asyncio.sleep(0.05)
                duplicate_finished_early = duplicate.done()
            finally:
                release_worker.set()
            first_reply, duplicate_reply = await asyncio.gather(first, duplicate)
        self.assertFalse(
            duplicate_finished_early, 'An actual live owner must join the identical request'
        )
        self.assertEqual(first_reply.status_code, 200, first_reply.text)
        self.assertEqual(duplicate_reply.json(), first_reply.json())
        self.assertEqual(first_reply.json()['result']['status'], 'keep_base')
        self.assertEqual(self.scaffold.queries, 1)

    async def test_api_interrupted_start_replay_never_constructs_live_service(self):
        self.synthetic_native()
        start_request = {
            'authorization_id': self.saved['authorization_id'],
            'expected_generation': self.generation,
        }
        started = await asyncio.to_thread(
            self.service.composer._begin, self.owner, start_request, 'owner-compose-facade'
        )
        self.go_cold()
        with self.refuse_decrypt('Cold interrupted replay cannot decrypt'):
            reply = await self.post_compose()
        self.assertEqual(reply.status_code, 200, reply.text)
        result = reply.json()['result']
        self.assertEqual(
            (result['status'], result['operation_status']), ('operation_recorded', 'pending')
        )
        self.assertEqual(result['operation_id'], started['operation_id'])
        self.assertNotIn('service', self.calls)
        self.assertNotIn('write', self.calls)
        self.assertEqual(self.scaffold.queries, 0)
        self.assertEqual(len(self.operations()), 1)


# The parent's tests already run in their own module; blank them so they are not collected twice.
for _name in tuple(vars(controls.ComposeControlsTests)):
    if _name.startswith('test_') and _name not in vars(ComposeApiTests):
        setattr(ComposeApiTests, _name, None)

if __name__ == '__main__':
    unittest.main()
