"""Generated proposals: a sealed preparation plus a native role output become drafts.

The preparation is real and the role runs through the real runner; only the SDK
engine is scripted. Every batch must publish atomically or not at all, and replays
must never query the model again.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib.util
import json
import threading
import unittest
from contextlib import aclosing, closing
from unittest.mock import patch

import improvement_store as IM
from improvement_operation_execution import OperationExecution
from improvement_operation_runner import OperationRunner
from improvement_operation_tasks import OperationTasks
from improvement_trial_service import OwnerTrialService
import test_improvement_improver_inputs as inputs
import test_improvement_operation_runner as native

PLAN_ID = 'association-experiment'
ANCHOR = 'Retain owner rules.'
VERIFY_PATH = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'
QUALIFIED = {'supported': True, 'capability_hash': 'c' * 64}
DRAFT_TABLES = (
    'improvement_skill_candidates',
    'improvement_generated_candidates',
    'improvement_proposal_publications',
)
PROPOSER_CALL = "SELECT * FROM agent_calls WHERE purpose='improve_propose'"


# ProposalTests methods are borrowed by several other suites, so shared SQL helpers
# live at module level and take the test case explicitly.
def _scalar(case, sql):
    with closing(case.assets.store._conn()) as db:
        return db.execute(sql).fetchone()[0]


def _first_row(case, sql):
    with closing(case.assets.store._conn()) as db:
        return db.execute(sql).fetchone()


def _batch(*patches):
    return json.dumps({'version': 1, 'kind': 'patches', 'patches': list(patches)})


def _released_after(entered_event, loop, release, reason, then):
    """Thread-side gate: announce on the loop, block until released, then continue."""
    loop.call_soon_threadsafe(entered_event.set)
    if not release.wait(10):
        raise AssertionError(reason)
    return then()


class ProposalTests(unittest.IsolatedAsyncioTestCase):
    setUp = inputs.ImproverInputTests.setUp
    factory = inputs.ImproverInputTests.factory
    prepare = inputs.ImproverInputTests.prepare
    adapter = native.OperationRunnerTests.adapter

    def body_patch(self, replacement='Retain owner rules.\nCheck each subtotal.\n'):
        target = self.f.f.f.target
        source = self.f.f.f.skill.read_bytes()
        return {
            'version': 1,
            'target_id': target['target_id'],
            'base_revision_id': target['revision_id'],
            'before_hash': target['source_hash'],
            'operation': 'replace_body_region',
            'start': source.index(ANCHOR.encode()),
            'end': len(source),
            'replacement': replacement,
            'hypothesis': 'Count every authorized row.',
            'failure_signature': 'Omitted subtotal.',
            'expected_behavior': 'Every row counted once.',
            'possible_regressions': ['Duplicate row.'],
            'evidence_refs': [{'kind': 'tuning_trial', 'id': self.admitted.trial_id}],
            'angle': 'execution',
        }

    async def service(self, bodies=None):
        """Build the proposal service; `bodies` are the model outputs, one per adapter."""
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_proposals'),
            'Actual generated proposal workflow is absent',
        )
        await self.prepare()
        self.execution = OperationExecution(self.f.plans, OwnerTrialService(self.host))
        self.acked = asyncio.Event()
        self.closed = asyncio.Event()
        self.hang = False
        self.base_raw = self.f.f.f.skill.read_bytes()
        self.body = _batch(self.body_patch())
        self.bodies = [] if bodies is None else list(bodies)
        scripted_adapter = self.adapter

        def next_body_adapter(pin, **kwargs):
            if self.bodies:
                self.body = self.bodies.pop(0)
            return scripted_adapter(pin, **kwargs)

        self.runner = OperationRunner(self.execution, adapter_factory=next_body_adapter)
        self.tasks = OperationTasks(self.execution, self.runner)
        from improvement_proposals import ProposalService

        proposals = ProposalService(self.execution, self.tasks)
        self.addAsyncCleanup(proposals.close)
        self.enterContext(patch(VERIFY_PATH, return_value=dict(QUALIFIED)))
        return proposals

    async def generate(self, subject, event_key='owner-generate-proposals'):
        return await subject.generate(
            self.owner, PLAN_ID, expected_generation=3, event_key=event_key
        )

    def counts(self):
        """(candidates, generated links, publications) currently stored."""
        with closing(self.assets.store._conn()) as db:
            return tuple(
                db.execute('SELECT count(*) FROM ' + table).fetchone()[0] for table in DRAFT_TABLES
            )

    async def test_actual_native_result_stages_bound_unreviewed_draft_and_replay_never_queries(
        self,
    ):
        proposals = await self.service()
        outcome = await self.generate(proposals)
        self.assertEqual(outcome['status'], 'proposals_staged', outcome)
        self.assertEqual(outcome['native_verdict'], 'unknown')
        self.assertFalse(outcome['business_proof'])
        self.assertEqual(self.counts(), (1, 1, 1))
        draft = _first_row(self, 'SELECT * FROM improvement_skill_candidates')
        link = _first_row(self, 'SELECT * FROM improvement_generated_candidates')
        call = _first_row(self, PROPOSER_CALL)
        self.assertEqual(draft['semantic_status'], 'unreviewed')
        self.assertIsNone(draft['authority_id'])
        self.assertEqual(link['operation_id'], outcome['operation_id'])
        self.assertEqual(link['result_id'], outcome['result_id'])
        self.assertEqual(call['status'], 'ok')
        self.assertIsNotNone(call['engine_at'])
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.native_queries, 1)
        self.assertEqual(self.f.f.f.skill.read_bytes(), self.base_raw)
        # With the policy off and blob reads forbidden, a replay must still answer cold.
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='proposal-off-after-stage'
        )
        cold_only = AssertionError('Replay must be cold')
        with patch.object(self.assets.blobs, 'read', side_effect=cold_only):
            self.assertEqual(await self.generate(proposals), outcome)
        self.assertEqual(self.native_queries, 1)

    async def test_malformed_batch_gets_one_actual_repair_with_same_input_and_allowance(self):
        proposals = await self.service(['not JSON', _batch(self.body_patch())])
        outcome = await self.generate(proposals)
        self.assertEqual(outcome['status'], 'proposals_staged', outcome)
        self.assertEqual(self.counts(), (1, 1, 1))
        self.assertEqual(self.native_queries, 2)
        with closing(self.assets.store._conn()) as db:
            rows = list(db.execute('SELECT * FROM improvement_operations ORDER BY created_at'))
            self.assertEqual([row['kind'] for row in rows], ['propose', 'repair'])
            propose_row, repair_row = rows[0], rows[1]
            self.assertEqual(repair_row['parent_id'], propose_row['id'])
            brain = self.owner.brain_id
            proposer_input = json.loads(
                self.assets.blobs.read(brain, propose_row['input_blob_hash'])
            )
            repair_input = json.loads(self.assets.blobs.read(brain, repair_row['input_blob_hash']))
            self.assertEqual(repair_input['authorized_input'], proposer_input)
            self.assertEqual(repair_input['candidate_limit'], proposer_input['candidate_limit'])
            self.assertEqual(repair_input['invalid_output'], 'not JSON')

    async def test_invalid_repair_cannot_loop_or_partially_stage_a_valid_first_patch(self):
        good = self.body_patch()
        overlapping = {'version': 1, 'kind': 'patches', 'patches': [good, {**good, 'start': 0}]}
        proposals = await self.service([json.dumps(overlapping)] * 2)
        outcome = await self.generate(proposals)
        self.assertEqual(outcome['status'], 'invalid_output', outcome)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(self.native_queries, 2)
        self.assertEqual(await self.generate(proposals), outcome)
        self.assertEqual(self.native_queries, 2)

    async def test_not_target_defect_is_an_actual_outcome_without_inventing_a_candidate(self):
        verdict = {
            'version': 1,
            'kind': 'not_a_target_defect',
            'reason': 'Baseline native evidence is incomplete.',
            'evidence_refs': [{'kind': 'tuning_trial', 'id': self.admitted.trial_id}],
        }
        proposals = await self.service([json.dumps(verdict)])
        outcome = await self.generate(proposals)
        self.assertEqual(outcome['status'], 'not_a_target_defect', outcome)
        self.assertEqual(self.counts(), (0, 0, 1))
        self.assertEqual(self.native_queries, 1)

    async def test_stale_owner_source_after_model_cannot_stage(self):
        proposals = await self.service()
        real_publish = proposals._publish

        def edit_source_then_publish(*args, **kwargs):
            self.f.f.f.protected.write_bytes(b'Changed owner instructions after model output.\n')
            return real_publish(*args, **kwargs)

        with (
            patch.object(proposals, '_publish', side_effect=edit_source_then_publish),
            self.assertRaises(IM.ConflictError),
        ):
            await self.generate(proposals)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(self.native_queries, 1)

    async def test_concurrent_manual_slot_rejects_whole_generated_batch(self):
        proposals = await self.service()
        real_publish = proposals._publish

        def stage_manual_then_publish(*args, **kwargs):
            self.f.plans.authoring.stage(
                self.owner, PLAN_ID, self.body_patch(), event_key='manual-during-model-generation'
            )
            return real_publish(*args, **kwargs)

        with (
            patch.object(proposals, '_publish', side_effect=stage_manual_then_publish),
            self.assertRaises(IM.ConflictError),
        ):
            await self.generate(proposals)
        self.assertEqual(self.counts(), (1, 0, 0))

    async def test_second_stage_failure_rolls_back_first_candidate_and_generated_links(self):
        second = self.body_patch('Retain owner rules.\nCheck every document total.\n')
        proposals = await self.service([_batch(self.body_patch(), second)])
        real_stage = self.f.plans.authoring._stage_in
        staged = []

        def fail_on_second(*args, **kwargs):
            staged.append(None)
            if len(staged) == 2:
                raise OSError('Synthetic publication interruption')
            return real_stage(*args, **kwargs)

        with (
            patch.object(self.f.plans.authoring, '_stage_in', side_effect=fail_on_second),
            self.assertRaises(OSError),
        ):
            await self.generate(proposals)
        self.assertEqual(self.counts(), (0, 0, 0))
        stage_events = _scalar(
            self, "SELECT count(*) FROM improvement_events WHERE operation='skill_candidate_stage'"
        )
        self.assertEqual(stage_events, 0)

    async def test_actual_call_model_mismatch_before_product_read_cannot_publish(self):
        proposals = await self.service()
        real_read = proposals._read_product

        def swap_model_then_read(*args, **kwargs):
            with self.assets.store._Tx(self.assets.store) as tx:
                tx.execute(
                    "UPDATE agent_calls SET model='foreign-model' WHERE purpose='improve_propose'"
                )
            return real_read(*args, **kwargs)

        with (
            patch.object(proposals, '_read_product', side_effect=swap_model_then_read),
            self.assertRaises(IM.ConflictError),
        ):
            await self.generate(proposals)
        self.assertEqual(self.counts(), (0, 0, 0))

    async def test_shutdown_owns_slow_input_thread_and_never_probes_after_close(self):
        proposals = await self.service()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        real_build = proposals.inputs.build

        def slow_build(*args, **kwargs):
            return _released_after(
                entered,
                loop,
                release,
                'Input thread was not released',
                lambda: real_build(*args, **kwargs),
            )

        with (
            patch.object(proposals.inputs, 'build', side_effect=slow_build),
            patch(VERIFY_PATH, return_value=dict(QUALIFIED)) as verify,
        ):
            generating = asyncio.create_task(self.generate(proposals))
            await asyncio.wait_for(entered.wait(), 10)
            closing_task = asyncio.create_task(proposals.close())
            try:
                await asyncio.sleep(0.03)
                self.assertFalse(closing_task.done())
            finally:
                release.set()
            await asyncio.wait_for(closing_task, 10)
            with self.assertRaisesRegex(RuntimeError, 'closed'):
                await generating
            verify.assert_not_called()
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(_scalar(self, 'SELECT count(*) FROM improvement_operations'), 0)

    async def test_repeated_http_cancellation_and_shutdown_drain_actual_marked_worker(self):
        proposals = await self.service()
        self.hang = True
        generating = asyncio.create_task(self.generate(proposals))
        await asyncio.wait_for(self.acked.wait(), 10)
        generating.cancel()
        await asyncio.sleep(0)
        generating.cancel()
        await asyncio.sleep(0.03)
        self.assertFalse(generating.done())
        await asyncio.wait_for(proposals.close(), 10)
        with self.assertRaises(asyncio.CancelledError):
            await generating
        self.assertTrue(self.closed.is_set())
        self.assertFalse(proposals._operations)
        self.assertFalse(self.tasks._tasks)
        self.assertEqual(self.counts(), (0, 0, 0))
        call = _first_row(self, PROPOSER_CALL)
        self.assertIsNotNone(call['engine_at'])
        self.assertEqual(call['status'], 'interrupted')

    async def test_close_waits_for_publication_thread_after_native_row_is_completed(self):
        proposals = await self.service()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        real_publish = proposals._publish

        def slow_publish(*args, **kwargs):
            return _released_after(
                entered,
                loop,
                release,
                'Publisher thread was not released',
                lambda: real_publish(*args, **kwargs),
            )

        with patch.object(proposals, '_publish', side_effect=slow_publish):
            generating = asyncio.create_task(self.generate(proposals))
            await asyncio.wait_for(entered.wait(), 15)
            closing_task = asyncio.create_task(proposals.close())
            try:
                await asyncio.sleep(0.03)
                self.assertFalse(closing_task.done())
                self.assertFalse(generating.done())
                status = _scalar(self, 'SELECT status FROM improvement_operations')
                self.assertEqual(status, 'completed')
            finally:
                release.set()
            await asyncio.wait_for(closing_task, 10)
            with self.assertRaisesRegex(RuntimeError, 'closed'):
                await generating
        self.assertEqual(self.counts(), (0, 0, 0))

    async def test_cancel_of_completed_native_role_fences_a_pending_publication(self):
        proposals = await self.service()
        real_publish = proposals._publish

        def owner_cancels_first(principal, payload, event_key, begun, product, batch, basis=None):
            operation = self.execution.get(principal, product['row']['id'])
            self.execution.cancel(
                principal,
                operation['operation_id'],
                expected_generation=operation['generation'],
                event_key='owner-cancel-completed-proposer',
            )
            return real_publish(principal, payload, event_key, begun, product, batch, basis)

        with (
            patch.object(proposals, '_publish', side_effect=owner_cancels_first),
            self.assertRaises(IM.ConflictError),
        ):
            await self.generate(proposals)
        self.assertEqual(self.counts(), (0, 0, 0))

    async def test_two_real_drafts_preserve_the_existing_owner_region_without_new_grants(self):
        grand_total = self.body_patch('Retain owner rules.\nCheck the document grand total.\n')
        proposals = await self.service([_batch(self.body_patch(), grand_total)])
        region = self.body_patch()
        existing = self.f.plans.authoring.declare_region(
            self.owner,
            PLAN_ID,
            region['base_revision_id'],
            region['start'],
            region['end'],
            expected_target_generation=1,
            event_key='existing-owner-generated-region',
        )
        outcome = await self.generate(proposals)
        self.assertEqual(outcome['status'], 'proposals_staged', outcome)
        self.assertEqual(self.counts(), (2, 2, 1))
        with closing(self.assets.store._conn()) as db:
            authorities = [
                authority_id
                for (authority_id,) in db.execute(
                    'SELECT authority_id FROM improvement_skill_candidates ORDER BY ordinal'
                )
            ]
        self.assertEqual(authorities, [existing['authority_id']] * 2)
        self.assertEqual(_scalar(self, 'SELECT count(*) FROM improvement_candidate_authorities'), 1)
        self.assertEqual(self.f.f.f.skill.read_bytes(), self.base_raw)

    async def test_unqualified_preflight_creates_no_role_operation_or_call(self):
        proposals = await self.service()
        with (
            patch(VERIFY_PATH, return_value={'supported': False}),
            self.assertRaisesRegex(ValueError, 'native_unavailable'),
        ):
            await self.generate(proposals)
        self.assertEqual(_scalar(self, 'SELECT count(*) FROM improvement_operations'), 0)
        proposer_calls = _scalar(
            self, "SELECT count(*) FROM agent_calls WHERE purpose='improve_propose'"
        )
        self.assertEqual(proposer_calls, 0)
        self.assertEqual(self.counts(), (0, 0, 0))

    async def test_missing_native_inventory_cannot_be_repaired_into_permission(self):
        proposals = await self.service()
        make_adapter = self.runner.adapter_factory

        def inventory_stripping_factory(*args, **kwargs):
            adapter = make_adapter(*args, **kwargs)
            real_execute = adapter.execute

            async def without_tool_inventory(*values):
                async with aclosing(real_execute(*values)) as packets:
                    async for original in packets:
                        packet = copy.deepcopy(original)
                        is_engine = packet['type'] == 'engine_event'
                        if is_engine and packet['event']['type'] == 'native_system':
                            packet['event']['data'].pop('tools', None)
                        yield packet

            adapter.execute = without_tool_inventory
            return adapter

        self.runner.adapter_factory = inventory_stripping_factory
        with self.assertRaisesRegex(PermissionError, 'native_evidence'):
            await self.generate(proposals)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(_scalar(self, 'SELECT count(*) FROM improvement_operations'), 1)

    async def test_one_manual_slot_and_two_same_key_callers_only_create_the_last_real_draft(self):
        proposals = await self.service()
        self.f.plans.authoring.stage(
            self.owner,
            PLAN_ID,
            self.body_patch('Retain owner rules.\nCheck manually chosen totals.\n'),
            event_key='manual-before-generated-last-slot',
        )
        first, second = await asyncio.gather(self.generate(proposals), self.generate(proposals))
        self.assertEqual(first, second)
        self.assertEqual(first['status'], 'proposals_staged', first)
        self.assertEqual(self.counts(), (2, 1, 1))
        self.assertEqual(first['candidates'][0]['ordinal'], 2)
        self.assertEqual(self.native_queries, 1)


PATCH_FIELDS = (
    'version',
    'target_id',
    'base_revision_id',
    'before_hash',
    'operation',
    'start',
    'end',
    'replacement',
    'hypothesis',
    'failure_signature',
    'expected_behavior',
    'possible_regressions',
    'evidence_refs',
    'angle',
)


class GenerationJsonTests(unittest.TestCase):
    def test_duplicate_json_fields_are_not_a_valid_closed_model_output(self):
        from improvement_generation_protocol import parse_generation_output

        repeated_kind = (
            '{"version":1,"kind":"not_a_target_defect","kind":"patches",'
            '"reason":"x","evidence_refs":[]}'
        )
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            parse_generation_output(repeated_kind, {})

    def test_proposer_and_repair_receive_the_complete_closed_body_patch_contract(self):
        from improvement_generation_protocol import render_proposer_input, render_repair_input

        tuning = {'version': 1, 'kind': 'authorized_tuning', 'candidate_limit': 2}
        contract = json.loads(render_proposer_input(tuning))['output_contract']
        manifest = contract['patch_manifest']
        for field in PATCH_FIELDS:
            self.assertIn(field, manifest['required'])
        self.assertFalse(manifest['additionalProperties'])
        repair = {'authorized_input': tuning, 'invalid_output': 'untrusted', 'candidate_limit': 2}
        repaired = json.loads(render_repair_input(repair))
        self.assertEqual(repaired['output_contract'], contract)


if __name__ == '__main__':
    unittest.main()
