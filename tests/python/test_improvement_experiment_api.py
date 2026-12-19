"""Experiment HTTP routes: owner gate first, bounded request bodies, cold history reads.

Every dependency the routes may call records its name and thread, so the tests can see
what ran, in what order, and whether blocking work left the event loop.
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

import improvement_store as IM
from improvement_trial_service import OwnerTrialService
from improvement_experiment_service import ExperimentService
import test_improvement_experiment_lineage as lineage_fixture

if importlib.util.find_spec('improvement_experiment_api'):
    import improvement_experiment_api as API
else:
    API = None

EXPERIMENT_ROUTE = '/improvement-experiments/association-experiment'
TOO_LARGE_BODY = b' ' * (2 * 1024 * 1024 + 1)
DEEPLY_NESTED_BODY = b'{"value":' + b'[' * 40 + b'0' + b']' * 40 + b'}'


def _forbid(target, attribute, message):
    return patch.object(target, attribute, side_effect=AssertionError(message))


class ExperimentApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(API, 'Owner experiment API is absent')
        self.lineage = lineage_fixture.LineageTests()
        self.lineage.setUp()
        self.addCleanup(self.lineage.doCleanups)
        self.plans_fixture = self.lineage.h
        self.assets = self.lineage.assets
        self.owner = self.lineage.owner

        # (dependency name, thread id) for every dependency call, in order.
        self.calls = []
        self.loop_thread = threading.get_ident()

        self.trials = OwnerTrialService(self.plans_fixture.host)
        self.addAsyncCleanup(self.trials.close)
        self.service = ExperimentService(self.plans_fixture.plans(), self.trials)
        self.addAsyncCleanup(self.service.close)

        self.app = FastAPI()
        dependencies = API.ExperimentApiDeps(
            read_store=self.read_store,
            resolve_brain=self.resolve_brain,
            owner_session=self.owner_session,
            service=self.service_factory,
        )
        API.register(self.app, dependencies)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://test'
        )
        self.addAsyncCleanup(self.client.aclose)

    def note(self, dependency):
        self.calls.append((dependency, threading.get_ident()))

    def called(self):
        return [dependency for dependency, _ in self.calls]

    def owner_session(self, request):
        self.note('owner')
        if request.cookies.get('owner') != 'yes':
            return JSONResponse({'ok': False, 'reason': 'owner_session_required'}, status_code=403)

    def resolve_brain(self, value):
        self.note('brain')
        known = {'brain': self.owner.brain_id, 'other': self.plans_fixture.f.other.brain_id}
        if value in known:
            return known[value]
        raise ValueError('unknown_brain')

    def read_store(self):
        self.note('read')
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def service_factory(self):
        self.note('service')
        return self.service

    async def request(self, method, path, **kwargs):
        """Send a request carrying the owner cookie."""
        headers = {'cookie': 'owner=yes', **kwargs.pop('headers', {})}
        return await self.client.request(method, path, headers=headers, **kwargs)

    async def test_account_owner_gate_precedes_content_body_file_path_brain_and_all_factories(self):
        # No owner cookie: an API token is not enough, and nothing past the gate runs.
        unauthenticated = (
            ('POST', EXPERIMENT_ROUTE + '/cancel?brain=invalid'),
            ('GET', '/improvement-experiments'),
        )
        for method, path in unauthenticated:
            self.calls.clear()
            response = await self.client.request(
                method,
                path,
                content=b'not json',
                headers={'authorization': 'Bearer full-api-token'},
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(self.calls, [('owner', self.loop_thread)])

    async def test_metadata_get_is_cold_and_omits_canonical_root(self):
        with (
            _forbid(self.assets.blobs, 'read', 'Metadata cannot decrypt'),
            _forbid(self.plans_fixture.host, '_snapshot_observe', 'Metadata cannot observe'),
        ):
            listing = await self.request('GET', '/improvement-experiments')
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual(len(listing.json()['experiments']['items']), 1)
            detail = await self.request('GET', EXPERIMENT_ROUTE)
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()['experiment']['authority_status'], 'not_checked')
        self.assertNotIn('service', self.called())
        self.assertNotIn(self.owner.brain_id, listing.text + detail.text)
        # Only the owner check runs on the loop; store reads go to a worker thread.
        self.assertTrue(
            all(thread != self.loop_thread for name, thread in self.calls if name != 'owner')
        )

    async def test_closed_duplicate_deep_and_oversized_content_body_reject_before_service(self):
        bad_bodies = (
            (b'{"expected_generation":1,"expected_generation":2}', 400),
            (b'{"cell_position":0,"event_key":"arbitrary-slot"}', 400),
            (DEEPLY_NESTED_BODY, 400),
            (TOO_LARGE_BODY, 413),
        )
        for body, expected_status in bad_bodies:
            self.calls.clear()
            response = await self.request('POST', EXPERIMENT_ROUTE + '/next', content=body)
            self.assertEqual(response.status_code, expected_status, response.text)
            self.assertNotIn('service', self.called())

    async def test_foreign_brain_cannot_read_or_halt_same_identifier(self):
        read = await self.request('GET', EXPERIMENT_ROUTE + '?brain=other')
        self.assertEqual(read.status_code, 403)
        stop_body = {
            'expected_generation': self.lineage.frozen['generation'],
            'event_key': 'cross-brain-api-stop',
        }
        stopped = await self.request(
            'POST', EXPERIMENT_ROUTE + '/cancel?brain=other', json=stop_body
        )
        self.assertEqual(stopped.status_code, 403)

    async def test_real_report_publication_and_cold_history_survive_halt(self):
        report_body = {
            'comparison_id': self.lineage.comparison['id'],
            'expected_generation': self.lineage.frozen['generation'],
            'event_key': 'api-incomplete-report',
        }
        published = await self.request('POST', EXPERIMENT_ROUTE + '/report', json=report_body)
        self.assertEqual(published.status_code, 200, published.text)
        report = published.json()['result']

        self.plans_fixture.plans().select(
            self.owner,
            'association-experiment',
            'keep_base',
            ordinal=None,
            expected_generation=report['generation'],
            event_key='stop-after-api-report',
        )
        # After the stop, the report still reads back from history without the service.
        self.calls.clear()
        history = await self.request(
            'GET', '/improvement-comparison-reports/' + report['report_id']
        )
        self.assertEqual(history.status_code, 200, history.text)
        self.assertFalse(history.json()['report']['summary']['complete'])
        self.assertNotIn('service', self.called())
        self.assertNotIn(self.owner.brain_id, json.dumps(history.json()))


if __name__ == '__main__':
    unittest.main()
