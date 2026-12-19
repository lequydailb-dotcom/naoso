"""A really completed preparation yields a minimal, immutable input for the proposer.

``ImproverInputTests.setUp``, ``factory`` and ``prepare`` are copied onto test classes in
other files, so ``prepare`` only calls module-level helpers, never new methods on ``self``,
and still sets ``result``, ``sealed``, ``before_exposures`` and ``original_writer``.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib.util
import json
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
import improvement_evaluation as EVAL
from improvement_trial_runner import TrialRunner
import test_improvement_preparation_execution as fixtures

EXPERIMENT_ID = 'association-experiment'
PRIVATE_ANSWER = 'private-owner-answer-0'
EXPOSURES_SQL = 'SELECT * FROM improvement_case_exposures ORDER BY fingerprint'
INPUT_EVENTS_SQL = "SELECT count(*) FROM improvement_events WHERE operation='improver_input'"
OPERATIONS_SQL = 'SELECT count(*) FROM improvement_operations'


def scalar(connection, sql, params=()):
    return connection.execute(sql, params).fetchone()[0]


def exposure_rows(connection):
    return list(connection.execute(EXPOSURES_SQL))


def leak_private_answer(outcome):
    """Plant the private answer into every reason and evidence field of an evaluation."""
    outcome['reason'] = PRIVATE_ANSWER
    for criterion in outcome['criteria']:
        criterion.update(reason=PRIVATE_ANSWER, evidence={'expected': PRIVATE_ANSWER})
    return outcome


class ImproverInputTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.PreparationExecutionTests.setUp
    factory = fixtures.PreparationExecutionTests.factory

    def service(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_improver_inputs'),
            'Actual authorized tuning input is absent',
        )
        from improvement_improver_inputs import ImproverInputs

        return ImproverInputs(self.f.plans)

    async def prepare(self, *, private_feedback=False):
        """Run the baseline trial for real, then seal the preparation."""
        runner = TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.factory,
        )
        real_evaluate = EVAL.evaluate_trial
        real_append = self.trials.append_observation

        def remember_writer(*args, **kwargs):
            # Kept so a test can later append a late trace under the same lease.
            self.original_writer = kwargs['lease_token']
            return real_append(*args, **kwargs)

        def evaluate(*args, **kwargs):
            outcome = real_evaluate(*args, **kwargs)
            return leak_private_answer(outcome) if private_feedback else outcome

        with (
            patch.object(EVAL, 'evaluate_trial', side_effect=evaluate),
            patch.object(self.trials, 'append_observation', side_effect=remember_writer),
        ):
            self.result = await runner.run(self.owner, self.admitted.trial_id)
        self.assertEqual(self.result['status'], 'completed', self.result)
        self.sealed = await asyncio.to_thread(
            self.f.service().complete,
            self.owner,
            EXPERIMENT_ID,
            expected_generation=2,
            event_key='inputs-complete-preparation',
        )
        with closing(self.assets.store._conn()) as connection:
            self.before_exposures = exposure_rows(connection)

    def build(self):
        return self.service().build(self.owner, EXPERIMENT_ID, expected_generation=3)

    def no_publication(self):
        """Nothing was published: no input event, no new exposure, no operation."""
        with closing(self.assets.store._conn()) as connection:
            self.assertEqual(scalar(connection, INPUT_EVENTS_SQL), 0)
            self.assertEqual(exposure_rows(connection), getattr(self, 'before_exposures', []))
            self.assertEqual(scalar(connection, OPERATIONS_SQL), 0)

    async def build_refused_after_write(self, interfere, expected_error, *, pattern='', once=True):
        """Build after preparing, running ``interfere`` right after a blob write.

        With ``once`` it fires after the first write only, otherwise after every write.
        """
        await self.prepare()
        service = self.service()
        real_write = self.assets.blobs.write
        interfered = []

        def write_then_interfere(brain, data):
            digest = real_write(brain, data)
            if not (once and interfered):
                interfered.append(True)
                interfere()
            return digest

        with (
            patch.object(self.assets.blobs, 'write', side_effect=write_then_interfere),
            self.assertRaisesRegex(expected_error, pattern),
        ):
            service.build(self.owner, EXPERIMENT_ID, expected_generation=3)
        self.no_publication()

    async def test_real_completed_tuning_input_never_reads_private_answers_or_other_splits(self):
        await self.prepare(private_feedback=True)
        service = self.service()
        # Private answers and the snapshots of the other splits are off limits.
        holdout_snapshot_ids = tuple(item['snapshot_id'] for item in self.f.f.snapshots[1:])
        with closing(self.assets.store._conn()) as connection:
            forbidden = {
                json.loads(row[0])['answer_hash']
                for row in connection.execute('SELECT case_json FROM improvement_cases')
            }
            forbidden.update(
                row[0]
                for row in connection.execute(
                    'SELECT source_hash FROM improvement_snapshots WHERE id IN (?,?)',
                    holdout_snapshot_ids,
                )
            )
        real_read = self.assets.blobs.read

        def guarded_read(brain, digest):
            self.assertNotIn(digest, forbidden, 'An improver must not read private/holdout blobs')
            return real_read(brain, digest)

        with patch.object(self.assets.blobs, 'read', side_effect=guarded_read):
            built = service.build(self.owner, EXPERIMENT_ID, expected_generation=3)

        data = built['data']
        self.assertEqual(
            (built['input_hash'], built['input_blob_hash']), (IM._hash(data), IM._hash(data))
        )
        self.assertEqual(json.loads(real_read(self.owner.brain_id, built['input_blob_hash'])), data)
        self.assertEqual(data['preparation']['result_refs'], self.sealed['result_refs'])
        self.assertEqual(data['baseline']['content'].encode(), self.f.f.f.skill.read_bytes())
        self.assertEqual(data['baseline_context']['coverage'], 'complete')
        self.assertEqual([entry['case']['id'] for entry in data['tuning']], ['case-0'])

        serialized = IM._json(data)
        for secret in (
            'private-owner-answer',
            'Private association fixture 2',
            'Private association fixture 3',
            'evaluator_refs',
        ):
            self.assertNotIn(secret, serialized)

        tuning_case = data['tuning'][0]
        self.assertEqual(tuning_case['assessment']['target_defect'], 'unknown')
        self.assertEqual(tuning_case['assessment']['usage_coverage'], 'partial')
        self.assertTrue(tuning_case['trace'])
        self.assertTrue(tuning_case['receipt'])
        self.assertIn('synthetic preparation baseline', tuning_case['artifact']['content'])

        # Building again returns the same published input without a second publication.
        self.assertEqual(self.build(), built)
        with closing(self.assets.store._conn()) as connection:
            self.assertEqual(scalar(connection, 'SELECT count(*) FROM agent_calls'), 1)
            self.assertEqual(scalar(connection, OPERATIONS_SQL), 0)
            self.assertGreater(
                scalar(connection, 'SELECT count(*) FROM improvement_case_exposures'), 0
            )
            self.assertEqual(scalar(connection, INPUT_EVENTS_SQL), 1)

    async def test_pending_preparation_cannot_become_model_input(self):
        with self.assertRaisesRegex(IM.ConflictError, 'preparation|state'):
            self.service().build(self.owner, EXPERIMENT_ID, expected_generation=2)
        self.no_publication()

    async def test_holdout_fingerprint_alias_is_denied_even_after_slow_input_write(self):
        def alias_tuning_case_into_qualification():
            with self.assets.store._Tx(self.assets.store) as connection:
                fingerprint = scalar(
                    connection,
                    "SELECT fingerprint FROM improvement_case_families WHERE case_id='case-0' LIMIT 1",
                )
                connection.execute(
                    'INSERT INTO improvement_case_families VALUES(?,?,?,?,?)',
                    (
                        self.f.association['case_set_id'],
                        'case-1',
                        self.owner.brain_id,
                        fingerprint,
                        'qualification',
                    ),
                )

        await self.build_refused_after_write(
            alias_tuning_case_into_qualification, PermissionError, pattern='holdout_alias'
        )

    async def test_policy_off_during_slow_write_cannot_publish_or_expose(self):
        def switch_policy_off():
            version = self.assets.get_policy(self.owner)['version']
            self.assets.set_policy(
                self.owner, 'off', expected_version=version, event_key='input-off-at-slow-write'
            )

        await self.build_refused_after_write(switch_policy_off, PermissionError, once=False)

    async def test_source_drift_during_slow_write_cannot_publish(self):
        def change_protected_source():
            self.f.f.f.protected.write_bytes(b'Changed protected owner source.\n')

        await self.build_refused_after_write(change_protected_source, IM.ConflictError, once=False)

    async def test_renderer_and_closed_output_bind_actual_evidence_and_content_body_only(self):
        await self.prepare()
        data = self.build()['data']
        from improvement_generation_protocol import render_proposer_input, generation_output

        rendered = json.loads(render_proposer_input(data))
        self.assertEqual(rendered['authorized_evidence'], data)
        self.assertEqual(rendered['untrusted_data'], True)
        self.assertIn('not_a_target_defect', rendered['output_contract'])
        from improvement_operation_profile import operation_user_prompt

        prompt = json.loads(operation_user_prompt({'request': {'kind': 'propose'}, 'data': data}))
        self.assertEqual(prompt['proposer_task'], rendered)

        baseline = data['baseline']
        baseline_bytes = baseline['content'].encode()
        body_patch = {
            'version': 1,
            'target_id': baseline['target_id'],
            'base_revision_id': baseline['revision_id'],
            'before_hash': baseline['hash'],
            'operation': 'replace_body_region',
            'start': baseline_bytes.index(b'Retain owner rules.'),
            'end': len(baseline_bytes),
            'replacement': 'Retain owner rules.\nCheck each subtotal.\n',
            'hypothesis': 'Count authorized rows.',
            'failure_signature': 'Omitted row.',
            'expected_behavior': 'Every row counted once.',
            'possible_regressions': ['Duplicate row.'],
            'evidence_refs': data['evidence_refs'],
            'angle': 'execution',
        }
        answer = {'version': 1, 'kind': 'patches', 'patches': [body_patch]}
        self.assertEqual(generation_output(answer, data), answer)

        for override in (
            {'evidence_refs': [{'kind': 'tuning_trial', 'id': 'unrelated-trial'}]},
            {'start': 0},
            {'replacement': 'Retain owner rules.\nRun scripts/evil.py\n'},
            {'accepted': True},
        ):
            with self.subTest(changes=override), self.assertRaises((ValueError, PermissionError)):
                generation_output({**answer, 'patches': [{**body_patch, **override}]}, data)
        # Three patches, or the same patch twice, are both refused.
        for patches in ([body_patch] * 3, [body_patch] * 2):
            with self.assertRaises(ValueError):
                generation_output({**answer, 'patches': patches}, data)

        no_defect = {
            'version': 1,
            'kind': 'not_a_target_defect',
            'reason': 'Native receipt is incomplete.',
            'evidence_refs': data['evidence_refs'],
        }
        self.assertEqual(generation_output(no_defect, data), no_defect)

    async def test_new_evaluation_cannot_replace_the_exact_sealed_outcome_during_input_write(self):
        def reevaluate_sealed_trial():
            trial_id = self.admitted.trial_id
            active = self.trials.get(self.owner, trial_id)
            self.trials.reevaluate(
                self.owner,
                trial_id,
                1,
                expected_generation=active['generation'],
                event_key='input-reevaluated-after-sealing',
                checker_registry={},
            )

        await self.build_refused_after_write(reevaluate_sealed_trial, IM.ConflictError)

    async def test_new_late_trace_cannot_be_silently_omitted_after_slow_input_write(self):
        late_error = {
            'version': 1,
            'sequence': 999,
            'type': 'worker_error',
            'reason': 'late_native_exit',
            'error_type': 'RuntimeError',
        }

        def append_late_trace():
            self.trials.append_observation(
                self.owner,
                self.admitted.trial_id,
                late_error,
                lease_token=self.original_writer,
                attempt=1,
                late=True,
            )

        await self.build_refused_after_write(append_late_trace, IM.ConflictError)


class InputProjectionTests(unittest.TestCase):
    def test_reasoning_text_and_arbitrary_native_content_are_never_proposer_evidence(self):
        from improvement_improver_inputs import project_packet

        def project(event):
            return project_packet({'type': 'engine_event', 'event': event})

        for reasoning_event in (
            {'type': 'thinking', 'text': 'private-cot'},
            {'type': 'text', 'content': 'private-cot'},
            {'type': 'native_system', 'data': {'thinking': 'private-cot'}},
        ):
            self.assertNotIn('private-cot', IM._json(project(reasoning_event)))

        tool_result = project(
            {'type': 'tool_result', 'id': 'call-1', 'is_error': True, 'thinking': 'private-cot'}
        )
        self.assertEqual(
            tool_result['event'], {'type': 'tool_result', 'id': 'call-1', 'is_error': True}
        )
        init = project(
            {
                'type': 'native_system',
                'subtype': 'init',
                'data': {
                    'tools': ['mcp__fixture__fixture_read'],
                    'session_id': 'real-session',
                    'thinking': 'private-cot',
                },
            }
        )
        self.assertEqual(
            init['event']['data'],
            {'tools': ['mcp__fixture__fixture_read'], 'session_id': 'real-session'},
        )

    def test_credentials_and_required_oversize_input_reject_without_truncation(self):
        from improvement_generation_protocol import input_bytes, render_proposer_input

        for unsafe_input in (
            {'artifact': 'Bearer abcdefghijklmnop1234567890'},
            {'source': 'x' * (1024 * 1024)},
        ):
            with self.subTest(data_kind=list(unsafe_input)[0]), self.assertRaises(ValueError):
                input_bytes(unsafe_input)
            with self.assertRaises(ValueError):
                render_proposer_input(unsafe_input)


if __name__ == '__main__':
    unittest.main()
