"""The owner's candidate HTTP routes, end to end.

A request that is cancelled mid-flight still finishes its real encrypted write; the owner gate
comes before everything; cold reads never decrypt or build the operations pool.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import importlib.util
import threading
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

import improvement_store as IM
import test_improvement_skill_candidates as scaffolds

if importlib.util.find_spec('improvement_candidate_api'):
    import improvement_candidate_api as API
else:
    API = None

CANDIDATES = '/improvement-candidates'
OWNER_LIST = CANDIDATES + '?experiment_id=experiment-owner'
BASELINE_REVIEW = '/improvement-candidate-baselines/experiment-owner/review'

# Bodies that must be refused before any write path is built, with the expected status.
BAD_BODIES = (
    (b'{"experiment_id":"x","experiment_id":"y"}', 400),
    (b'{"value":' + b'[' * 40 + b'0' + b']' * 40 + b'}', 400),
    (b'{"actor":"pretend-owner"}', 400),
    (b' ' * (2 * 1024 * 1024 + 1), 413),
)


class CandidateApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(API, 'Browser-owner candidate transport is absent')
        self.scaffold = scaffolds.SkillCandidateTests()
        self.scaffold.setUp()
        self.addCleanup(self.scaffold.doCleanups)
        self.assets = self.scaffold.f.assets
        # (dependency name, thread id) for every dependency a route pulled.
        self.calls = []
        self.loop_thread = threading.get_ident()
        self.operations = API.CandidateOperations()
        self.addAsyncCleanup(self.operations.close)
        self.app = FastAPI()
        self.deps = API.CandidateApiDeps(
            read_store=self.read_store,
            write_store=self.write_store,
            resolve_brain=self.resolve_brain,
            owner_session=self.owner_session,
            operations=self.operation_factory,
            pack_state_dir=lambda: self.scaffold.f.root / 'packs',
        )
        API.register(self.app, self.deps)
        transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(transport=transport, base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)

    # Dependencies handed to the routes

    def touched(self, name):
        self.calls.append((name, threading.get_ident()))

    def touched_names(self):
        return [name for name, _ in self.calls]

    def owner_session(self, request):
        self.touched('owner')
        if request.cookies.get('owner') != 'yes':
            return JSONResponse({'ok': False, 'reason': 'owner_session_required'}, status_code=403)

    def resolve_brain(self, value):
        self.touched('brain')
        brains = {'brain': self.scaffold.owner.brain_id, 'other': self.scaffold.f.other.brain_id}
        if value in brains:
            return brains[value]
        raise ValueError('unknown_brain')

    def read_store(self):
        self.touched('read')
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def write_store(self):
        self.touched('write')
        return self.assets

    def operation_factory(self):
        self.touched('operations')
        return self.operations

    # Request helpers

    async def request(self, method, path, **kwargs):
        """Send as the signed-in owner, merging any extra headers."""
        headers = {'cookie': 'owner=yes', **kwargs.pop('headers', {})}
        return await self.client.request(method, path, headers=headers, **kwargs)

    def stage_body(self, key='candidate-api-stage'):
        return {
            'experiment_id': 'experiment-owner',
            'patch': self.scaffold.patch(),
            'event_key': key,
        }

    async def staged(self):
        reply = await self.request('POST', CANDIDATES, json=self.stage_body())
        self.assertEqual(reply.status_code, 201, reply.text)
        return reply.json()['candidate']

    # Gate and request shape

    async def test_owner_gate_precedes_body_and_all_factories_even_for_api_token(self):
        only_owner_checked = [('owner', self.loop_thread)]
        # A full API token is not an owner session, and the junk body is never even parsed.
        with_token = await self.client.post(
            CANDIDATES,
            content=b'not json',
            headers={'authorization': 'Bearer full-api-token'},
        )
        self.assertEqual(with_token.status_code, 403)
        self.assertEqual(self.calls, only_owner_checked)
        for path in (
            '/improvement-candidate-contexts?slug=../x',
            '/improvement-candidates?experiment_id=../x',
        ):
            self.calls.clear()
            self.assertEqual((await self.client.get(path)).status_code, 403)
            self.assertEqual(self.calls, only_owner_checked)

    async def test_closed_duplicate_deep_and_oversized_body_reject_prior_write_factory(self):
        for body, expected_status in BAD_BODIES:
            self.calls.clear()
            reply = await self.request('POST', CANDIDATES, content=body)
            self.assertEqual(reply.status_code, expected_status, reply.text)
            self.assertNotIn('write', self.touched_names())
            self.assertNotIn('operations', self.touched_names())

    async def test_cold_get_never_constructs_operations_or_decrypts(self):
        no_decrypt = patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Cold metadata must not decrypt')
        )
        with no_decrypt:
            contexts = await self.request('GET', '/improvement-candidate-contexts?slug=report')
            self.assertEqual(contexts.status_code, 200, contexts.text)
            self.assertEqual(len(contexts.json()['contexts']['items']), 1)
            listing = await self.request('GET', OWNER_LIST)
            self.assertEqual(listing.json()['candidates'], [])
        self.assertNotIn('operations', self.touched_names())
        self.assertNotIn('write', self.touched_names())
        # Store reads are pushed off the event loop; only the owner check runs on it.
        self.assertTrue(
            all(thread != self.loop_thread for name, thread in self.calls if name != 'owner')
        )

    # Review, stage, authorize

    async def test_baseline_review_is_exact_scoped_and_rejects_altered_source(self):
        scaffold = self.scaffold
        body = {'target_id': scaffold.patch()['target_id']}
        reply = await self.request('POST', BASELINE_REVIEW, json=body)
        self.assertEqual(reply.status_code, 200, reply.text)
        baseline_review = reply.json()['review']
        self.assertEqual(baseline_review['baseline']['text'].encode('utf-8'), scaffold.raw)
        self.assertEqual(baseline_review['baseline']['hash'], scaffold.patch()['before_hash'])
        self.assertLessEqual(baseline_review['editable_start'], scaffold.start)
        foreign = await self.request('POST', BASELINE_REVIEW + '?brain=other', json=body)
        self.assertEqual(foreign.status_code, 403)
        scaffold.f.skill.write_bytes(scaffold.raw + b'changed')
        self.assertEqual((await self.request('POST', BASELINE_REVIEW, json=body)).status_code, 409)
        scaffold.f.skill.write_bytes(scaffold.raw)

    async def test_actual_stage_private_review_exact_authorize_and_revoke(self):
        candidate = await self.staged()
        candidate_url = f'{CANDIDATES}/{candidate["candidate_id"]}'
        review = await self.request('POST', candidate_url + '/review', json={})
        self.assertEqual(review.status_code, 200, review.text)
        self.assertEqual(review.json()['review']['after']['hash'], candidate['content_hash'])

        approval = {
            'expected_generation': 1,
            'before_hash': candidate['base_hash'],
            'after_hash': candidate['content_hash'],
            'event_key': 'candidate-api-approve',
        }
        authorized = await self.request('POST', candidate_url + '/authorize', json=approval)
        self.assertEqual(authorized.status_code, 200, authorized.text)
        authority = authorized.json()['authority']
        revoked = await self.request(
            'POST',
            f'/improvement-edit-authorities/{authority["authority_id"]}/revoke',
            json={'expected_generation': 1, 'event_key': 'candidate-api-revoke'},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(revoked.json()['authority']['status'], 'revoked')

        # Replaying the approval returns the original record instead of granting again.
        replay = await self.request('POST', candidate_url + '/authorize', json=approval)
        self.assertEqual(replay.json()['authority'], authority)
        listed = (await self.request('GET', OWNER_LIST)).json()['candidates'][0]
        self.assertEqual(listed['edit_authority']['status'], 'revoked')
        self.assertEqual(listed['semantic_status'], 'unreviewed')

    async def test_foreign_scope_and_off_policy_do_not_refresh_permissions(self):
        candidate = await self.staged()
        foreign_review = await self.request(
            'POST',
            f'{CANDIDATES}/{candidate["candidate_id"]}/review?brain=other',
            json={},
        )
        self.assertEqual(foreign_review.status_code, 403, foreign_review.text)
        self.assets.set_policy(
            self.scaffold.owner, 'off', expected_version=0, event_key='api-policy-off'
        )
        # With the policy off, the same event replays but a new one is refused.
        replay = await self.request('POST', CANDIDATES, json=self.stage_body())
        self.assertEqual(replay.status_code, 201, replay.text)
        self.assertEqual(replay.json()['candidate'], candidate)
        new_stage = await self.request(
            'POST', CANDIDATES, json=self.stage_body('new-stage-while-off')
        )
        self.assertEqual(new_stage.status_code, 403, new_stage.text)

    # Cancellation

    async def test_repeated_http_cancel_and_shutdown_retain_complete_real_write(self):
        first_write_started = threading.Event()
        release_write = threading.Event()
        real_write = self.assets.blobs.write
        completed_writes = []

        def write_holding_the_first(*args):
            if not first_write_started.is_set():
                first_write_started.set()
                if not release_write.wait(10):
                    raise RuntimeError('test did not release write')
            written = real_write(*args)
            completed_writes.append(written)
            return written

        with patch.object(self.assets.blobs, 'write', side_effect=write_holding_the_first):
            stage = asyncio.create_task(self.request('POST', CANDIDATES, json=self.stage_body()))
            self.assertTrue(await asyncio.to_thread(first_write_started.wait, 5))
            stage.cancel()
            await asyncio.sleep(0.02)
            stage.cancel()
            shutdown = asyncio.create_task(self.operations.close())
            await asyncio.sleep(0.03)
            self.assertFalse(
                stage.done(), 'HTTP cancellation must retain the actual SQL/blob write'
            )
            self.assertFalse(shutdown.done(), 'Shutdown must join the retained write')
            release_write.set()
            with self.assertRaises(asyncio.CancelledError):
                await stage
            await shutdown
        self.assertEqual(
            len(self.scaffold.records.list(self.scaffold.owner, 'experiment-owner')), 1
        )
        self.assertGreaterEqual(len(completed_writes), 3)
        self.assertFalse(self.operations._operations)
        with self.assertRaises(RuntimeError):
            await self.operations.run(lambda: self.fail('Closed operations must not run'))


if __name__ == '__main__':
    unittest.main()
