"""Role workflows refuse an out-of-date schema before touching the native preflight.

Both the proposer and the semantic reviewer are covered. Each suite borrows
its fixtures from the full proposal/review test classes, re-runs one of their
happy-path tests to show the normal flow still works, and then adds two
admission checks: a missing scope trigger must be caught before the native
probe runs, and output produced from an unrelated input must never be
published as if it belonged to the experiment.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
import test_improvement_proposals as proposer
import test_improvement_semantic_review as reviewer

NATIVE_VERIFY = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'
SCOPE_TRIGGER = 'improvement_operation_attempt_scope'


async def wrong_input_product(test, subject, snapshot, *, kind, candidate_id=None):
    """Run a real host operation whose input deliberately has nothing to do with the experiment."""
    unrelated = {'task': 'Unrelated input without the authorized experiment projection.'}
    input_blob = test.assets.blobs.write(test.owner.brain_id, IM._json(unrelated).encode())
    prepared = snapshot['prepared'][0]
    semantic = kind == 'semantic'
    request = {
        'version': 1,
        'experiment_id': prepared['experiment_id'],
        'context_id': prepared['context_id'],
        'definition_hash': IM._hash(prepared),
        'kind': kind,
        'role': 'semantic_reviewer' if semantic else 'improver',
        'purpose': 'improve_evaluate' if semantic else 'improve_propose',
        'candidate_id': candidate_id,
        'parent_id': None,
        'input_hash': input_blob,
    }
    store = test.assets.store
    with store._Tx(store) as connection:
        record = subject.execution.records._create_in(
            connection,
            test.owner,
            request,
            input_blob,
            expected_generation=3,
            event_key='actual-wrong-input-' + kind,
        )
    operation_id = record['operation_id']
    await subject.tasks.start(
        test.owner, operation_id, expected_generation=1, event_key='native-wrong-input-' + kind
    )
    outcome = await subject.tasks.join(test.owner, operation_id)
    test.assertEqual(outcome['status'], 'completed', outcome)
    return record, subject._read_product(test.owner, operation_id)


class AdmissionChecks:
    """Helpers shared by both suites; mixed into the IsolatedAsyncioTestCase classes."""

    def count_rows(self, table):
        with closing(self.assets.store._conn()) as connection:
            return connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def drop_scope_trigger(self):
        store = self.assets.store
        with store._Tx(store) as connection:
            connection.execute(f'DROP TRIGGER {SCOPE_TRIGGER}')

    async def expect_schema_refusal(self, start_operation):
        # If the stale schema slipped through, the native probe would run and blow up loudly.
        probe_guard = patch(
            NATIVE_VERIFY, side_effect=AssertionError('Stale schema reached native probe')
        )
        with probe_guard, self.assertRaisesRegex(IM.ConflictError, 'schema_changed'):
            await start_operation()
        self.assertEqual(self.count_rows('improvement_operations'), 0)


class ProposalAdmissionTests(AdmissionChecks, unittest.IsolatedAsyncioTestCase):
    _base = proposer.ProposalTests
    setUp = _base.setUp
    factory = _base.factory
    prepare = _base.prepare
    adapter = _base.adapter
    body_patch = _base.body_patch
    service = _base.service
    generate = _base.generate
    counts = _base.counts
    test_normal_proposer_still_preserves_real_unreviewed_draft = (
        _base.test_actual_native_result_stages_bound_unreviewed_draft_and_replay_never_queries
    )
    test_normal_repair_still_binds_original_input = (
        _base.test_malformed_batch_gets_one_actual_repair_with_same_input_and_allowance
    )

    async def test_stale_schema_rejects_proposer_before_native_probe(self):
        subject = await self.service()
        self.drop_scope_trigger()
        await self.expect_schema_refusal(lambda: self.generate(subject))

    async def test_real_proposer_output_from_unrelated_input_cannot_claim_tuning_lineage(self):
        subject = await self.service()
        with closing(self.assets.store._conn()) as connection:
            snapshot = subject.inputs._snapshot(connection, self.owner, 'association-experiment', 3)
        built = subject.inputs.build(self.owner, 'association-experiment', expected_generation=3)
        record, product = await wrong_input_product(self, subject, snapshot, kind='propose')

        started = {
            'state': snapshot,
            'data': built['data'],
            'operation_id': record['operation_id'],
            'generation': 4,
        }
        request_body = {'experiment_id': 'association-experiment', 'expected_generation': 3}
        proposals = json.loads(product['raw'])
        with self.assertRaisesRegex(IM.ConflictError, 'input_changed'):
            subject._publish(
                self.owner,
                request_body,
                'forbidden-unrelated-proposer-publication',
                started,
                product,
                proposals,
            )
        self.assertEqual(self.count_rows('improvement_skill_candidates'), 0)


class SemanticAdmissionTests(AdmissionChecks, unittest.IsolatedAsyncioTestCase):
    _base = reviewer.SemanticReviewTests
    setUp = _base.setUp
    factory = _base.factory
    prepare = _base.prepare
    adapter = _base.adapter
    body_patch = _base.body_patch
    service = _base.service
    review = _base.review
    assert_unreviewed = _base.assert_unreviewed
    test_normal_reviewer_still_keeps_native_unknown = (
        _base.test_actual_review_receipt_keeps_model_pass_and_native_unknown_distinct
    )

    async def test_stale_schema_rejects_reviewer_before_native_probe(self):
        subject = await self.service()
        self.drop_scope_trigger()
        await self.expect_schema_refusal(lambda: self.review(subject))

    async def test_real_reviewer_output_from_unrelated_input_cannot_mint_semantic_receipt(self):
        subject = await self.service()
        candidate_id = self.candidate['candidate_id']
        snapshot = subject._snapshot(self.owner, candidate_id, 3)
        record, product = await wrong_input_product(
            self, subject, snapshot, kind='semantic', candidate_id=candidate_id
        )

        started = {
            'snapshot': snapshot,
            'operation_id': record['operation_id'],
            'generation': 4,
            'experiment_id': 'association-experiment',
        }
        request_body = {'candidate_id': candidate_id, 'expected_generation': 3}
        with self.assertRaisesRegex(IM.ConflictError, 'input_changed'):
            subject._publish(
                self.owner, request_body, 'forbidden-unrelated-semantic-receipt', started, product
            )
        self.assertEqual(self.count_rows('improvement_semantic_receipts'), 0)


if __name__ == '__main__':
    unittest.main()
