"""Edges of composition: cold lineage reads and the owner's lifetime, never native readiness.

The successful compose stream borrowed here is the unexecuted storage control of
CompositionTests. No account, model, CLI or registry is ever called.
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

REFUSED = admission.DENIED
SUPPORTED = {'supported': True, 'capability_hash': 'c' * 64}

USAGE = dict(
    experiment_id='compose-experiment',
    operation_id='compose-operation',
    attempt=1,
    execution_id='improvement_operation:compose-operation',
    role='composer',
    purpose='improve_compose',
    learning_origin='compose',
)
NOT_COMPOSER = [
    {'purpose': 'improve_propose'},
    {'purpose': 'improve_evaluate'},
    {'role': 'improver'},
    {'trial_id': 'foreign-trial'},
    {'native_ready': True},
]
DECISION_QUERY = (
    "SELECT result_json FROM improvement_events WHERE operation='native_image_decision' LIMIT 1"
)
OBSERVATION_QUERY = (
    'SELECT blob_hashes_json FROM improvement_operation_observations '
    'WHERE operation_id=? ORDER BY sequence LIMIT 1'
)
FOREIGN_CALL = [('mirror_ref', 'foreign-compose-call'), ('model', 'foreign-compose-model')]
# Fixture pieces taken one by one, so the borrowed suite's own tests do not run twice.
BORROWED = (
    'setUp',
    'close_services',
    'new_fixture',
    'output',
    'adapter',
    'service',
    'compose',
    'rows',
    'assert_no_composition',
)


class Undo(Exception):
    """Raised inside a transaction so its temporary edit is thrown away."""


class ComposeMetadataTests(unittest.TestCase):
    def test_only_the_closed_composer_role_and_purpose_count_as_composer_usage(self):
        self.assertEqual(turn_context.execution_metadata(USAGE), USAGE)
        # A different role or purpose, or an added trial or readiness field, is something else.
        for tweak in NOT_COMPOSER:
            with self.subTest(change=tweak):
                self.assertIsNone(turn_context.execution_metadata(dict(USAGE, **tweak)))


class CompositionBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def read_staged(self, draft, connection=None):
        """Load the staged draft through the authoring reader, which checks lineage again."""
        if connection is None:
            with closing(self.store._conn()) as conn:
                return self.read_staged(draft, conn)
        reader = self.execution.plans.authoring
        keys = ('experiment_id', 'target_id', 'base_revision_id', 'base_hash')
        state = reader._state(connection, self.owner, *(draft[k] for k in keys))
        seen, raw = reader.observe(self.owner, state['target'])
        return reader.read_proposal(connection, self.owner, draft, state, seen, raw)

    def lineage_hashes(self, operation_id):
        with closing(self.store._conn()) as conn:
            decision = conn.execute(DECISION_QUERY).fetchone()
            observation = conn.execute(OBSERVATION_QUERY, (operation_id,)).fetchone()
        return {
            'decision': json.loads(decision[0])['blob_hashes'][0],
            'observation': json.loads(observation[0])[0],
        }

    async def test_missing_decision_or_observation_blob_blocks_the_composed_proposal(self):
        runtime = self.service()
        reply = self.output()
        self.raw = json.dumps(reply, ensure_ascii=False)
        staged = await self.compose(runtime)
        self.assertEqual(staged['status'], 'candidate_staged', staged)
        run = staged['operation_id']
        draft = self.rows('improvement_skill_candidates')[-1]
        self.read_staged(draft)

        # Take away each encrypted lineage record in turn; both readers have to refuse.
        for label, blob_key in self.lineage_hashes(run).items():
            blob_path = self.assets.blobs._path(self.owner.brain_id, blob_key)
            kept = blob_path.read_bytes()
            blob_path.unlink()
            try:
                with self.subTest(kind=label):
                    # The native product reader is the control and must see the gap as well.
                    with self.assertRaises(REFUSED):
                        runtime.products.read(self.owner, run, 1)
                    with self.assertRaises(REFUSED):
                        self.read_staged(draft)
            finally:
                blob_path.write_bytes(kept)
        self.read_staged(draft)

        # A foreign call reference or model on the compose call row breaks lineage too.
        for column, stranger in FOREIGN_CALL:
            with self.subTest(column=column):
                with self.assertRaises(Undo), self.store._Tx(self.store) as conn:
                    conn.execute(
                        f'UPDATE agent_calls SET {column}=? WHERE purpose=?',
                        (stranger, 'improve_compose'),
                    )
                    with self.assertRaises(REFUSED):
                        self.read_staged(draft, conn)
                    raise Undo()
        self.read_staged(draft)
        self.assertEqual(self.queries, 1)

    async def test_two_callers_with_one_signal_share_a_single_owned_compose(self):
        runtime = self.service()
        one, other = await asyncio.gather(self.compose(runtime), self.compose(runtime))
        self.assertEqual(one, other)
        self.assertEqual(one['status'], 'keep_base', one)
        self.assertEqual((self.queries, self.adapter_closes), (1, 1))
        for table in ['improvement_operations', 'improvement_compositions']:
            self.assertEqual(len(self.rows(table)), 1)

    async def test_close_waits_for_a_cancelled_slow_verifier_and_creates_nothing_after(self):
        runtime = self.service()
        arrived, unblock, finished = threading.Event(), threading.Event(), threading.Event()

        def slow_verify(_adapter):
            arrived.set()
            try:
                if unblock.wait(10):
                    return dict(SUPPORTED)
                raise AssertionError('The test never released the synthetic verifier')
            finally:
                finished.set()

        with patch.object(ClaudeOperationAdapter, 'verify', slow_verify):
            job = asyncio.create_task(self.compose(runtime))
            try:
                reached = await asyncio.to_thread(arrived.wait, 5)
                self.assertTrue(reached, 'Actual admission must reach verifier seam')
                job.cancel()
                shutting = asyncio.create_task(runtime.close())
                await asyncio.sleep(0.05)
                # close() must wait for the verifier thread it still owns.
                self.assertFalse(
                    shutting.done(), 'Close must retain the actual blocked verifier owner'
                )
                self.assertFalse(finished.is_set())
            finally:
                unblock.set()
            job_result, close_result = await asyncio.gather(job, shutting, return_exceptions=True)
        self.assertIsInstance(job_result, asyncio.CancelledError)
        self.assertIs(close_result, True)
        self.assertTrue(finished.is_set(), 'Verifier thread must settle before close returns')
        self.assertEqual(self.rows('improvement_operations'), [])
        self.assertEqual(self.queries, 0)
        self.f.assert_no_new_call()
        self.assert_no_composition()


for _name in BORROWED:
    setattr(CompositionBoundaryTests, _name, getattr(compositions_fixture.CompositionTests, _name))

if __name__ == '__main__':
    unittest.main()
