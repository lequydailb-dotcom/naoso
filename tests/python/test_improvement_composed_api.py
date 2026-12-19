"""Creating an experiment over the owner's HTTP route keeps the reserved compose policy.

Only the experiment definition is written; no native work, call or trial follows.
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
SIDE_EFFECT_TABLES = ('agent_calls', 'improvement_trials')
EXPECTED_POLICY = {'id': 'paired-skill-v1', 'version': 1, 'multiple_tests': 3}


class ComposedApiTests(unittest.IsolatedAsyncioTestCase):
    def build_app(self, plan_tests):
        trials = OwnerTrialService(plan_tests.host)
        experiments = ExperimentService(plan_tests.plans(), trials)
        self.addAsyncCleanup(trials.close)
        self.addAsyncCleanup(experiments.close)
        app = FastAPI()
        dependencies = ExperimentApiDeps(
            read_store=lambda: plan_tests.assets,
            resolve_brain=lambda brain: plan_tests.owner.brain_id,
            owner_session=lambda request: None,
            service=lambda: experiments,
        )
        register(app, dependencies)
        return app

    def experiments_table_entry(self, store):
        with closing(store._conn()) as connection:
            return connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='improvement_experiments'"
            ).fetchone()

    def stored_definition(self, store):
        with closing(store._conn()) as connection:
            raw = connection.execute(
                'SELECT definition_json FROM improvement_experiments'
            ).fetchone()[0]
        return json.loads(raw)

    async def test_actual_http_create_reserves_three_and_rejects_an_additional_budget_knob(self):
        plan_tests = plans_fixture.ComparisonPlanTests()
        plan_tests.setUp()
        self.addCleanup(plan_tests.doCleanups)
        app = self.build_app(plan_tests)

        body = {
            **plan_tests.request(candidate_policy='two_proposals_and_one_compose'),
            'event_key': 'owner-http-reserved-composed-policy',
        }
        counts_before = tuple(plan_tests.count(table) for table in SIDE_EFFECT_TABLES)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            # multiple_tests is fixed by the policy; the caller may not set it.
            rejected = await client.post(CREATE_ROUTE, json={**body, 'multiple_tests': 3})
            self.assertEqual(rejected.status_code, 400)
            self.assertIsNone(
                self.experiments_table_entry(plan_tests.store),
                'Invalid HTTP request must not even migrate the released fixture schema',
            )
            accepted = await client.post(CREATE_ROUTE, json=body)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertTrue(accepted.json()['ok'])

        self.assertEqual(
            self.stored_definition(plan_tests.store)['decision_policy'], EXPECTED_POLICY
        )
        counts_after = tuple(plan_tests.count(table) for table in SIDE_EFFECT_TABLES)
        self.assertEqual(counts_after, counts_before)
        self.assertEqual(plan_tests.count('improvement_compose_authorizations'), 0)
        self.assertEqual(plan_tests.count('improvement_operations'), 0)


if __name__ == '__main__':
    unittest.main()
