"""HTTP routes for the owner's skill candidates, driven through a real ASGI client.

Three promises are checked: the owner check runs before anything else, a cold read neither
decrypts a blob nor builds the operations pool, and a request cancelled halfway still lets its
encrypted write finish in full.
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

API = None
if importlib.util.find_spec('improvement_candidate_api'):
    import improvement_candidate_api as API

CANDIDATES = '/improvement-candidates'
OWNER_LIST = CANDIDATES + '?experiment_id=experiment-owner'
BASELINE_REVIEW = '/improvement-candidate-baselines/experiment-owner/review'
EXPERIMENT = 'experiment-owner'
NESTED_TOO_DEEP = b'{"value":' + b'[' * 40 + b'0' + b']' * 40 + b'}'
ONE_BYTE_OVER_LIMIT = b' ' * (2 * 1024 * 1024 + 1)

# Bodies refused before the write store or the operations pool is ever asked for.
REFUSED_BODIES = (
    (b'{"experiment_id":"x","experiment_id":"y"}', 400),
    (NESTED_TOO_DEEP, 400),
    (b'{"actor":"pretend-owner"}', 400),
    (ONE_BYTE_OVER_LIMIT, 413),
)
PATHS_WITH_BAD_QUERY = (
    '/improvement-candidate-contexts?slug=../x',
    '/improvement-candidates?experiment_id=../x',
)


class CandidateApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(API, 'improvement_candidate_api is missing from the server')
        self.scaffold = scaffolds.SkillCandidateTests()
        self.scaffold.setUp()
        self.addCleanup(self.scaffold.doCleanups)
        self.assets = self.scaffold.f.assets
        self.event_loop_thread = threading.get_ident()
        # One (dependency, thread id) pair per dependency a route asked for, in order.
        self.calls = []
        self.operations = API.CandidateOperations()
        self.addAsyncCleanup(self.operations.close)
        deps = API.CandidateApiDeps(
            read_store=self.provide_read_store,
            write_store=self.provide_write_store,
            resolve_brain=self.provide_brain,
            owner_session=self.check_owner,
            operations=self.provide_operations,
            pack_state_dir=lambda: self.scaffold.f.root / 'packs',
        )
        app = FastAPI()
        API.register(app, deps)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        )
        self.addAsyncCleanup(self.client.aclose)

    def record(self, dependency):
        self.calls.append((dependency, threading.get_ident()))

    def dependencies_used(self):
        return [dependency for dependency, _thread in self.calls]

    def check_owner(self, request):
        self.record('owner')
        if request.cookies.get('owner') == 'yes':
            return None
        return JSONResponse({'ok': False, 'reason': 'owner_session_required'}, status_code=403)

    def provide_brain(self, value):
        self.record('brain')
        if value == 'brain':
            return self.scaffold.owner.brain_id
        if value == 'other':
            return self.scaffold.f.other.brain_id
        raise ValueError('unknown_brain')

    def provide_read_store(self):
        self.record('read')
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def provide_write_store(self):
        self.record('write')
        return self.assets

    def provide_operations(self):
        self.record('operations')
        return self.operations

    async def as_owner(self, method, path, **kwargs):
        """Send with the owner cookie, keeping any headers the caller adds."""
        headers = {'cookie': 'owner=yes'}
        headers.update(kwargs.pop('headers', {}))
        return await self.client.request(method, path, headers=headers, **kwargs)

    def stage_body(self, key='candidate-api-stage'):
        return {'experiment_id': EXPERIMENT, 'patch': self.scaffold.patch(), 'event_key': key}

    async def stage_candidate(self):
        reply = await self.as_owner('POST', CANDIDATES, json=self.stage_body())
        self.assertEqual(reply.status_code, 201, reply.text)
        return reply.json()['candidate']

    async def test_owner_check_runs_first_even_for_a_full_api_token(self):
        owner_check_only = [('owner', self.event_loop_thread)]
        # A bearer token is not an owner session; the garbage body is never read.
        bearer = {'authorization': 'Bearer full-api-token'}
        reply = await self.client.post(CANDIDATES, content=b'not json', headers=bearer)
        self.assertEqual(reply.status_code, 403)
        self.assertEqual(self.calls, owner_check_only)
        for path in PATHS_WITH_BAD_QUERY:
            self.calls.clear()
            self.assertEqual((await self.client.get(path)).status_code, 403)
            self.assertEqual(self.calls, owner_check_only)

    async def test_malformed_bodies_are_refused_before_any_write_path(self):
        for body, status in REFUSED_BODIES:
            self.calls.clear()
            reply = await self.as_owner('POST', CANDIDATES, content=body)
            self.assertEqual(reply.status_code, status, reply.text)
            self.assertNotIn('write', self.dependencies_used())
            self.assertNotIn('operations', self.dependencies_used())

    async def test_cold_reads_skip_decryption_and_the_operations_pool(self):
        refuse_decrypt = AssertionError('a cold metadata read decrypted a blob')
        with patch.object(self.assets.blobs, 'read', side_effect=refuse_decrypt):
            contexts = await self.as_owner('GET', '/improvement-candidate-contexts?slug=report')
            self.assertEqual(contexts.status_code, 200, contexts.text)
            self.assertEqual(len(contexts.json()['contexts']['items']), 1)
            listing = await self.as_owner('GET', OWNER_LIST)
            self.assertEqual(listing.json()['candidates'], [])
        self.assertNotIn('operations', self.dependencies_used())
        self.assertNotIn('write', self.dependencies_used())
        # Only the owner check may run on the event loop; store access goes to a worker thread.
        off_loop = [
            thread != self.event_loop_thread for name, thread in self.calls if name != 'owner'
        ]
        self.assertTrue(all(off_loop))

    async def test_baseline_review_returns_the_exact_text_and_refuses_edits(self):
        scaffold = self.scaffold
        target = {'target_id': scaffold.patch()['target_id']}
        reply = await self.as_owner('POST', BASELINE_REVIEW, json=target)
        self.assertEqual(reply.status_code, 200, reply.text)
        review = reply.json()['review']
        self.assertEqual(review['baseline']['text'].encode('utf-8'), scaffold.raw)
        self.assertEqual(review['baseline']['hash'], scaffold.patch()['before_hash'])
        self.assertLessEqual(review['editable_start'], scaffold.start)
        other_brain = await self.as_owner('POST', BASELINE_REVIEW + '?brain=other', json=target)
        self.assertEqual(other_brain.status_code, 403)
        scaffold.f.skill.write_bytes(scaffold.raw + b'changed')
        edited = await self.as_owner('POST', BASELINE_REVIEW, json=target)
        self.assertEqual(edited.status_code, 409)
        scaffold.f.skill.write_bytes(scaffold.raw)

    async def test_stage_review_authorize_then_revoke(self):
        candidate = await self.stage_candidate()
        base_url = f'{CANDIDATES}/{candidate["candidate_id"]}'
        review = await self.as_owner('POST', base_url + '/review', json={})
        self.assertEqual(review.status_code, 200, review.text)
        self.assertEqual(review.json()['review']['after']['hash'], candidate['content_hash'])

        grant = {
            'expected_generation': 1,
            'before_hash': candidate['base_hash'],
            'after_hash': candidate['content_hash'],
            'event_key': 'candidate-api-approve',
        }
        authorized = await self.as_owner('POST', base_url + '/authorize', json=grant)
        self.assertEqual(authorized.status_code, 200, authorized.text)
        authority = authorized.json()['authority']
        revoke_url = f'/improvement-edit-authorities/{authority["authority_id"]}/revoke'
        revoke = {'expected_generation': 1, 'event_key': 'candidate-api-revoke'}
        revoked = await self.as_owner('POST', revoke_url, json=revoke)
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(revoked.json()['authority']['status'], 'revoked')

        # Sending the same grant again hands back the first record, it does not re-grant.
        again = await self.as_owner('POST', base_url + '/authorize', json=grant)
        self.assertEqual(again.json()['authority'], authority)
        row = (await self.as_owner('GET', OWNER_LIST)).json()['candidates'][0]
        self.assertEqual(row['edit_authority']['status'], 'revoked')
        self.assertEqual(row['semantic_status'], 'unreviewed')

    async def test_other_brain_and_policy_off_cannot_start_new_work(self):
        candidate = await self.stage_candidate()
        review_url = f'{CANDIDATES}/{candidate["candidate_id"]}/review?brain=other'
        other_brain = await self.as_owner('POST', review_url, json={})
        self.assertEqual(other_brain.status_code, 403, other_brain.text)
        self.assets.set_policy(
            self.scaffold.owner, 'off', expected_version=0, event_key='api-policy-off'
        )
        # Policy off: the event already recorded still replays, a fresh one does not.
        replayed = await self.as_owner('POST', CANDIDATES, json=self.stage_body())
        self.assertEqual(replayed.status_code, 201, replayed.text)
        self.assertEqual(replayed.json()['candidate'], candidate)
        fresh_body = self.stage_body('new-stage-while-off')
        fresh = await self.as_owner('POST', CANDIDATES, json=fresh_body)
        self.assertEqual(fresh.status_code, 403, fresh.text)

    async def test_cancel_twice_and_shutdown_still_finish_the_real_write(self):
        holding = threading.Event()
        let_go = threading.Event()
        original_write = self.assets.blobs.write
        finished = []

        def hold_first_write(*args):
            if not holding.is_set():
                holding.set()
                if not let_go.wait(10):
                    raise RuntimeError('the test never released the held write')
            result = original_write(*args)
            finished.append(result)
            return result

        with patch.object(self.assets.blobs, 'write', side_effect=hold_first_write):
            request = asyncio.create_task(self.as_owner('POST', CANDIDATES, json=self.stage_body()))
            self.assertTrue(await asyncio.to_thread(holding.wait, 5))
            request.cancel()
            await asyncio.sleep(0.02)
            request.cancel()
            closing = asyncio.create_task(self.operations.close())
            await asyncio.sleep(0.03)
            self.assertFalse(request.done(), 'cancelling the request dropped the SQL/blob write')
            self.assertFalse(closing.done(), 'shutdown did not wait for the held write')
            let_go.set()
            with self.assertRaises(asyncio.CancelledError):
                await request
            await closing
        staged = self.scaffold.records.list(self.scaffold.owner, EXPERIMENT)
        self.assertEqual(len(staged), 1)
        self.assertGreaterEqual(len(finished), 3)
        self.assertFalse(self.operations._operations)
        with self.assertRaises(RuntimeError):
            await self.operations.run(lambda: self.fail('a closed pool ran a job'))


if __name__ == '__main__':
    unittest.main()
