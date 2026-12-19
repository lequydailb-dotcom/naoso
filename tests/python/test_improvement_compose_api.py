"""Owner HTTP routes for the compose controls, served by a real ASGI app.

Listings (GET) and revokes have to be answered from cold metadata alone, without ever building
the live experiment service. `test_improvement_compose_outcomes` subclasses this suite and relies
on `calls`, `client`, `base`, `request` and `live_service_allowed`.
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
OWNER_COOKIE = {'cookie': 'owner=yes'}


class ComposeApiTests(controls.ComposeControlsTests):
    # Only the fixture is inherited: the parent's tests are switched off at the end of the file.

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Names of the dependencies each route asked for, in order, so tests can check reach.
        self.calls = []
        self.live_service_allowed = True
        self.foreign_brain = self.scaffold.f.f.f.host_files.other.brain_id
        self.app = FastAPI()
        deps = ExperimentApiDeps(
            read_store=self.provide_read_store,
            resolve_brain=self.provide_brain,
            owner_session=self.check_owner,
            service=self.provide_live_service,
            write_store=self.provide_write_store,
        )
        register(self.app, deps)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://test'
        )
        self.addAsyncCleanup(self.client.aclose)
        self.base = '/improvement-experiments/' + self.experiment

    # Dependencies handed to the routes

    def provide_read_store(self):
        self.calls.append('read')
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def provide_write_store(self):
        self.calls.append('write')
        return self.assets

    def provide_live_service(self):
        self.calls.append('service')
        if self.live_service_allowed:
            return self.service
        raise AssertionError('a cold replay built the live service')

    def provide_brain(self, brain):
        self.calls.append('brain')
        if brain == 'brain':
            return self.owner.brain_id
        return self.foreign_brain

    def check_owner(self, request):
        self.calls.append('owner')
        if request.cookies.get('owner') == 'yes':
            return None
        return JSONResponse({'reason': 'owner_session_required'}, status_code=403)

    # Request helpers

    async def request(self, method, route, **kwargs):
        """Call `route` under this experiment with the owner cookie set."""
        return await self.client.request(method, self.base + route, headers=OWNER_COOKIE, **kwargs)

    async def post_compose(self):
        body = self.payload(authorization_id=self.saved['authorization_id'])
        return await self.request('POST', '/compose', json=body)

    def expect(self, reply, status=200):
        self.assertEqual(reply.status_code, status, reply.text)
        return reply

    def go_cold(self):
        """After this point any attempt to build the live service fails the test."""
        self.live_service_allowed = False
        self.calls.clear()

    def no_cold_side_paths(self, message):
        """Block decryption, live-service construction and migration for a cold read."""
        return (
            self.refuse_decrypt(message),
            patch(
                'improvement_experiment_service.ExperimentService.__init__',
                side_effect=AssertionError('GET cannot construct service'),
            ),
            patch('improvement_store.ensure', side_effect=AssertionError('GET cannot migrate')),
        )

    async def test_routes_check_owner_shape_size_and_name_first(self):
        grant = self.saved['authorization_id']
        for operation in controls.ALL_CONTROLS:
            body = self.payload()
            if operation in controls.CONTROLS_NEEDING_GRANT:
                body['authorization_id'] = grant
            # Without the owner cookie and aimed at another brain: refused up front.
            stranger = await self.client.post(f'{self.base}/{operation}?brain=other', json=body)
            self.expect(stranger, 403)
            self.calls.clear()
            padded = {**body, 'input_hash': 'a' * 64}
            self.expect(await self.request('POST', '/' + operation, json=padded), 400)
            self.assertNotIn('service', self.calls)
        too_big = await self.request('POST', '/compose-preview', content=OVERSIZED_BODY)
        self.assertEqual(too_big.status_code, 413)
        no_such_route = await self.request('POST', '/compose-arbitrary', json=self.payload())
        self.assertEqual(no_such_route.status_code, 404)
        self.assertEqual(self.operations(), [])

    async def test_consent_history_and_revoke_stay_cold_and_respect_schema(self):
        consent_body = self.payload(event_key='http-explicit-compose-consent')
        self.expect(await self.request('POST', '/compose-preview', json=self.payload()))
        consent = self.expect(await self.request('POST', '/compose-authorize', json=consent_body))
        grant = consent.json()['result']['authorization_id']
        record_before = self.service.records.get(self.owner, self.experiment)

        self.go_cold()
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='http-off-before-cold-metadata'
        )
        self.calls.clear()
        decrypt_guard, service_guard, migrate_guard = self.no_cold_side_paths('GET cannot decrypt')
        with decrypt_guard, service_guard, migrate_guard:
            for route, key in (*COLD_LISTINGS, ('/policy', 'policy')):
                listing = self.expect(await self.request('GET', route))
                self.assertIn(key, listing.json())
                self.assertNotIn(self.owner.brain_id, listing.text)
            revoke_body = self.payload(
                authorization_id=grant, expected_generation=1, event_key='http-cold-revoke-compose'
            )
            revoked = self.expect(await self.request('POST', '/compose-revoke', json=revoke_body))
            self.assertEqual(revoked.json()['result']['status'], 'revoked')
            # The first consent event, sent again, comes back as the grant it now is: revoked.
            again = self.expect(await self.request('POST', '/compose-authorize', json=consent_body))
            replayed = again.json()['result']
            self.assertEqual((replayed['generation'], replayed['status']), (2, 'revoked'))
        self.assertNotIn('service', self.calls)
        self.assertEqual(self.calls.count('write'), 1)
        self.assertEqual(self.service.records.get(self.owner, self.experiment), record_before)

        # Rolled back to an older schema, the history reads as empty and revoking is refused.
        with closing(self.scaffold.store._conn()) as db:
            db.execute('UPDATE improvement_schema SET version=7 WHERE id=1')
            db.commit()
        for route, key in COLD_LISTINGS:
            listing = self.expect(await self.request('GET', route))
            self.assertEqual(listing.json()[key], [])
        self.calls.clear()
        old_schema_revoke = self.payload(
            authorization_id=self.saved['authorization_id'],
            expected_generation=1,
            event_key='old-schema-cannot-revoke',
        )
        refused = await self.request('POST', '/compose-revoke', json=old_schema_revoke)
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn('write', self.calls)
        other_brain = await self.request('GET', '/compose-consents?brain=other')
        self.assertEqual(other_brain.status_code, 403)

    async def test_a_real_compose_is_listed_and_replayed_from_cold_metadata(self):
        self.synthetic_native()
        result = self.expect(await self.post_compose()).json()['result']
        self.assertEqual(result['status'], 'keep_base')

        self.go_cold()
        with self.refuse_decrypt('History cannot decrypt'):
            again = self.expect(await self.post_compose())
            self.assertEqual(again.json()['result'], result)
            listing = await self.request('GET', '/compositions')
        self.expect(listing)
        (entry,) = listing.json()['compositions']
        self.assertEqual(entry['composition_id'], result['composition_id'])
        self.assertEqual(entry['outcome'], 'keep_base')
        self.assertFalse(entry['business_proof'])
        self.assertNotIn('service', self.calls)
        self.assertEqual(self.scaffold.queries, 1)

    async def test_a_duplicate_request_waits_for_the_live_run_it_matches(self):
        from improvement_compose_permissions import ComposePermissions

        self.synthetic_native()
        worker_waiting = asyncio.Event()
        let_worker_go = asyncio.Event()
        start_seen_again = threading.Event()
        real_replay = ComposePermissions.replay_control

        def note_replayed_start(metadata, *args, **kwargs):
            outcome = real_replay(metadata, *args, **kwargs)
            matched, record = outcome[0], outcome[1]
            if matched and record.get('status') == 'operation_recorded':
                start_seen_again.set()
            return outcome

        async def park_worker():
            worker_waiting.set()
            await let_worker_go.wait()

        runner = self.service.operation_tasks.runner
        runner.adapter_factory = controls.adapter_factory_pausing_at_worker_ready(
            runner.adapter_factory, park_worker
        )
        with patch.object(ComposePermissions, 'replay_control', note_replayed_start):
            original = asyncio.create_task(self.post_compose())
            await asyncio.wait_for(worker_waiting.wait(), 20)
            duplicate = asyncio.create_task(self.post_compose())
            try:
                self.assertTrue(await asyncio.to_thread(start_seen_again.wait, 5))
                await asyncio.sleep(0.05)
                returned_early = duplicate.done()
            finally:
                let_worker_go.set()
            original_reply, duplicate_reply = await asyncio.gather(original, duplicate)
        self.assertFalse(returned_early, 'the duplicate did not join the run still in progress')
        self.expect(original_reply)
        self.assertEqual(duplicate_reply.json(), original_reply.json())
        self.assertEqual(original_reply.json()['result']['status'], 'keep_base')
        self.assertEqual(self.scaffold.queries, 1)

    async def test_an_interrupted_start_replays_without_the_live_service(self):
        self.synthetic_native()
        begin = {
            'authorization_id': self.saved['authorization_id'],
            'expected_generation': self.generation,
        }
        started = await asyncio.to_thread(
            self.service.composer._begin, self.owner, begin, 'owner-compose-facade'
        )
        self.go_cold()
        with self.refuse_decrypt('Cold interrupted replay cannot decrypt'):
            reply = await self.post_compose()
        result = self.expect(reply).json()['result']
        self.assertEqual(
            (result['status'], result['operation_status']), ('operation_recorded', 'pending')
        )
        self.assertEqual(result['operation_id'], started['operation_id'])
        self.assertNotIn('service', self.calls)
        self.assertNotIn('write', self.calls)
        self.assertEqual(self.scaffold.queries, 0)
        self.assertEqual(len(self.operations()), 1)


# The parent's own tests run in their module already; switch them off here so they run once.
for _inherited in tuple(vars(controls.ComposeControlsTests)):
    if _inherited.startswith('test_') and _inherited not in vars(ComposeApiTests):
        setattr(ComposeApiTests, _inherited, None)

if __name__ == '__main__':
    unittest.main()
