"""Sealed preparation plus native role products publish atomic A drafts."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib.util
import json
import threading
import unittest
from contextlib import aclosing, closing
from unittest.mock import patch

import improvement_store as improvement_store_mod
from improvement_operation_execution import OperationExecution
from improvement_operation_runner import OperationRunner
from improvement_operation_tasks import OperationTasks
from improvement_trial_service import OwnerTrialService
import test_improvement_improver_inputs as inputs
import test_improvement_operation_runner as native_module


class ProposalTests(unittest.IsolatedAsyncioTestCase):
    setUp = inputs.ImproverInputTests.setUp
    factory = inputs.ImproverInputTests.factory
    prepare = inputs.ImproverInputTests.prepare
    adapter = native_module.OperationRunnerTests.adapter

    def body_patch(self, replacement='Retain owner rules.\nCheck each subtotal.\n'):
        unparsed, destination = self.f.f.f.skill.read_bytes(), self.f.f.f.target
        return {
            'version': 1,
            'target_id': destination['target_id'],
            'base_revision_id': destination['revision_id'],
            'before_hash': destination['source_hash'],
            'operation': 'replace_body_region',
            'start': unparsed.index(b'Retain owner rules.'),
            'end': len(unparsed),
            'replacement': replacement,
            'hypothesis': 'Count every authorized row.',
            'failure_signature': 'Omitted subtotal.',
            'expected_behavior': 'Every row counted once.',
            'possible_regressions': ['Duplicate row.'],
            'evidence_refs': [{'kind': 'tuning_trial', 'id': self.admitted.trial_id}],
            'angle': 'execution',
        }

    async def service(self, bodies=None):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_proposals'),
            'Actual generated proposal workflow is absent',
        )
        await self.prepare()
        self.execution = OperationExecution(self.f.plans, OwnerTrialService(self.host))
        self.acked, self.closed = asyncio.Event(), asyncio.Event()
        self.hang = False
        self.base_raw = self.f.f.f.skill.read_bytes()
        self.body = json.dumps({'version': 1, 'kind': 'patches', 'patches': [self.body_patch()]})
        delegate = self.adapter
        self.bodies = list(bodies) if bodies is not None else []

        def bridge(pin, **named):
            if self.bodies:
                self.body = self.bodies.pop(0)
            return delegate(pin, **named)

        self.runner = OperationRunner(self.execution, adapter_factory=bridge)
        self.tasks = OperationTasks(self.execution, self.runner)
        from improvement_proposals import ProposalService

        subject_item = ProposalService(self.execution, self.tasks)
        self.addAsyncCleanup(subject_item.close)
        self.enterContext(
            patch(
                'improvement_operation_adapter.ClaudeOperationAdapter.verify',
                return_value={'supported': True, 'capability_hash': 'c' * 64},
            )
        )
        return subject_item

    async def generate(self, subject, event_key='owner-generate-proposals'):
        return await subject.generate(
            self.owner, 'association-experiment', expected_generation=3, event_key=event_key
        )

    def counts(self):
        with closing(self.assets.store._conn()) as conn:
            return tuple(
                conn.execute('SELECT count(*) FROM ' + relation).fetchone()[0]
                for relation in (
                    'improvement_skill_candidates',
                    'improvement_generated_candidates',
                    'improvement_proposal_publications',
                )
            )

    async def test_actual_native_result_stages_bound_unreviewed_draft_and_replay_never_queries(
        self,
    ):
        subject_item = await self.service()
        outcome = await self.generate(subject_item)
        self.assertEqual(outcome['status'], 'proposals_staged', outcome)
        self.assertEqual(outcome['native_verdict'], 'unknown')
        self.assertFalse(outcome['business_proof'])
        self.assertEqual(self.counts(), (1, 1, 1))
        with closing(self.assets.store._conn()) as conn:
            contender = conn.execute('SELECT * FROM improvement_skill_candidates').fetchone()
            hyperlink = conn.execute('SELECT * FROM improvement_generated_candidates').fetchone()
            invocation = conn.execute(
                "SELECT * FROM agent_calls WHERE purpose='improve_propose'"
            ).fetchone()
            self.assertEqual(contender['semantic_status'], 'unreviewed')
            self.assertIsNone(contender['authority_id'])
            self.assertEqual(hyperlink['operation_id'], outcome['operation_id'])
            self.assertEqual(hyperlink['result_id'], outcome['result_id'])
            self.assertEqual(invocation['status'], 'ok')
            self.assertIsNotNone(invocation['engine_at'])
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.native_queries, 1)
        self.assertEqual(self.f.f.f.skill.read_bytes(), self.base_raw)
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='proposal-off-after-stage'
        )
        with patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Replay must be cold')
        ):
            self.assertEqual(await self.generate(subject_item), outcome)
        self.assertEqual(self.native_queries, 1)

    async def test_malformed_batch_gets_one_actual_repair_with_same_input_and_allowance(self):
        valid = json.dumps({'version': 1, 'kind': 'patches', 'patches': [self.body_patch()]})
        subject_item = await self.service(['not JSON', valid])
        outcome = await self.generate(subject_item)
        self.assertEqual(outcome['status'], 'proposals_staged', outcome)
        self.assertEqual(self.counts(), (1, 1, 1))
        self.assertEqual(self.native_queries, 2)
        with closing(self.assets.store._conn()) as conn:
            db_rows = list(conn.execute('SELECT * FROM improvement_operations ORDER BY created_at'))
            self.assertEqual([db_row['kind'] for db_row in db_rows], ['propose', 'repair'])
            self.assertEqual(db_rows[1]['parent_id'], db_rows[0]['id'])
            pristine = json.loads(
                self.assets.blobs.read(self.owner.brain_id, db_rows[0]['input_blob_hash'])
            )
            repair = json.loads(
                self.assets.blobs.read(self.owner.brain_id, db_rows[1]['input_blob_hash'])
            )
            self.assertEqual(repair['authorized_input'], pristine)
            self.assertEqual(repair['candidate_limit'], pristine['candidate_limit'])
            self.assertEqual(repair['invalid_output'], 'not JSON')

    async def test_invalid_repair_may_not_loop_or_partially_stage_a_valid_first_patch(self):
        initial = self.body_patch()
        invalid = {'version': 1, 'kind': 'patches', 'patches': [initial, {**initial, 'start': 0}]}
        subject_item = await self.service([json.dumps(invalid), json.dumps(invalid)])
        outcome = await self.generate(subject_item)
        self.assertEqual(outcome['status'], 'invalid_output', outcome)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(self.native_queries, 2)
        self.assertEqual(await self.generate(subject_item), outcome)
        self.assertEqual(self.native_queries, 2)

    async def test_not_target_defect_is_an_actual_outcome_without_inventing_a_contender(self):
        shut = {
            'version': 1,
            'kind': 'not_a_target_defect',
            'reason': 'Baseline native evidence is incomplete.',
            'evidence_refs': [{'kind': 'tuning_trial', 'id': self.admitted.trial_id}],
        }
        subject_item = await self.service([json.dumps(shut)])
        outcome = await self.generate(subject_item)
        self.assertEqual(outcome['status'], 'not_a_target_defect', outcome)
        self.assertEqual(self.counts(), (0, 0, 1))
        self.assertEqual(self.native_queries, 1)

    async def test_stale_owner_source_after_model_may_not_stage(self):
        subject_item = await self.service()
        do_publish = subject_item._publish

        def wander(*positional, **named):
            self.f.f.f.protected.write_bytes(b'Changed owner instructions after model output.\n')
            return do_publish(*positional, **named)

        with (
            patch.object(subject_item, '_publish', side_effect=wander),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            await self.generate(subject_item)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(self.native_queries, 1)

    async def test_parallel_manual_slot_turns_down_whole_generated_batch(self):
        subject_item = await self.service()
        do_publish = subject_item._publish

        def stage_manual(*positional, **named):
            self.f.plans.authoring.stage(
                self.owner,
                'association-experiment',
                self.body_patch(),
                event_key='manual-during-model-generation',
            )
            return do_publish(*positional, **named)

        with (
            patch.object(subject_item, '_publish', side_effect=stage_manual),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            await self.generate(subject_item)
        self.assertEqual(self.counts(), (1, 0, 0))

    async def test_second_stage_failure_rolls_back_first_contender_and_generated_links(self):
        subject_item = await self.service(
            [
                json.dumps(
                    {
                        'version': 1,
                        'kind': 'patches',
                        'patches': [
                            self.body_patch(),
                            self.body_patch('Retain owner rules.\nCheck every document total.\n'),
                        ],
                    }
                )
            ]
        )
        phase = self.f.plans.authoring._stage_in
        calls = 0

        def fail_second(*positional, **named):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError('Synthetic publication interruption')
            return phase(*positional, **named)

        with (
            patch.object(self.f.plans.authoring, '_stage_in', side_effect=fail_second),
            self.assertRaises(OSError),
        ):
            await self.generate(subject_item)
        self.assertEqual(self.counts(), (0, 0, 0))
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM improvement_events WHERE operation='skill_candidate_stage'"
                ).fetchone()[0],
                0,
            )

    async def test_actual_call_model_mismatch_before_product_read_may_not_publish(self):
        subject_item = await self.service()
        read = subject_item._read_product

        def alien(*positional, **named):
            with self.assets.store._Tx(self.assets.store) as conn:
                conn.execute(
                    "UPDATE agent_calls SET model='foreign-model' WHERE purpose='improve_propose'"
                )
            return read(*positional, **named)

        with (
            patch.object(subject_item, '_read_product', side_effect=alien),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            await self.generate(subject_item)
        self.assertEqual(self.counts(), (0, 0, 0))

    async def test_wind_down_owns_sluggish_input_thread_and_never_probes_after_close(self):
        subject_item = await self.service()
        began, let_go = asyncio.Event(), threading.Event()
        event_loop, build = asyncio.get_running_loop(), subject_item.inputs.build

        def lagging(*positional, **named):
            event_loop.call_soon_threadsafe(began.set)
            if not let_go.wait(10):
                raise AssertionError('Input thread was not released')
            return build(*positional, **named)

        with (
            patch.object(subject_item.inputs, 'build', side_effect=lagging),
            patch(
                'improvement_operation_adapter.ClaudeOperationAdapter.verify',
                return_value={'supported': True, 'capability_hash': 'c' * 64},
            ) as verify,
        ):
            job = asyncio.create_task(self.generate(subject_item))
            await asyncio.wait_for(began.wait(), 10)
            closer = asyncio.create_task(subject_item.close())
            try:
                await asyncio.sleep(0.03)
                self.assertFalse(closer.done())
            finally:
                let_go.set()
            await asyncio.wait_for(closer, 10)
            with self.assertRaisesRegex(RuntimeError, 'closed'):
                await job
            verify.assert_not_called()
        self.assertEqual(self.counts(), (0, 0, 0))
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_operations').fetchone()[0], 0
            )

    async def test_recurring_http_cancellation_and_wind_down_flush_actual_marked_worker(self):
        subject_item = await self.service()
        self.hang = True
        job = asyncio.create_task(self.generate(subject_item))
        await asyncio.wait_for(self.acked.wait(), 10)
        job.cancel()
        await asyncio.sleep(0)
        job.cancel()
        await asyncio.sleep(0.03)
        self.assertFalse(job.done())
        await asyncio.wait_for(subject_item.close(), 10)
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertTrue(self.closed.is_set())
        self.assertFalse(subject_item._operations)
        self.assertFalse(self.tasks._tasks)
        self.assertEqual(self.counts(), (0, 0, 0))
        with closing(self.assets.store._conn()) as conn:
            invocation = conn.execute(
                "SELECT * FROM agent_calls WHERE purpose='improve_propose'"
            ).fetchone()
            self.assertIsNotNone(invocation['engine_at'])
            self.assertEqual(invocation['status'], 'interrupted')

    async def test_close_waits_for_publication_thread_after_native_row_is_finished(self):
        subject_item = await self.service()
        began, let_go = asyncio.Event(), threading.Event()
        event_loop, do_publish = asyncio.get_running_loop(), subject_item._publish

        def lagging(*positional, **named):
            event_loop.call_soon_threadsafe(began.set)
            if not let_go.wait(10):
                raise AssertionError('Publisher thread was not released')
            return do_publish(*positional, **named)

        with patch.object(subject_item, '_publish', side_effect=lagging):
            job = asyncio.create_task(self.generate(subject_item))
            await asyncio.wait_for(began.wait(), 15)
            closer = asyncio.create_task(subject_item.close())
            try:
                await asyncio.sleep(0.03)
                self.assertFalse(closer.done())
                self.assertFalse(job.done())
                with closing(self.assets.store._conn()) as conn:
                    self.assertEqual(
                        conn.execute('SELECT status FROM improvement_operations').fetchone()[0],
                        'completed',
                    )
            finally:
                let_go.set()
            await asyncio.wait_for(closer, 10)
            with self.assertRaisesRegex(RuntimeError, 'closed'):
                await job
        self.assertEqual(self.counts(), (0, 0, 0))

    async def test_abort_of_finished_native_role_fences_a_waiting_publication(self):
        subject_item = await self.service()
        do_publish = subject_item._publish

        def cancel(principal, payload, event_key, begun, product, batch, basis=None):
            db_row = self.execution.get(principal, product['row']['id'])
            self.execution.cancel(
                principal,
                db_row['operation_id'],
                expected_generation=db_row['generation'],
                event_key='owner-cancel-completed-proposer',
            )
            return do_publish(principal, payload, event_key, begun, product, batch, basis)

        with (
            patch.object(subject_item, '_publish', side_effect=cancel),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            await self.generate(subject_item)
        self.assertEqual(self.counts(), (0, 0, 0))

    async def test_two_genuine_drafts_preserve_the_present_owner_region_without_new_grants(self):
        batch = {
            'version': 1,
            'kind': 'patches',
            'patches': [
                self.body_patch(),
                self.body_patch('Retain owner rules.\nCheck the document grand total.\n'),
            ],
        }
        subject_item = await self.service([json.dumps(batch)])
        patch_body = self.body_patch()
        grant = self.f.plans.authoring.declare_region(
            self.owner,
            'association-experiment',
            patch_body['base_revision_id'],
            patch_body['start'],
            patch_body['end'],
            expected_target_generation=1,
            event_key='existing-owner-generated-region',
        )
        outcome = await self.generate(subject_item)
        self.assertEqual(outcome['status'], 'proposals_staged', outcome)
        self.assertEqual(self.counts(), (2, 2, 1))
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                [
                    db_row[0]
                    for db_row in conn.execute(
                        'SELECT authority_id FROM improvement_skill_candidates ORDER BY ordinal'
                    )
                ],
                [grant['authority_id'], grant['authority_id']],
            )
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_candidate_authorities').fetchone()[
                    0
                ],
                1,
            )
        self.assertEqual(self.f.f.f.skill.read_bytes(), self.base_raw)

    async def test_unqualified_precheck_creates_no_role_operation_or_call(self):
        subject_item = await self.service()
        with (
            patch(
                'improvement_operation_adapter.ClaudeOperationAdapter.verify',
                return_value={'supported': False},
            ),
            self.assertRaisesRegex(ValueError, 'native_unavailable'),
        ):
            await self.generate(subject_item)
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_operations').fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM agent_calls WHERE purpose='improve_propose'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(self.counts(), (0, 0, 0))

    async def test_absent_native_inventory_may_not_be_repaired_into_permission(self):
        subject_item = await self.service()
        maker = self.runner.adapter_factory

        def missing(*positional, **named):
            bridge = maker(*positional, **named)
            carry_out = bridge.execute

            async def flow(*values):
                async with aclosing(carry_out(*values)) as frames:
                    async for frame in frames:
                        frame = copy.deepcopy(frame)
                        if (
                            frame['type'] == 'engine_event'
                            and frame['event']['type'] == 'native_system'
                        ):
                            frame['event']['data'].pop('tools', None)
                        yield frame

            bridge.execute = flow
            return bridge

        self.runner.adapter_factory = missing
        with self.assertRaisesRegex(PermissionError, 'native_evidence'):
            await self.generate(subject_item)
        self.assertEqual(self.counts(), (0, 0, 0))
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_operations').fetchone()[0], 1
            )

    async def test_one_manual_slot_and_two_same_key_callers_only_create_the_last_genuine_draft(
        self,
    ):
        subject_item = await self.service()
        self.f.plans.authoring.stage(
            self.owner,
            'association-experiment',
            self.body_patch('Retain owner rules.\nCheck manually chosen totals.\n'),
            event_key='manual-before-generated-last-slot',
        )
        initial, next_one = await asyncio.gather(
            self.generate(subject_item), self.generate(subject_item)
        )
        self.assertEqual(initial, next_one)
        self.assertEqual(initial['status'], 'proposals_staged', initial)
        self.assertEqual(self.counts(), (2, 1, 1))
        self.assertEqual(initial['candidates'][0]['ordinal'], 2)
        self.assertEqual(self.native_queries, 1)


class GenerationJsonTests(unittest.TestCase):
    def test_twin_json_fields_are_not_a_valid_closed_model_output(self):
        from improvement_generation_protocol import parse_generation_output

        unparsed = '{"version":1,"kind":"not_a_target_defect","kind":"patches","reason":"x","evidence_refs":[]}'
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            parse_generation_output(unparsed, {})

    def test_proposer_and_repair_receive_the_finished_closed_body_patch_contract(self):
        from improvement_generation_protocol import render_proposer_input, render_repair_input

        pristine = {'version': 1, 'kind': 'authorized_tuning', 'candidate_limit': 2}
        contract = json.loads(render_proposer_input(pristine))['output_contract']
        mandatory = contract['patch_manifest']['required']
        for attribute_name in (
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
        ):
            self.assertIn(attribute_name, mandatory)
        self.assertFalse(contract['patch_manifest']['additionalProperties'])
        repaired = json.loads(
            render_repair_input(
                {'authorized_input': pristine, 'invalid_output': 'untrusted', 'candidate_limit': 2}
            )
        )
        self.assertEqual(repaired['output_contract'], contract)


if __name__ == '__main__':
    unittest.main()
