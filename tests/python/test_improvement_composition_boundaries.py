"""Composition edges: cold lineage reads and the owner's lifetime, without native readiness.

The successful compose stream borrowed below is the unexecuted storage control from
CompositionTests. Nothing here calls an account, a model, the CLI or a registry.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

from improvement_operation_adapter import ClaudeOperationAdapter
import test_improvement_compositions as compositions_fixture
import test_improvement_compose_admission as admission
import turn_context

COMPOSER_USAGE = {
    'experiment_id': 'compose-experiment',
    'operation_id': 'compose-operation',
    'attempt': 1,
    'execution_id': 'improvement_operation:compose-operation',
    'role': 'composer',
    'purpose': 'improve_compose',
    'learning_origin': 'compose',
}
FIRST_DECISION_SQL = (
    "SELECT result_json FROM improvement_events WHERE operation='native_image_decision' LIMIT 1"
)
FIRST_OBSERVATION_SQL = (
    'SELECT blob_hashes_json FROM improvement_operation_observations '
    'WHERE operation_id=? ORDER BY sequence LIMIT 1'
)


class _UndoEdit(Exception):
    """Raised inside a transaction so the temporary edit is rolled back."""


class ComposeMetadataTests(unittest.TestCase):
    def test_actual_usage_identity_accepts_only_the_closed_composer_purpose_pair(self):
        self.assertEqual(turn_context.execution_metadata(COMPOSER_USAGE), COMPOSER_USAGE)
        # Any other role/purpose, or an extra trial or readiness field, is not composer usage.
        not_composer = (
            {'purpose': 'improve_propose'},
            {'purpose': 'improve_evaluate'},
            {'role': 'improver'},
            {'trial_id': 'foreign-trial'},
            {'native_ready': True},
        )
        for change in not_composer:
            with self.subTest(change=change):
                self.assertIsNone(turn_context.execution_metadata({**COMPOSER_USAGE, **change}))


class CompositionBoundaryTests(unittest.IsolatedAsyncioTestCase):
    # Borrowed one at a time so CompositionTests' own tests are not run again here.
    _compositions = compositions_fixture.CompositionTests
    setUp = _compositions.setUp
    close_services = _compositions.close_services
    new_fixture = _compositions.new_fixture
    output = _compositions.output
    adapter = _compositions.adapter
    service = _compositions.service
    compose = _compositions.compose
    rows = _compositions.rows
    assert_no_composition = _compositions.assert_no_composition

    def load_staged_proposal(self, candidate, connection=None):
        """Read the staged draft back through the authoring reader, which re-checks lineage."""
        if connection is None:
            with closing(self.store._conn()) as own_connection:
                return self.load_staged_proposal(candidate, own_connection)
        authoring = self.execution.plans.authoring
        state = authoring._state(
            connection,
            self.owner,
            candidate['experiment_id'],
            candidate['target_id'],
            candidate['base_revision_id'],
            candidate['base_hash'],
        )
        observed_state, raw_target = authoring.observe(self.owner, state['target'])
        return authoring.read_proposal(
            connection, self.owner, candidate, state, observed_state, raw_target
        )

    def lineage_blob_hashes(self, operation_id):
        with closing(self.store._conn()) as connection:
            decision_row = connection.execute(FIRST_DECISION_SQL).fetchone()
            observation_row = connection.execute(FIRST_OBSERVATION_SQL, (operation_id,)).fetchone()
        return {
            'decision': json.loads(decision_row[0])['blob_hashes'][0],
            'observation': json.loads(observation_row[0])[0],
        }

    async def test_absent_durable_decision_or_observation_refuses_the_composed_proposal_reader(
        self,
    ):
        service = self.service()
        self.raw = json.dumps(self.output(), ensure_ascii=False)
        outcome = await self.compose(service)
        self.assertEqual(outcome['status'], 'candidate_staged', outcome)
        candidate = self.rows('improvement_skill_candidates')[-1]
        self.load_staged_proposal(candidate)

        # Hide each encrypted lineage record in turn; both readers must refuse.
        for kind, blob_hash in self.lineage_blob_hashes(outcome['operation_id']).items():
            blob_file = self.assets.blobs._path(self.owner.brain_id, blob_hash)
            saved_bytes = blob_file.read_bytes()
            try:
                blob_file.unlink()
                with self.subTest(kind=kind):
                    # The native result reader is the control: it must notice the gap too.
                    with self.assertRaises(admission.DENIED):
                        service.products.read(self.owner, outcome['operation_id'], 1)
                    with self.assertRaises(admission.DENIED):
                        self.load_staged_proposal(candidate)
            finally:
                blob_file.write_bytes(saved_bytes)
        self.load_staged_proposal(candidate)

        # A foreign call reference or model on the compose call row also breaks lineage.
        foreign_call_fields = (
            ('mirror_ref', 'foreign-compose-call'),
            ('model', 'foreign-compose-model'),
        )
        for column, foreign_value in foreign_call_fields:
            with (
                self.subTest(column=column),
                self.assertRaises(_UndoEdit),
                self.store._Tx(self.store) as connection,
            ):
                connection.execute(
                    'UPDATE agent_calls SET ' + column + '=? WHERE purpose=?',
                    (foreign_value, 'improve_compose'),
                )
                with self.assertRaises(admission.DENIED):
                    self.load_staged_proposal(candidate, connection)
                raise _UndoEdit()
        self.load_staged_proposal(candidate)
        self.assertEqual(self.queries, 1)

    async def test_same_signal_concurrent_callers_share_one_actual_owned_compose(self):
        service = self.service()
        first, second = await asyncio.gather(self.compose(service), self.compose(service))
        self.assertEqual(first, second)
        self.assertEqual(first['status'], 'keep_base', first)
        self.assertEqual((self.queries, self.adapter_closes), (1, 1))
        self.assertEqual(len(self.rows('improvement_operations')), 1)
        self.assertEqual(len(self.rows('improvement_compositions')), 1)

    async def test_close_drains_cancelled_slow_verifier_and_refuses_post_close_creation(self):
        service = self.service()
        verifier_entered = threading.Event()
        let_verifier_finish = threading.Event()
        verifier_left = threading.Event()

        def slow_verifier(adapter):
            verifier_entered.set()
            try:
                if not let_verifier_finish.wait(10):
                    raise AssertionError('Synthetic verifier was not released')
                return {'supported': True, 'capability_hash': 'c' * 64}
            finally:
                verifier_left.set()

        with patch.object(ClaudeOperationAdapter, 'verify', slow_verifier):
            compose_task = asyncio.create_task(self.compose(service))
            try:
                self.assertTrue(
                    await asyncio.to_thread(verifier_entered.wait, 5),
                    'Actual admission must reach verifier seam',
                )
                compose_task.cancel()
                close_task = asyncio.create_task(service.close())
                await asyncio.sleep(0.05)
                # close() has to wait for the verifier thread it still owns.
                self.assertFalse(
                    close_task.done(), 'Close must retain the actual blocked verifier owner'
                )
                self.assertFalse(verifier_left.is_set())
            finally:
                let_verifier_finish.set()
            compose_result, close_result = await asyncio.gather(
                compose_task, close_task, return_exceptions=True
            )
        self.assertIsInstance(compose_result, asyncio.CancelledError)
        self.assertIs(close_result, True)
        self.assertTrue(verifier_left.is_set(), 'Verifier thread must settle before close returns')
        self.assertEqual(self.rows('improvement_operations'), [])
        self.assertEqual(self.queries, 0)
        self.f.assert_no_new_call()
        self.assert_no_composition()


if __name__ == '__main__':
    unittest.main()
