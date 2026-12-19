"""HTTP routes of experiments: the owner gate comes first, bodies are bounded, history reads cold.

Each dependency a route can call logs its name and the thread it ran on, which shows what ran,
in which order, and whether blocking work stayed off the event loop.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import json
import threading
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from improvement_store import read_existing
from improvement_trial_service import OwnerTrialService
from improvement_experiment_service import ExperimentService
import test_improvement_experiment_lineage as lineage_fixture

api = None
if importlib.util.find_spec('improvement_experiment_api'):
    import improvement_experiment_api as api

EXPERIMENT_ID = 'association-experiment'
ROUTE = f'/improvement-experiments/{EXPERIMENT_ID}'
LISTING = '/improvement-experiments'
OVERSIZED = b' ' * (2 * 1024 * 1024 + 1)
TOO_DEEP = b'{"value":' + b'[' * 40 + b'0' + b']' * 40 + b'}'
BAD_BODIES = [
    (b'{"expected_generation":1,"expected_generation":2}', 400),
    (b'{"cell_position":0,"event_key":"arbitrary-slot"}', 400),
    (TOO_DEEP, 400),
    (OVERSIZED, 413),
]


def refuse(target, attribute, reason):
    return patch.object(target, attribute, side_effect=AssertionError(reason))


class ExperimentApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(api, 'Owner experiment API is absent')
        base = lineage_fixture.LineageTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base = base
        self.harness = base.h
        self.assets, self.owner = base.assets, base.owner

        # One (dependency, thread id) pair per dependency call, in call order.
        self.log = []
        self.loop_thread = threading.get_ident()

        trials = OwnerTrialService(self.harness.host)
        self.addAsyncCleanup(trials.close)
        self.experiments = ExperimentService(self.harness.plans(), trials)
        self.addAsyncCleanup(self.experiments.close)

        app = FastAPI()
        api.register(
            app,
            api.ExperimentApiDeps(
                read_store=self.dep_read_store,
                resolve_brain=self.dep_brain,
                owner_session=self.dep_owner,
                service=self.dep_service,
            ),
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        )
        self.addAsyncCleanup(self.client.aclose)

    # Dependencies handed to the routes

    def record(self, name):
        self.log.append((name, threading.get_ident()))

    def names(self):
        return [name for name, _thread in self.log]

    def dep_owner(self, request):
        self.record('owner')
        if request.cookies.get('owner') == 'yes':
            return None
        return JSONResponse({'ok': False, 'reason': 'owner_session_required'}, status_code=403)

    def dep_brain(self, value):
        self.record('brain')
        brains = {'brain': self.owner.brain_id, 'other': self.harness.f.other.brain_id}
        try:
            return brains[value]
        except KeyError:
            raise ValueError('unknown_brain') from None

    def dep_read_store(self):
        self.record('read')
        return read_existing(self.assets.store.path, self.assets.blobs)

    def dep_service(self):
        self.record('service')
        return self.experiments

    async def owner_call(self, method, path, **options):
        """Send the request with the owner cookie attached."""
        headers = dict(cookie='owner=yes')
        headers.update(options.pop('headers', {}))
        return await self.client.request(method, path, headers=headers, **options)

    def generation(self):
        return self.base.frozen['generation']

    # Tests

    async def test_the_owner_gate_runs_before_body_path_brain_or_any_factory(self):
        # Without the owner cookie an API token does not help, and nothing behind the gate runs.
        for method, path in [('POST', f'{ROUTE}/cancel?brain=invalid'), ('GET', LISTING)]:
            self.log.clear()
            reply = await self.client.request(
                method,
                path,
                content=b'not json',
                headers={'authorization': 'Bearer full-api-token'},
            )
            self.assertEqual(reply.status_code, 403)
            self.assertEqual(self.log, [('owner', self.loop_thread)])

    async def test_metadata_reads_are_cold_and_never_show_the_brain_root(self):
        no_decrypt = refuse(self.assets.blobs, 'read', 'Metadata cannot decrypt')
        no_observe = refuse(self.harness.host, '_snapshot_observe', 'Metadata cannot observe')
        with no_decrypt, no_observe:
            listing = await self.owner_call('GET', LISTING)
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual(len(listing.json()['experiments']['items']), 1)
            detail = await self.owner_call('GET', ROUTE)
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()['experiment']['authority_status'], 'not_checked')
        self.assertNotIn('service', self.names())
        self.assertNotIn(self.owner.brain_id, listing.text + detail.text)
        # Only the owner check stays on the loop; reading the store happens on a worker thread.
        off_loop = [thread != self.loop_thread for name, thread in self.log if name != 'owner']
        self.assertTrue(all(off_loop))

    async def test_duplicate_unknown_deep_or_huge_bodies_are_refused_before_the_service(self):
        for body, status in BAD_BODIES:
            self.log.clear()
            reply = await self.owner_call('POST', f'{ROUTE}/next', content=body)
            self.assertEqual(reply.status_code, status, reply.text)
            self.assertNotIn('service', self.names())

    async def test_another_brain_can_neither_read_nor_stop_the_same_id(self):
        looked = await self.owner_call('GET', f'{ROUTE}?brain=other')
        self.assertEqual(looked.status_code, 403)
        halt = {'expected_generation': self.generation(), 'event_key': 'cross-brain-api-stop'}
        halted = await self.owner_call('POST', f'{ROUTE}/cancel?brain=other', json=halt)
        self.assertEqual(halted.status_code, 403)

    async def test_a_published_report_still_reads_from_history_after_a_stop(self):
        body = {
            'comparison_id': self.base.comparison['id'],
            'expected_generation': self.generation(),
            'event_key': 'api-incomplete-report',
        }
        reply = await self.owner_call('POST', f'{ROUTE}/report', json=body)
        self.assertEqual(reply.status_code, 200, reply.text)
        report = reply.json()['result']

        self.harness.plans().select(
            self.owner,
            EXPERIMENT_ID,
            'keep_base',
            ordinal=None,
            expected_generation=report['generation'],
            event_key='stop-after-api-report',
        )
        # Once stopped, the report is read back from history with no service at all.
        self.log.clear()
        past = await self.owner_call(
            'GET', f"/improvement-comparison-reports/{report['report_id']}"
        )
        self.assertEqual(past.status_code, 200, past.text)
        payload = past.json()
        self.assertFalse(payload['report']['summary']['complete'])
        self.assertNotIn('service', self.names())
        self.assertNotIn(self.owner.brain_id, json.dumps(payload))


if __name__ == '__main__':
    unittest.main()
