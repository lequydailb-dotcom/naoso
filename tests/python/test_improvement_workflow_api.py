"""The owner's HTTP controls for improvement experiments, exercised against the real services.

Each control has to turn away a bearer token or a foreign brain before reading the body or
creating a service. Looking at history (preparations, operations, semantic receipts) has to stay
cold: nothing is decrypted, no source is captured and no native probe runs.

test_improvement_view_api.py reuses `WorkflowApiTests.mount` and the request helpers defined
here, so those method names and the attributes they set form a contract with that file.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

import improvement_experiment_api as API
import improvement_store as IM
from improvement_experiment_service import ExperimentService
from improvement_trial_service import OwnerTrialService
import test_improvement_preparation as fixtures
import test_improvement_preparation_execution as execution
import test_improvement_proposals as roles


EXPERIMENT = 'association-experiment'
EXPERIMENT_PATH = f'/improvement-experiments/{EXPERIMENT}'
NEW_CONTROLS = (
    'preparation-freeze',
    'preparation-next',
    'preparation-complete',
    'propose',
    'semantic-review',
    'semantic-arbitrate',
    'semantic-evidence',
)
# Fields a caller could add to skip the native steps; the closed request body rejects each one.
SMUGGLED_FIELDS = {
    'event_key': 'caller-minted-native-proof',
    'expected_generation': 1,
    'ready': True,
    'native_verdict': 'pass',
    'cell_position': 0,
    'capability_hash': 'a' * 64,
}
ENGINE_OK = {'supported': True, 'capability_hash': 'c' * 64}
TRIAL_VERIFY = 'improvement_preparation.ClaudeTrialAdapter.verify'
ROLE_VERIFY = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'
OWNER_ARBITRATION_COUNT = (
    "SELECT count(*) FROM improvement_events WHERE operation='semantic_owner_arbitration'"
)


def must_not_call(target, attribute, message):
    """Replace target.attribute with something that fails, to prove the path never uses it."""
    return patch.object(target, attribute, side_effect=AssertionError(message))


def owner_decides_reply(summary, rationale, candidate_id):
    """What a reviewer answers when it hands the call to the owner."""
    finding = {
        'kind': 'uncertainty',
        'verdict': 'owner_required',
        'rationale': rationale,
        'source_refs': [{'kind': 'candidate', 'id': candidate_id}],
    }
    return IM._json(
        {'version': 1, 'verdict': 'owner_required', 'summary': summary, 'findings': [finding]}
    )


def stored_experiment(case):
    return case.f.plans.records.get(case.owner, EXPERIMENT)


def acl_only(real):
    """A side effect that lets only the Windows ACL commands through to the real function."""

    def gate(*args, **kwargs):
        return execution._acl_only(real, *args, **kwargs)

    return gate


class WorkflowApiTests(unittest.IsolatedAsyncioTestCase):
    factory = execution.PreparationExecutionTests.factory

    def setUp(self):
        self.f = fixtures.PreparationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        # The fixture blocks native, auth and model commands. The real scratch workspace still
        # needs its Windows ACL commands, so those alone are let through.
        self.enterContext(patch('subprocess.run', side_effect=acl_only(execution._REAL_RUN)))
        self.enterContext(patch('subprocess.Popen', side_effect=acl_only(execution._REAL_POPEN)))
        self.owner = self.f.owner
        self.assets = self.f.assets
        self.host = self.f.host
        usage = self.f.f.f.root / 'workflow-api-usage'
        usage.mkdir()
        redirects = {
            (execution.US, '_PATH'): usage / 'usage.json',
            (execution.US, '_EVENTS_PATH'): usage / 'events.jsonl',
            (execution.US, '_TELEMETRY_ERRORS'): {},
            (execution.UI, '_EVENTS_PATH'): usage / 'events.jsonl',
            (execution.UI, 'DB_PATH'): usage / 'index.db',
            (execution.UI, '_claude_dir'): lambda: str(usage / 'empty-native'),
            (execution.UI, '_codex_dir'): lambda: str(usage / 'empty-codex'),
        }
        for (module, attribute), replacement in redirects.items():
            self.enterContext(patch.object(module, attribute, replacement))
        self.mount()

    # ---- borrowed by test_improvement_view_api.py: keep names and attributes ----

    def mount(self):
        self.owner_calls = []
        self.factory_calls = []
        self.loop_thread = threading.get_ident()
        self.trial_service = OwnerTrialService(self.host)
        self.addAsyncCleanup(self.trial_service.close)
        self.service = ExperimentService(self.f.plans, self.trial_service)
        self.addAsyncCleanup(self.service.close)
        self.trials = self.service.trials
        self.app = FastAPI()
        deps = API.ExperimentApiDeps(
            read_store=self.read_store,
            resolve_brain=self.resolve_brain,
            owner_session=self.owner_session,
            service=self.service_factory,
        )
        API.register(self.app, deps)
        transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(transport=transport, base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)

    def owner_session(self, request):
        self.owner_calls.append(threading.get_ident())
        if request.cookies.get('owner') == 'yes':
            return None
        return JSONResponse({'ok': False, 'reason': 'owner_session_required'}, status_code=403)

    def service_factory(self):
        self.factory_calls.append(('service', threading.get_ident()))
        return self.service

    def read_store(self):
        self.factory_calls.append(('read', threading.get_ident()))
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def resolve_brain(self, brain):
        self.factory_calls.append(('brain', threading.get_ident()))
        if brain == 'brain':
            return self.owner.brain_id
        return self.f.f.f.other.brain_id

    async def request(self, method, path, **kwargs):
        owner_cookie = {'cookie': 'owner=yes'}
        return await self.client.request(method, path, headers=owner_cookie, **kwargs)

    async def post(self, action, **data):
        return await self.request('POST', f'{EXPERIMENT_PATH}/{action}', json=data)

    def expect_ok(self, response):
        self.assertEqual(response.status_code, 200, response.text)

    # ---- helpers used only in this class ----

    def service_was_built(self):
        return any(label == 'service' for label, _thread in self.factory_calls)

    def park_trial_before_engine(self, runner):
        """Plug in the execution fixture adapter, whose worker waits before the engine marker."""
        self.closed = False
        self.starts = 0
        self.pause_before_start = True
        self.start_entered = asyncio.Event()
        self.start_release = asyncio.Event()
        runner.adapter_factory = self.factory

    async def launch_parked_trial(self, event_key):
        with patch(TRIAL_VERIFY, return_value=ENGINE_OK):
            response = await self.post(
                'preparation-next', expected_generation=2, event_key=event_key
            )
        self.expect_ok(response)
        trial_id = response.json()['result']['trial_id']
        self.admitted = type('Identity', (), {'trial_id': trial_id})()
        await asyncio.wait_for(self.start_entered.wait(), 10)
        return trial_id

    async def freeze(self, event_key):
        return await self.post('preparation-freeze', expected_generation=1, event_key=event_key)

    async def stop(self, generation, event_key):
        return await self.post('cancel', expected_generation=generation, event_key=event_key)

    # ---- tests ----

    async def test_token_is_refused_before_brain_body_or_service_for_each_control(self):
        token_header = {'authorization': 'Bearer synthetic-full-token'}
        for action in NEW_CONTROLS:
            self.factory_calls.clear()
            response = await self.client.post(
                f'/improvement-experiments/invalid/{action}?brain=foreign',
                content=b'invalid',
                headers=token_header,
            )
            self.assertEqual(response.status_code, 403, action)
            self.assertEqual(self.factory_calls, [])
        # One owner check per control, each on the event loop thread.
        self.assertEqual(self.owner_calls, [self.loop_thread] * len(NEW_CONTROLS))

    async def test_smuggled_native_fields_are_refused_before_any_service_exists(self):
        for action in NEW_CONTROLS:
            self.factory_calls.clear()
            response = await self.post(action, **SMUGGLED_FIELDS)
            self.assertEqual(response.status_code, 400, (action, response.text))
            self.assertFalse(self.service_was_built())

    async def test_freeze_is_a_true_compare_and_swap_hidden_from_other_brains(self):
        replay_key = 'http-freeze-real-preparation'
        frozen = await self.freeze(replay_key)
        self.expect_ok(frozen)
        frozen_result = frozen.json()['result']
        self.assertEqual(frozen_result['cell_count'], 1)
        self.assertEqual(frozen_result['generation'], 2)
        # Reusing the key replays; a fresh key at the old generation loses the swap.
        self.assertEqual((await self.freeze(replay_key)).json(), frozen.json())
        late = await self.freeze('http-stale-freeze-preparation')
        self.assertEqual(late.status_code, 409)
        other_brain = await self.request('GET', f'{EXPERIMENT_PATH}/preparation?brain=other')
        self.assertEqual(other_brain.status_code, 403)
        self.assertTrue(all(thread != self.loop_thread for _label, thread in self.factory_calls))

        stopped = await self.stop(2, 'http-stop-before-freeze-replay')
        self.expect_ok(stopped)
        with must_not_call(self.assets.blobs, 'read', 'Stop replay cannot decrypt'):
            replay_after_stop = await self.freeze(replay_key)
        self.expect_ok(replay_after_stop)
        self.assertEqual(replay_after_stop.json(), frozen.json())

        # After a restart the record still answers the replay, and new native work is refused.
        fresh_trials = OwnerTrialService(self.host)
        self.addAsyncCleanup(fresh_trials.close)
        self.service = ExperimentService(self.f.plans, fresh_trials)
        self.addAsyncCleanup(self.service.close)
        with must_not_call(self.assets.blobs, 'read', 'Restart replay cannot decrypt'):
            replay_after_restart = await self.freeze(replay_key)
            proposal = await self.post(
                'propose', expected_generation=2, event_key='http-no-new-native-work-after-stop'
            )
        self.assertEqual(replay_after_restart.json(), frozen.json())
        self.assertEqual(proposal.status_code, 409)

    async def test_history_reads_build_no_execution_and_decrypt_nothing(self):
        self.f.freeze()
        self.factory_calls.clear()
        with (
            must_not_call(self.assets.blobs, 'read', 'Cold history cannot decrypt'),
            must_not_call(self.host, '_snapshot_observe', 'Cold history cannot capture'),
            must_not_call(self.service.execution, 'guard', 'Cold history cannot probe'),
        ):
            preparation = await self.request('GET', f'{EXPERIMENT_PATH}/preparation')
            operations = await self.request('GET', f'{EXPERIMENT_PATH}/operations')
            unknown_operation = await self.request('GET', '/improvement-operations/missing')
            unknown_history = await self.request(
                'GET', '/improvement-candidates/missing/semantic-history'
            )
        self.expect_ok(preparation)
        self.assertEqual(len(preparation.json()['preparations']), 1)
        self.assertEqual(operations.json()['operations'], [])
        self.assertEqual(unknown_operation.status_code, 403)
        self.assertEqual(unknown_history.status_code, 403)
        self.assertFalse(self.service_was_built())
        responses = (preparation, operations, unknown_operation, unknown_history)
        self.assertNotIn(self.owner.brain_id, ''.join(response.text for response in responses))

    async def test_next_step_runs_on_the_real_trial_supervisor_and_stop_drains_it(self):
        self.f.freeze()
        self.park_trial_before_engine(self.trial_service.tasks.runner)
        trial_id = await self.launch_parked_trial('http-real-preparation-next')
        # The worker waits before its durable engine marker. The stop has to end that real,
        # owned lifetime rather than some mocked start or readiness hook.
        stopped = await self.stop(2, 'http-cancel-preparation-worker')
        self.expect_ok(stopped)
        self.assertEqual(stopped.json()['result']['current']['phase'], 'cancelled')
        self.assertTrue(self.closed)
        self.assertEqual(self.starts, 0)
        self.assertNotIn((self.owner.brain_id, trial_id), self.service.tasks._tasks)
        with (
            must_not_call(self.assets.blobs, 'read', 'Admission replay cannot decrypt'),
            must_not_call(self.service.tasks, 'start', 'Replay cannot redispatch'),
        ):
            replay = await self.post(
                'preparation-next', expected_generation=2, event_key='http-real-preparation-next'
            )
        self.expect_ok(replay)
        replay_result = replay.json()['result']
        self.assertEqual(replay_result['trial_id'], trial_id)
        self.assertEqual(replay_result['status'], 'cancelled')

    async def test_complete_waits_for_and_seals_the_real_baseline_result(self):
        frozen = await self.freeze('http-freeze-before-complete')
        self.expect_ok(frozen)
        self.park_trial_before_engine(self.service.tasks.runner)
        trial_id = await self.launch_parked_trial('http-start-before-complete')
        in_flight = self.service.tasks._tasks[(self.owner.brain_id, trial_id)][1]

        async def complete(event_key):
            return await self.post(
                'preparation-complete', expected_generation=2, event_key=event_key
            )

        premature = await complete('http-complete-before-terminal-result')
        self.assertEqual(premature.status_code, 409)
        self.start_release.set()
        await self.service.tasks._join(in_flight)
        self.assertEqual(self.trials.get(self.owner, trial_id)['status'], 'completed')
        completed = await complete('http-complete-after-terminal-result')
        self.expect_ok(completed)
        sealed = completed.json()['result']
        self.assertEqual(sealed['phase'], 'proposing')
        self.assertEqual(sealed['result_refs'][0]['trial_id'], trial_id)
        self.assertEqual(self.starts, 1)
        self.assertTrue(self.closed)


class RoleWorkflowApiTests(unittest.IsolatedAsyncioTestCase):
    prepare = roles.ProposalTests.prepare
    factory = roles.ProposalTests.factory
    adapter = roles.ProposalTests.adapter
    body_patch = roles.ProposalTests.body_patch
    mount = WorkflowApiTests.mount
    owner_session = WorkflowApiTests.owner_session
    service_factory = WorkflowApiTests.service_factory
    read_store = WorkflowApiTests.read_store
    resolve_brain = WorkflowApiTests.resolve_brain
    request = WorkflowApiTests.request
    post = WorkflowApiTests.post
    stop = WorkflowApiTests.stop
    expect_ok = WorkflowApiTests.expect_ok

    def setUp(self):
        roles.ProposalTests.setUp(self)
        self.mount()

    def queue_role_reply(self, reply):
        """Reset the proposal fixture adapter and give it `reply` as its next answer."""
        self.acked = asyncio.Event()
        self.closed = asyncio.Event()
        self.hang = False
        self.body = reply
        self.service.operation_tasks.runner.adapter_factory = self.adapter

    def stage(self, event_key):
        return self.f.plans.authoring.stage(
            self.owner, EXPERIMENT, self.body_patch(), event_key=event_key
        )

    def role_engine_ok(self):
        return patch(ROLE_VERIFY, return_value=ENGINE_OK)

    def history_stays_cold(self, decrypt_message, capture_message):
        return (
            must_not_call(self.assets.blobs, 'read', decrypt_message),
            must_not_call(self.host, '_snapshot_observe', capture_message),
        )

    async def test_malformed_review_is_reported_and_replays_cold_after_stop(self):
        await self.prepare()
        staged = self.stage('http-manual-invalid-semantic-candidate')
        self.queue_role_reply(
            '```json\n{"version":1,"verdict":"pass","summary":"Synthetic assessment."}\n```'
        )
        review_body = {
            'candidate_id': staged['candidate_id'],
            'expected_generation': 3,
            'event_key': 'http-invalid-semantic-output',
        }
        with self.role_engine_ok():
            response = await self.post('semantic-review', **review_body)
        self.expect_ok(response)
        verdict = response.json()['result']
        self.assertEqual(verdict['status'], 'invalid_output')
        self.assertNotIn('receipt_id', verdict)
        self.assertEqual(self.native_queries, 1)

        generation = stored_experiment(self)['generation']
        self.host.revoke(
            self.owner, EXPERIMENT, expected_generation=1, event_key='http-invalid-output-revoke'
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='http-invalid-output-off'
        )
        stopped = await self.stop(generation, 'http-invalid-output-stop')
        self.expect_ok(stopped)
        no_decrypt, no_capture = self.history_stays_cold(
            'Stopped invalid-output history stays cold', 'No source capture on replay'
        )
        with no_decrypt, no_capture:
            replay = await self.post('semantic-review', **review_body)
        self.expect_ok(replay)
        self.assertEqual(replay.json()['result'], verdict)
        self.assertEqual(self.native_queries, 1)

    async def test_propose_review_owner_decision_then_revoked_history_over_http(self):
        await self.prepare()
        self.queue_role_reply(
            IM._json({'version': 1, 'kind': 'patches', 'patches': [self.body_patch()]})
        )

        async def propose():
            return await self.post(
                'propose', expected_generation=3, event_key='http-propose-real-native-product'
            )

        async def review(candidate_id, generation):
            return await self.post(
                'semantic-review',
                candidate_id=candidate_id,
                expected_generation=generation,
                event_key='http-semantic-real-native-product',
            )

        with self.role_engine_ok():
            proposed = await propose()
            self.expect_ok(proposed)
            proposal = proposed.json()['result']
            candidate_id = proposal['candidates'][0]['candidate_id']
            self.body = owner_decides_reply(
                'Owner meaning needs confirmation.',
                'Confirm the exact intended meaning.',
                candidate_id,
            )
            reviewed = await review(candidate_id, proposal['generation'])
        self.expect_ok(reviewed)
        receipt = reviewed.json()['result']
        self.assertEqual(receipt['verdict'], 'owner_required')

        generation = stored_experiment(self)['generation']
        cross_experiment = await self.request(
            'POST',
            '/improvement-experiments/another-experiment/semantic-evidence',
            json={
                'candidate_id': candidate_id,
                'expected_generation': generation,
                'event_key': 'http-wrong-candidate-experiment',
            },
        )
        self.assertEqual(cross_experiment.status_code, 403)

        decision = {
            'candidate_id': candidate_id,
            'receipt_id': receipt['receipt_id'],
            'verdict': 'pass',
            'reason': 'Owner confirms this exact intended meaning.',
            'expected_binding_hash': receipt['binding_hash'],
        }

        async def arbitrate(expected_generation, event_key):
            return await self.post(
                'semantic-arbitrate',
                **decision,
                expected_generation=expected_generation,
                event_key=event_key,
            )

        async def evidence(event_key):
            return await self.post(
                'semantic-evidence',
                candidate_id=candidate_id,
                expected_generation=generation,
                event_key=event_key,
            )

        outdated = await arbitrate(generation - 1, 'http-stale-owner-semantic-cas')
        self.assertEqual(outdated.status_code, 409)
        decided = await arbitrate(generation, 'http-owner-semantic-cas')
        self.expect_ok(decided)
        current = await evidence('http-current-semantic-evidence')
        self.expect_ok(current)
        summary = current.json()['result']
        # The owner's pass is kept as an assessment; it does not count as business proof.
        self.assertEqual(summary['owner_assessment']['verdict'], 'pass')
        self.assertEqual(summary['verdict'], 'unknown')
        self.assertFalse(summary['business_proof'])
        self.assertNotIn('engine_config', current.text)
        self.assertNotIn('before', summary)
        self.assertEqual(self.native_queries, 2)

        self.host.revoke(
            self.owner,
            EXPERIMENT,
            expected_generation=1,
            event_key='http-revoke-after-role-evidence',
        )
        with must_not_call(self.assets.blobs, 'read', 'Revoked history must not decrypt'):
            history = await self.request(
                'GET', f'/improvement-candidates/{candidate_id}/semantic-history'
            )
            operations = await self.request('GET', f'{EXPERIMENT_PATH}/operations')
        self.expect_ok(history)
        self.assertEqual(history.json()['receipts'][0]['receipt_id'], receipt['receipt_id'])
        self.assertEqual(len(operations.json()['operations']), 2)
        after_revoke = await evidence('http-revoked-semantic-evidence')
        self.assertEqual(after_revoke.status_code, 403)

        stopped = await self.stop(generation, 'http-stop-before-historical-role-retries')
        self.expect_ok(stopped)
        # Once stopped, each earlier request is answered from history with no new native work.
        no_decrypt, no_capture = self.history_stays_cold(
            'Historical role replay cannot decrypt', 'Historical replay cannot capture'
        )
        with no_decrypt, no_capture:
            proposed_again = await propose()
            reviewed_again = await review(candidate_id, proposal['generation'])
            decided_again = await arbitrate(generation, 'http-owner-semantic-cas')
        self.assertEqual(proposed_again.json(), proposed.json())
        self.assertEqual(reviewed_again.json(), reviewed.json())
        self.assertEqual(decided_again.json(), decided.json())
        self.assertEqual(self.native_queries, 2)

    async def test_stop_and_double_cancel_wait_for_the_owner_reason_writer(self):
        await self.prepare()
        staged = self.stage('http-stage-candidate-for-owner-arbitration-stop')
        self.queue_role_reply(
            owner_decides_reply(
                'Confirm exact owner meaning.',
                'Owner interpretation needed.',
                staged['candidate_id'],
            )
        )
        with self.role_engine_ok():
            response = await self.post(
                'semantic-review',
                candidate_id=staged['candidate_id'],
                expected_generation=3,
                event_key='http-semantic-before-arbitration-stop',
            )
        self.expect_ok(response)
        receipt = response.json()['result']
        generation = stored_experiment(self)['generation']

        # Hold the thread that writes the owner's reason, so the stop lands in the middle of it.
        reason = 'Owner exact meaning while stopping.'
        writer_waiting = threading.Event()
        writer_may_go = threading.Event()
        original_write = self.assets.blobs.write

        def held_write(brain, raw):
            if json.loads(raw) == {'reason': reason}:
                writer_waiting.set()
                if not writer_may_go.wait(10):
                    raise AssertionError('Reason thread was not released')
            return original_write(brain, raw)

        with patch.object(self.assets.blobs, 'write', side_effect=held_write):
            arbitration = asyncio.create_task(
                self.post(
                    'semantic-arbitrate',
                    candidate_id=staged['candidate_id'],
                    receipt_id=receipt['receipt_id'],
                    expected_generation=generation,
                    expected_binding_hash=receipt['binding_hash'],
                    verdict='pass',
                    reason=reason,
                    event_key='http-owner-reason-before-stop',
                )
            )
            stopping = None
            try:
                self.assertTrue(await asyncio.to_thread(writer_waiting.wait, 10))
                stopping = asyncio.create_task(
                    self.stop(generation, 'http-stop-owner-reason-thread')
                )
                for _attempt in range(200):
                    if stored_experiment(self)['phase'] == 'stopping':
                        break
                    await asyncio.sleep(0.005)
                self.assertEqual(stored_experiment(self)['phase'], 'stopping')
                # A request cancelled twice must still not leave the held thread behind.
                arbitration.cancel()
                arbitration.cancel()
                await asyncio.sleep(0.02)
                self.assertFalse(arbitration.done())
                self.assertFalse(stopping.done())
                writer_may_go.set()
                with self.assertRaises(asyncio.CancelledError):
                    await arbitration
                stopped = await stopping
                self.expect_ok(stopped)
                self.assertEqual(stopped.json()['result']['current']['phase'], 'cancelled')
                with closing(self.assets.store._conn()) as connection:
                    (arbitrations,) = connection.execute(OWNER_ARBITRATION_COUNT).fetchone()
                    self.assertEqual(arbitrations, 0)
            finally:
                writer_may_go.set()
                pending = [arbitration] if stopping is None else [arbitration, stopping]
                await asyncio.gather(*pending, return_exceptions=True)


if __name__ == '__main__':
    unittest.main()
