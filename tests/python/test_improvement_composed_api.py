"""The owner's create-experiment route keeps the compose budget the policy reserves.

A successful call writes the experiment definition and nothing else: no native work, no agent
call and no trial.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import closing

import httpx
from fastapi import FastAPI

from improvement_experiment_api import register, ExperimentApiDeps
from improvement_experiment_service import ExperimentService
from improvement_trial_service import OwnerTrialService
import test_improvement_comparison_plans as plans_fixture

CREATE_ROUTE = '/improvement-experiments'
UNTOUCHED_TABLES = ('agent_calls', 'improvement_trials')
RESERVED_POLICY = {'id': 'paired-skill-v1', 'version': 1, 'multiple_tests': 3}
EXPERIMENTS_TABLE = "SELECT 1 FROM sqlite_master WHERE name='improvement_experiments'"


class ComposedApiTests(unittest.IsolatedAsyncioTestCase):
    def plan_fixture(self):
        plans = plans_fixture.ComparisonPlanTests()
        plans.setUp()
        self.addCleanup(plans.doCleanups)
        return plans

    def app_for(self, plans):
        """An ASGI app whose experiment routes sit on top of the fixture's real store."""
        trials = OwnerTrialService(plans.host)
        experiments = ExperimentService(plans.plans(), trials)
        self.addAsyncCleanup(trials.close)
        self.addAsyncCleanup(experiments.close)
        deps = ExperimentApiDeps(
            read_store=lambda: plans.assets,
            resolve_brain=lambda brain: plans.owner.brain_id,
            owner_session=lambda request: None,
            service=lambda: experiments,
        )
        app = FastAPI()
        register(app, deps)
        return app

    def untouched_counts(self, plans):
        return tuple(plans.count(table) for table in UNTOUCHED_TABLES)

    async def test_create_over_http_reserves_three_tests_and_refuses_a_budget_field(self):
        plans = self.plan_fixture()
        app = self.app_for(plans)
        body = plans.request(candidate_policy='two_proposals_and_one_compose')
        body['event_key'] = 'owner-http-reserved-composed-policy'
        before = self.untouched_counts(plans)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        ) as client:
            # The policy fixes multiple_tests; a caller sending it is turned away.
            refused = await client.post(CREATE_ROUTE, json={**body, 'multiple_tests': 3})
            self.assertEqual(refused.status_code, 400)
            with closing(plans.store._conn()) as db:
                table = db.execute(EXPERIMENTS_TABLE).fetchone()
            self.assertIsNone(table, 'a refused request still migrated the fixture schema')
            created = await client.post(CREATE_ROUTE, json=body)
            self.assertEqual(created.status_code, 200, created.text)
            self.assertTrue(created.json()['ok'])

        with closing(plans.store._conn()) as db:
            stored = db.execute('SELECT definition_json FROM improvement_experiments').fetchone()
        self.assertEqual(json.loads(stored[0])['decision_policy'], RESERVED_POLICY)
        self.assertEqual(self.untouched_counts(plans), before)
        self.assertEqual(plans.count('improvement_compose_authorizations'), 0)
        self.assertEqual(plans.count('improvement_operations'), 0)


if __name__ == '__main__':
    unittest.main()
