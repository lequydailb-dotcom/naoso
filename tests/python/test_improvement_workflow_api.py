"""Owner HTTP controls of improvement experiments, driven through the real services.

Every control must refuse a bearer token or a foreign brain before it looks at the body or
builds a service. Reading history (preparations, operations, semantic receipts) must stay
"cold": no decryption, no source capture, no native probe.

test_improvement_view_api.py borrows `WorkflowApiTests.mount` and the request helpers below,
so their names and the attributes they set are part of a shared contract.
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
EXPERIMENT_PATH = '/improvement-experiments/' + EXPERIMENT
CONTROLS = (
    'preparation-freeze',
    'preparation-next',
    'preparation-complete',
    'propose',
    'semantic-review',
    'semantic-arbitrate',
    'semantic-evidence',
)
# Fields a caller might try to slip in to skip native work; a closed body refuses them all.
FORGED_PROOFS = dict(
    event_key='caller-minted-native-proof',
    expected_generation=1,
    ready=True,
    native_verdict='pass',
    cell_position=0,
    capability_hash='a' * 64,
)
SUPPORTED_ENGINE = {'supported': True, 'capability_hash': 'c' * 64}


def forbid(target, attribute, message):
    """Make target.attribute blow up, proving the code path under test never reaches it."""
    return patch.object(target, attribute, side_effect=AssertionError(message))


def engine_supported(verify_path):
    return patch(verify_path, return_value=SUPPORTED_ENGINE)


def owner_required_review(summary, rationale, candidate_id):
    """A reviewer reply that hands the decision to the owner."""
    return IM._json(
        {
            'version': 1,
            'verdict': 'owner_required',
            'summary': summary,
            'findings': [
                {
                    'kind': 'uncertainty',
                    'verdict': 'owner_required',
                    'rationale': rationale,
                    'source_refs': [{'kind': 'candidate', 'id': candidate_id}],
                }
            ],
        }
    )


def experiment_record(case):
    return case.f.plans.records.get(case.owner, EXPERIMENT)


class WorkflowApiTests(unittest.IsolatedAsyncioTestCase):
    factory = execution.PreparationExecutionTests.factory

    def setUp(self):
        self.f = fixtures.PreparationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        # The fixture blocks native, auth and model commands; let through only the Windows ACL
        # commands the real throwaway workspace needs.
        for name, original in (
            ('subprocess.run', execution._REAL_RUN),
            ('subprocess.Popen', execution._REAL_POPEN),
        ):
            self.enterContext(
                patch(
                    name,
                    side_effect=lambda *a, _real=original, **kw: execution._acl_only(
                        _real, *a, **kw
                    ),
                )
            )
        self.owner, self.assets, self.host = self.f.owner, self.f.assets, self.f.host
        usage_dir = self.f.f.f.root / 'workflow-api-usage'
        usage_dir.mkdir()
        for module, attribute, value in (
            (execution.US, '_PATH', usage_dir / 'usage.json'),
            (execution.US, '_EVENTS_PATH', usage_dir / 'events.jsonl'),
            (execution.US, '_TELEMETRY_ERRORS', {}),
            (execution.UI, '_EVENTS_PATH', usage_dir / 'events.jsonl'),
            (execution.UI, 'DB_PATH', usage_dir / 'index.db'),
            (execution.UI, '_claude_dir', lambda: str(usage_dir / 'empty-native')),
            (execution.UI, '_codex_dir', lambda: str(usage_dir / 'empty-codex')),
        ):
            self.enterContext(patch.object(module, attribute, value))
        self.mount()

    # -- shared with test_improvement_view_api.py ---------------------------------------------

    def mount(self):
        self.owner_calls, self.factory_calls = [], []
        self.loop_thread = threading.get_ident()
        self.trial_service = OwnerTrialService(self.host)
        self.addAsyncCleanup(self.trial_service.close)
        self.service = ExperimentService(self.f.plans, self.trial_service)
        self.addAsyncCleanup(self.service.close)
        self.trials = self.service.trials
        self.app = FastAPI()
        API.register(
            self.app,
            API.ExperimentApiDeps(
                read_store=self.read_store,
                resolve_brain=self.resolve_brain,
                owner_session=self.owner_session,
                service=self.service_factory,
            ),
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://test'
        )
        self.addAsyncCleanup(self.client.aclose)

    def owner_session(self, request):
        self.owner_calls.append(threading.get_ident())
        if request.cookies.get('owner') != 'yes':
            return JSONResponse({'ok': False, 'reason': 'owner_session_required'}, status_code=403)

    def service_factory(self):
        self.factory_calls.append(('service', threading.get_ident()))
        return self.service

    def read_store(self):
        self.factory_calls.append(('read', threading.get_ident()))
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def resolve_brain(self, brain):
        self.factory_calls.append(('brain', threading.get_ident()))
        return self.owner.brain_id if brain == 'brain' else self.f.f.f.other.brain_id

    async def request(self, method, path, **kwargs):
        return await self.client.request(method, path, headers={'cookie': 'owner=yes'}, **kwargs)

    async def post(self, action, **data):
        return await self.request('POST', EXPERIMENT_PATH + '/' + action, json=data)

    # -- local helpers --------------------------------------------------------------------------

    def built_service(self):
        return 'service' in [label for label, _ in self.factory_calls]

    def hold_trial_before_start(self, runner):
        """Install the execution fixture adapter; its worker waits before the engine marker."""
        self.closed, self.starts, self.pause_before_start = False, 0, True
        self.start_entered, self.start_release = asyncio.Event(), asyncio.Event()
        runner.adapter_factory = self.factory

    async def start_held_trial(self, event_key):
        with engine_supported('improvement_preparation.ClaudeTrialAdapter.verify'):
            response = await self.post(
                'preparation-next', expected_generation=2, event_key=event_key
            )
        self.assertEqual(response.status_code, 200, response.text)
        trial_id = response.json()['result']['trial_id']
        self.admitted = type('Identity', (), {'trial_id': trial_id})()
        await asyncio.wait_for(self.start_entered.wait(), 10)
        return trial_id

    async def freeze(self, event_key):
        return await self.post('preparation-freeze', expected_generation=1, event_key=event_key)

    # -- tests ----------------------------------------------------------------------------------

    async def test_every_new_control_rejects_token_before_brain_body_or_factory(self):
        for action in CONTROLS:
            self.factory_calls.clear()
            response = await self.client.post(
                '/improvement-experiments/invalid/' + action + '?brain=foreign',
                content=b'invalid',
                headers={'authorization': 'Bearer synthetic-full-token'},
            )
            self.assertEqual(response.status_code, 403, action)
            self.assertEqual(self.factory_calls, [])
        # The owner check itself ran once per control, on the event loop thread.
        self.assertEqual(self.owner_calls, [self.loop_thread] * len(CONTROLS))

    async def test_closed_body_rejects_native_grants_and_slots_before_service(self):
        for action in CONTROLS:
            self.factory_calls.clear()
            response = await self.post(action, **FORGED_PROOFS)
            self.assertEqual(response.status_code, 400, (action, response.text))
            self.assertFalse(self.built_service())

    async def test_preparation_freeze_is_real_cas_and_foreign_brain_cannot_observe_it(self):
        first_key = 'http-freeze-real-preparation'
        frozen = await self.freeze(first_key)
        self.assertEqual(frozen.status_code, 200, frozen.text)
        stored = frozen.json()['result']
        self.assertEqual(stored['cell_count'], 1)
        self.assertEqual(stored['generation'], 2)
        # Same key replays; a new key against the old generation loses the compare and swap.
        self.assertEqual((await self.freeze(first_key)).json(), frozen.json())
        stale = await self.freeze('http-stale-freeze-preparation')
        self.assertEqual(stale.status_code, 409)
        foreign = await self.request('GET', EXPERIMENT_PATH + '/preparation?brain=other')
        self.assertEqual(foreign.status_code, 403)
        self.assertTrue(all(thread != self.loop_thread for _, thread in self.factory_calls))

        stopped = await self.post(
            'cancel', expected_generation=2, event_key='http-stop-before-freeze-replay'
        )
        self.assertEqual(stopped.status_code, 200, stopped.text)
        with forbid(self.assets.blobs, 'read', 'Stop replay cannot decrypt'):
            after_stop = await self.freeze(first_key)
        self.assertEqual(after_stop.status_code, 200, after_stop.text)
        self.assertEqual(after_stop.json(), frozen.json())

        # A restarted service must replay from the record too, and refuse new native work.
        rebuilt_trials = OwnerTrialService(self.host)
        self.addAsyncCleanup(rebuilt_trials.close)
        self.service = ExperimentService(self.f.plans, rebuilt_trials)
        self.addAsyncCleanup(self.service.close)
        with forbid(self.assets.blobs, 'read', 'Restart replay cannot decrypt'):
            after_restart = await self.freeze(first_key)
            new_work = await self.post(
                'propose', expected_generation=2, event_key='http-no-new-native-work-after-stop'
            )
        self.assertEqual(after_restart.json(), frozen.json())
        self.assertEqual(new_work.status_code, 409)

    async def test_cold_preparation_and_role_history_never_constructs_execution_or_decrypts(self):
        self.f.freeze()
        self.factory_calls.clear()
        with (
            forbid(self.assets.blobs, 'read', 'Cold history cannot decrypt'),
            forbid(self.host, '_snapshot_observe', 'Cold history cannot capture'),
            forbid(self.service.execution, 'guard', 'Cold history cannot probe'),
        ):
            preparation = await self.request('GET', EXPERIMENT_PATH + '/preparation')
            operations = await self.request('GET', EXPERIMENT_PATH + '/operations')
            missing = await self.request('GET', '/improvement-operations/missing')
            semantic = await self.request('GET', '/improvement-candidates/missing/semantic-history')
        self.assertEqual(preparation.status_code, 200, preparation.text)
        self.assertEqual(len(preparation.json()['preparations']), 1)
        self.assertEqual(operations.json()['operations'], [])
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(semantic.status_code, 403)
        self.assertFalse(self.built_service())
        every_body = preparation.text + operations.text + missing.text + semantic.text
        self.assertNotIn(self.owner.brain_id, every_body)

    async def test_preparation_next_hands_off_to_shared_real_trial_supervisor_and_stop_drains_it(
        self,
    ):
        self.f.freeze()
        self.hold_trial_before_start(self.trial_service.tasks.runner)
        trial_id = await self.start_held_trial('http-real-preparation-next')
        # The worker is parked before its durable engine marker. Cancelling must end that real
        # owned lifetime, not a mocked start or readiness method.
        stopped = await self.post(
            'cancel', expected_generation=2, event_key='http-cancel-preparation-worker'
        )
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(stopped.json()['result']['current']['phase'], 'cancelled')
        self.assertTrue(self.closed)
        self.assertEqual(self.starts, 0)
        self.assertNotIn((self.owner.brain_id, trial_id), self.service.tasks._tasks)
        with (
            forbid(self.assets.blobs, 'read', 'Admission replay cannot decrypt'),
            forbid(self.service.tasks, 'start', 'Replay cannot redispatch'),
        ):
            replay = await self.post(
                'preparation-next', expected_generation=2, event_key='http-real-preparation-next'
            )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()['result']['trial_id'], trial_id)
        self.assertEqual(replay.json()['result']['status'], 'cancelled')

    async def test_complete_requires_and_seals_the_actual_http_baseline_result(self):
        frozen = await self.freeze('http-freeze-before-complete')
        self.assertEqual(frozen.status_code, 200, frozen.text)
        self.hold_trial_before_start(self.service.tasks.runner)
        trial_id = await self.start_held_trial('http-start-before-complete')
        running = self.service.tasks._tasks[(self.owner.brain_id, trial_id)][1]
        too_early = await self.post(
            'preparation-complete',
            expected_generation=2,
            event_key='http-complete-before-terminal-result',
        )
        self.assertEqual(too_early.status_code, 409)
        self.start_release.set()
        await self.service.tasks._join(running)
        self.assertEqual(self.trials.get(self.owner, trial_id)['status'], 'completed')
        finished = await self.post(
            'preparation-complete',
            expected_generation=2,
            event_key='http-complete-after-terminal-result',
        )
        self.assertEqual(finished.status_code, 200, finished.text)
        result = finished.json()['result']
        self.assertEqual(result['phase'], 'proposing')
        self.assertEqual(result['result_refs'][0]['trial_id'], trial_id)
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

    def setUp(self):
        roles.ProposalTests.setUp(self)
        self.mount()

    def ready_role_adapter(self, reply):
        """Reset the proposal fixture adapter state and queue `reply` as its next answer."""
        self.acked, self.closed, self.hang = asyncio.Event(), asyncio.Event(), False
        self.body = reply
        self.service.operation_tasks.runner.adapter_factory = self.adapter

    def stage_candidate(self, event_key):
        return self.f.plans.authoring.stage(
            self.owner, EXPERIMENT, self.body_patch(), event_key=event_key
        )

    def role_engine_supported(self):
        return engine_supported('improvement_operation_adapter.ClaudeOperationAdapter.verify')

    async def test_http_invalid_semantic_output_is_explicit_and_replays_cold_after_stop(self):
        await self.prepare()
        candidate = self.stage_candidate('http-manual-invalid-semantic-candidate')
        self.ready_role_adapter(
            '```json\n{"version":1,"verdict":"pass","summary":"Synthetic assessment."}\n```'
        )
        review_request = {
            'candidate_id': candidate['candidate_id'],
            'expected_generation': 3,
            'event_key': 'http-invalid-semantic-output',
        }
        with self.role_engine_supported():
            response = await self.post('semantic-review', **review_request)
        self.assertEqual(response.status_code, 200, response.text)
        outcome = response.json()['result']
        self.assertEqual(outcome['status'], 'invalid_output')
        self.assertNotIn('receipt_id', outcome)
        self.assertEqual(self.native_queries, 1)

        generation = experiment_record(self)['generation']
        self.host.revoke(
            self.owner, EXPERIMENT, expected_generation=1, event_key='http-invalid-output-revoke'
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='http-invalid-output-off'
        )
        stopped = await self.post(
            'cancel', expected_generation=generation, event_key='http-invalid-output-stop'
        )
        self.assertEqual(stopped.status_code, 200, stopped.text)
        with (
            forbid(self.assets.blobs, 'read', 'Stopped invalid-output history stays cold'),
            forbid(self.host, '_snapshot_observe', 'No source capture on replay'),
        ):
            replay = await self.post('semantic-review', **review_request)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()['result'], outcome)
        self.assertEqual(self.native_queries, 1)

    async def test_actual_http_proposer_reviewer_owner_decision_and_revoked_cold_history(self):
        await self.prepare()
        self.ready_role_adapter(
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

        with self.role_engine_supported():
            generated = await propose()
            self.assertEqual(generated.status_code, 200, generated.text)
            proposal = generated.json()['result']
            candidate_id = proposal['candidates'][0]['candidate_id']
            self.body = owner_required_review(
                'Owner meaning needs confirmation.',
                'Confirm the exact intended meaning.',
                candidate_id,
            )
            reviewed = await review(candidate_id, proposal['generation'])
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        receipt = reviewed.json()['result']
        self.assertEqual(receipt['verdict'], 'owner_required')

        generation = experiment_record(self)['generation']
        wrong_experiment = await self.request(
            'POST',
            '/improvement-experiments/another-experiment/semantic-evidence',
            json={
                'candidate_id': candidate_id,
                'expected_generation': generation,
                'event_key': 'http-wrong-candidate-experiment',
            },
        )
        self.assertEqual(wrong_experiment.status_code, 403)

        owner_decision = {
            'candidate_id': candidate_id,
            'receipt_id': receipt['receipt_id'],
            'verdict': 'pass',
            'reason': 'Owner confirms this exact intended meaning.',
            'expected_binding_hash': receipt['binding_hash'],
        }

        async def arbitrate(expected_generation, event_key):
            return await self.post(
                'semantic-arbitrate',
                **owner_decision,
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

        stale = await arbitrate(generation - 1, 'http-stale-owner-semantic-cas')
        self.assertEqual(stale.status_code, 409)
        accepted = await arbitrate(generation, 'http-owner-semantic-cas')
        self.assertEqual(accepted.status_code, 200, accepted.text)
        current = await evidence('http-current-semantic-evidence')
        self.assertEqual(current.status_code, 200, current.text)
        evidence_result = current.json()['result']
        # The owner's pass is recorded, but it is an assessment, not business proof.
        self.assertEqual(evidence_result['owner_assessment']['verdict'], 'pass')
        self.assertEqual(evidence_result['verdict'], 'unknown')
        self.assertFalse(evidence_result['business_proof'])
        self.assertNotIn('engine_config', current.text)
        self.assertNotIn('before', evidence_result)
        self.assertEqual(self.native_queries, 2)

        self.host.revoke(
            self.owner,
            EXPERIMENT,
            expected_generation=1,
            event_key='http-revoke-after-role-evidence',
        )
        with forbid(self.assets.blobs, 'read', 'Revoked history must not decrypt'):
            history = await self.request(
                'GET', '/improvement-candidates/' + candidate_id + '/semantic-history'
            )
            operations = await self.request('GET', EXPERIMENT_PATH + '/operations')
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json()['receipts'][0]['receipt_id'], receipt['receipt_id'])
        self.assertEqual(len(operations.json()['operations']), 2)
        refused = await evidence('http-revoked-semantic-evidence')
        self.assertEqual(refused.status_code, 403)

        stopped = await self.post(
            'cancel',
            expected_generation=generation,
            event_key='http-stop-before-historical-role-retries',
        )
        self.assertEqual(stopped.status_code, 200, stopped.text)
        # After the stop, each earlier call replays from history without new native work.
        with (
            forbid(self.assets.blobs, 'read', 'Historical role replay cannot decrypt'),
            forbid(self.host, '_snapshot_observe', 'Historical replay cannot capture'),
        ):
            generated_again = await propose()
            reviewed_again = await review(candidate_id, proposal['generation'])
            accepted_again = await arbitrate(generation, 'http-owner-semantic-cas')
        self.assertEqual(generated_again.json(), generated.json())
        self.assertEqual(reviewed_again.json(), reviewed.json())
        self.assertEqual(accepted_again.json(), accepted.json())
        self.assertEqual(self.native_queries, 2)

    async def test_stop_and_repeated_http_cancel_join_owner_arbitration_reason_thread(self):
        await self.prepare()
        candidate = self.stage_candidate('http-stage-candidate-for-owner-arbitration-stop')
        self.ready_role_adapter(
            owner_required_review(
                'Confirm exact owner meaning.',
                'Owner interpretation needed.',
                candidate['candidate_id'],
            )
        )
        with self.role_engine_supported():
            response = await self.post(
                'semantic-review',
                candidate_id=candidate['candidate_id'],
                expected_generation=3,
                event_key='http-semantic-before-arbitration-stop',
            )
        self.assertEqual(response.status_code, 200, response.text)
        receipt = response.json()['result']
        generation = experiment_record(self)['generation']

        # Park the worker thread that stores the owner's reason, so the stop arrives mid write.
        reason = 'Owner exact meaning while stopping.'
        reason_entered, reason_release = threading.Event(), threading.Event()
        real_write = self.assets.blobs.write

        def parked_write(brain, raw):
            if json.loads(raw) == {'reason': reason}:
                reason_entered.set()
                if not reason_release.wait(10):
                    raise AssertionError('Reason thread was not released')
            return real_write(brain, raw)

        with patch.object(self.assets.blobs, 'write', side_effect=parked_write):
            decision = asyncio.create_task(
                self.post(
                    'semantic-arbitrate',
                    candidate_id=candidate['candidate_id'],
                    receipt_id=receipt['receipt_id'],
                    expected_generation=generation,
                    expected_binding_hash=receipt['binding_hash'],
                    verdict='pass',
                    reason=reason,
                    event_key='http-owner-reason-before-stop',
                )
            )
            stop = None
            try:
                self.assertTrue(await asyncio.to_thread(reason_entered.wait, 10))
                stop = asyncio.create_task(
                    self.post(
                        'cancel',
                        expected_generation=generation,
                        event_key='http-stop-owner-reason-thread',
                    )
                )
                for _ in range(200):
                    if experiment_record(self)['phase'] == 'stopping':
                        break
                    await asyncio.sleep(0.005)
                self.assertEqual(experiment_record(self)['phase'], 'stopping')
                # Cancelling the request twice must not abandon the parked thread.
                decision.cancel()
                decision.cancel()
                await asyncio.sleep(0.02)
                self.assertFalse(decision.done())
                self.assertFalse(stop.done())
                reason_release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await decision
                stopped = await stop
                self.assertEqual(stopped.status_code, 200, stopped.text)
                self.assertEqual(stopped.json()['result']['current']['phase'], 'cancelled')
                with closing(self.assets.store._conn()) as connection:
                    self.assertEqual(
                        connection.execute(
                            "SELECT count(*) FROM improvement_events WHERE operation='semantic_owner_arbitration'"
                        ).fetchone()[0],
                        0,
                    )
            finally:
                reason_release.set()
                await asyncio.gather(
                    decision, *([] if stop is None else [stop]), return_exceptions=True
                )


if __name__ == '__main__':
    unittest.main()
