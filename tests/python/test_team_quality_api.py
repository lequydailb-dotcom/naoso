"""HTTP routes the owner uses for opt-in quality contracts and read-only usage (fake engines only)."""

from _paths import ROOT, SERVER  # noqa: F401
import os
import asyncio
import tempfile
import unittest
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-quality-api-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-quality-brain-'))
OTHER = Path(tempfile.mkdtemp(prefix='naota-quality-other-'))
(BRAIN / 'agents').mkdir()
for member in ('leader', 'maker'):
    card = f'---\nname: {member}\nrole: Helper\n---\nStay in scope.\n'
    (BRAIN / 'agents' / f'{member}.md').write_text(card, encoding='utf-8')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

OBSERVE_POLICY = {'enabled': True, 'limit_migration': 'observe'}
OWNER_CONFIRM = [{'kind': 'owner_confirm', 'target': 'message'}]


def fake_engine_returning(reply, model='fake-model'):
    """An engine_for replacement whose run() answers with `reply` at once."""

    def engine_for(team, key, role):
        async def run(request):
            return dict(reply)

        return 'fake', model, run

    return engine_for


class QualityRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url='http://127.0.0.1:8080')
        main._TEAM_API.deps.spawn = lambda coro: coro.close() if hasattr(coro, 'close') else None
        main._TEAM_API.deps.notify = lambda *args: None

    def setUp(self):
        created = self.client.post(
            f'/teams?brain={BRAIN}',
            json={'name': self.id(), 'members': ['leader', 'maker'], 'leader_slug': 'leader'},
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.team = created.json()['team']
        self.team_path = f'/teams/{self.team["team_id"]}'
        self.own_brain = f'?brain={BRAIN}'

    # Small helpers so each test reads as a list of requests.
    def url(self, suffix='', brain_query=None):
        return self.team_path + suffix + (brain_query or self.own_brain)

    def put_policy(self, body, brain_query=None):
        return self.client.put(self.url('/quality-policy', brain_query), json=body)

    def maker_key(self):
        return next(m['agent_key'] for m in self.team['members'] if m['slug'] == 'maker')

    def assertStatus(self, response, code):
        self.assertEqual(response.status_code, code, response.text)

    def test_policy_starts_off_and_only_observes_cost(self):
        current = self.client.get(self.url('/quality-policy'))
        self.assertStatus(current, 200)
        self.assertFalse(current.json()['policy']['enabled'])
        saved = self.put_policy(dict(OBSERVE_POLICY, reference_usd=0.01))
        self.assertStatus(saved, 200)
        self.assertEqual(saved.json()['policy']['cost_behavior'], 'observe_only')
        team_view = self.client.get(self.url()).json()['team']
        self.assertTrue(team_view['quality_policy']['enabled'])

    def test_bad_policy_values_are_rejected(self):
        for bad_reference in (-1, 'NaN', 'Infinity', True):
            self.assertStatus(
                self.put_policy(dict(OBSERVE_POLICY, reference_usd=bad_reference)), 400
            )
        self.assertStatus(self.put_policy({'cost_behavior': 'stop'}), 400)

    def test_template_has_versions(self):
        template_url = self.url('/acceptance-template')
        self.assertIsNone(self.client.get(template_url).json()['template'])
        body = {'expected_version': 0, 'criteria': OWNER_CONFIRM}
        first_save = self.client.put(template_url, json=body)
        self.assertStatus(first_save, 200)
        self.assertEqual(first_save.json()['template']['version'], 1)
        # Saving again against version 0 is now stale.
        self.assertStatus(self.client.put(template_url, json=body), 409)

    def test_other_brain_cannot_see_or_change_the_team(self):
        other_brain = f'?brain={OTHER}'
        for suffix in ('quality-policy', 'acceptance-template', 'usage'):
            self.assertStatus(self.client.get(self.url('/' + suffix, other_brain)), 404)
        self.assertStatus(self.put_policy(dict(OBSERVE_POLICY), other_brain), 404)

    def test_usage_is_read_only_and_scoped_to_team_tasks(self):
        usage = self.client.get(self.url('/usage'))
        self.assertStatus(usage, 200)
        self.assertEqual(usage.json()['usage']['cost_behavior'], 'observe_only')
        self.assertStatus(self.client.get(self.url('/tasks/not-this-team/usage')), 404)

    def test_fallback_job_waits_for_owner_decision_tied_to_version(self):
        api = main._TEAM_API
        spawned = []
        saved_spawn, saved_engine = api.deps.spawn, api.deps.engine_for
        api.deps.spawn = spawned.append
        api.deps.engine_for = fake_engine_returning(
            {'text': 'A completed draft for owner review.', 'tokens_in': 2, 'tokens_out': 3}
        )
        try:
            self.assertStatus(self.put_policy(dict(OBSERVE_POLICY, reference_usd=0)), 200)
            posted = self.client.post(
                self.url('/messages'),
                json={
                    'text': 'Prepare a draft.',
                    'as_job': True,
                    'mentions': [self.maker_key()],
                    'client_msg_id': 'quality-fallback',
                },
            )
            self.assertStatus(posted, 200)
            task_id = posted.json()['task_id']

            async def run_everything():
                await api.runner().dispatch_once(wait=True)
                while spawned:
                    pending = spawned.pop(0)
                    if asyncio.iscoroutine(pending):
                        await pending
                await api.runner().wait_jobs()

            asyncio.run(run_everything())
            acceptance_path = f'/tasks/{task_id}/acceptance'
            acceptance = self.client.get(self.url(acceptance_path)).json()['acceptance']
            self.assertEqual(acceptance['status'], 'review', acceptance)
            self.assertNotEqual(api.deps.task_store().get_task(task_id)['status'], 'done')

            decide_url = self.url(acceptance_path + '/decide')
            bare_decision = {
                'decision': 'accept',
                'revision': acceptance['revision'],
                'round': acceptance['rounds'],
            }
            # Without the contract version and output hash the decision is refused.
            self.assertStatus(self.client.post(decide_url, json=bare_decision), 409)
            bound_decision = dict(
                bare_decision,
                contract_version=acceptance['contract_version'],
                output_manifest_hash=acceptance['output_manifest_hash'],
                decision_key='owner-click-one',
            )
            self.assertStatus(self.client.post(decide_url, json=bound_decision), 200)
            # The same click sent twice is idempotent.
            self.assertStatus(self.client.post(decide_url, json=bound_decision), 200)
            self.assertEqual(api.deps.task_store().get_task(task_id)['status'], 'done')
        finally:
            for pending in spawned:
                if hasattr(pending, 'close'):
                    pending.close()
            api.deps.spawn, api.deps.engine_for = saved_spawn, saved_engine

    def test_old_style_decision_without_snapshot_still_works(self):
        runner = main._TEAM_API.runner()
        saved_engine = runner.engine_for
        runner.engine_for = fake_engine_returning(
            {'text': 'Legacy draft', 'tokens_in': 1, 'tokens_out': 1}, model='fake'
        )
        try:
            team_id = self.team['team_id']
            task_id = runner.submit(
                team_id,
                'Prepare legacy draft',
                as_job=True,
                mentions=[self.maker_key()],
                client_msg_id='legacy-draft',
            )['task_id']
            runner.set_acceptance(team_id, task_id, OWNER_CONFIRM)

            async def run_job():
                await runner.dispatch_once(wait=True)
                await runner.wait_jobs()

            asyncio.run(run_job())
            acceptance_path = f'/tasks/{task_id}/acceptance'
            acceptance = self.client.get(self.url(acceptance_path)).json()['acceptance']
            self.assertEqual(acceptance['status'], 'review', acceptance)
            decided = self.client.post(
                self.url(acceptance_path + '/decide'),
                json={
                    'decision': 'accept',
                    'revision': acceptance['revision'],
                    'round': acceptance['rounds'],
                },
            )
            self.assertStatus(decided, 200)
        finally:
            runner.engine_for = saved_engine


if __name__ == '__main__':
    unittest.main()
