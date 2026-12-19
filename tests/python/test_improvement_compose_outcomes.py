"""The compose outcomes listing, a read-only route exercised through the real ASGI app.

Reading it cold must not decrypt, migrate, probe the native runtime, build the live service or
write anything. The native packets below are stored controls only; nothing runs them.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import sqlite3
import unittest
from contextlib import ExitStack, closing
from unittest.mock import patch

from test_improvement_compose_api import ComposeApiTests

OUTCOMES_ROUTE = '/compose-outcomes'
UNKNOWN_EXPERIMENT_OUTCOMES = '/improvement-experiments/unknown/compose-outcomes'


class ComposeOutcomeTests(ComposeApiTests):
    def forbid_side_effects(self):
        """Guards that fail the test if a cold read decrypts, migrates or probes."""
        guards = ExitStack()
        blocked = (
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Cold cannot decrypt')
            ),
            patch('improvement_store.ensure', side_effect=AssertionError('Cold cannot migrate')),
            patch(
                'improvement_operation_adapter.ClaudeOperationAdapter.verify',
                side_effect=AssertionError('Cold cannot probe'),
            ),
        )
        for guard in blocked:
            guards.enter_context(guard)
        return guards

    async def read_outcomes_cold(self):
        self.live_service_allowed = False
        self.calls.clear()
        with self.forbid_side_effects():
            reply = await self.request('GET', OUTCOMES_ROUTE)
        self.expect(reply)
        self.assertNotIn('service', self.calls)
        self.assertNotIn('write', self.calls)
        # The internal brain id must never appear in what the owner gets back.
        self.assertNotIn(self.owner.brain_id, reply.text)
        return reply.json()['outcomes']

    def set_schema_version(self, version):
        with closing(self.scaffold.store._conn()) as db:
            db.execute('UPDATE improvement_schema SET version=? WHERE id=1', (version,))
            db.commit()

    async def run_compose(self):
        return await self.control('compose', authorization_id=self.saved['authorization_id'])

    def start_body(self):
        return {
            'authorization_id': self.saved['authorization_id'],
            'expected_generation': self.generation,
        }

    async def test_empty_policy_off_old_schemas_and_strangers_read_cold(self):
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='outcomes-off-policy'
        )
        self.assertEqual(await self.read_outcomes_cold(), [])
        for older in (5, 6, 7):
            self.set_schema_version(older)
            self.assertEqual(await self.read_outcomes_cold(), [])

        # Refused: another brain, a caller without the owner cookie, an experiment that is not there.
        other_brain = await self.request('GET', OUTCOMES_ROUTE + '?brain=other')
        self.assertEqual(other_brain.status_code, 403)
        anonymous = await self.client.get(self.base + OUTCOMES_ROUTE)
        self.assertEqual(anonymous.status_code, 403)
        missing = await self.client.get(
            UNKNOWN_EXPERIMENT_OUTCOMES, headers={'cookie': 'owner=yes'}
        )
        self.assertEqual(missing.status_code, 403)

    async def test_a_start_left_pending_is_listed_without_replaying_it(self):
        self.synthetic_native()
        started = await asyncio.to_thread(
            self.service.composer._begin, self.owner, self.start_body(), 'cold-outcomes-interrupted'
        )
        (pending,) = await self.read_outcomes_cold()
        self.assertEqual(
            (pending['status'], pending['operation_status']), ('operation_recorded', 'pending')
        )
        self.assertEqual(pending['operation_id'], started['operation_id'])
        self.assertEqual(pending['authority_status'], 'not_checked')
        self.assertFalse(pending['business_proof'])
        self.assertEqual(self.scaffold.queries, 0)

        generation = self.service.records.get(self.owner, self.experiment)['generation']
        await self.service.cancel(
            self.owner,
            self.experiment,
            expected_generation=generation,
            event_key='outcomes-stop-interrupted-start',
        )
        (cancelled,) = await self.read_outcomes_cold()
        self.assertEqual(
            (cancelled['status'], cancelled['operation_status']),
            ('operation_recorded', 'cancelled'),
        )

    async def test_bad_output_is_listed_unpublished_with_its_grant_shown_revoked(self):
        self.synthetic_native()
        self.scaffold.raw = 'Malformed synthetic output'
        composed = await self.run_compose()
        self.assertEqual(composed['status'], 'invalid_output')
        await self.control(
            'compose-revoke',
            authorization_id=self.saved['authorization_id'],
            expected_generation=1,
            event_key='outcomes-revoke-after-invalid',
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='outcomes-off-after-invalid'
        )
        (outcome,) = await self.read_outcomes_cold()
        self.assertEqual(
            (outcome['status'], outcome['authorization_status']), ('invalid_output', 'revoked')
        )
        self.assertEqual(outcome['operation_id'], composed['operation_id'])
        self.assertNotIn('candidates', outcome)
        published = await self.request('GET', '/compositions')
        self.assertEqual(published.json()['compositions'], [])

    async def test_an_unqualified_native_run_stays_unproven(self):
        self.synthetic_native(qualified=False)
        composed = await self.run_compose()
        self.assertEqual(composed['status'], 'native_incomplete')
        (outcome,) = await self.read_outcomes_cold()
        self.assertEqual(outcome['status'], 'native_incomplete')
        self.assertFalse(outcome['business_proof'])

    async def test_keep_base_points_at_its_composition_and_ambiguity_is_refused(self):
        self.synthetic_native()
        composed = await self.run_compose()
        (outcome,) = await self.read_outcomes_cold()
        self.assertEqual(outcome['status'], 'keep_base')
        self.assertEqual(outcome['composition_id'], composed['composition_id'])

        with closing(self.scaffold.store._conn()) as db:
            # Stored history cannot be rewritten ...
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'immutable_improvement_history'):
                db.execute(
                    "UPDATE improvement_events SET request_hash='bad' WHERE operation='compose_generate'"
                )
            # ... yet one more, conflicting start event is enough to make it ambiguous.
            self.assets._event(
                db,
                self.owner,
                'outcomes-ambiguous-start',
                'compose_generate_start',
                self.start_body(),
                {'experiment_id': self.experiment},
            )
            db.commit()
        self.expect(await self.request('GET', OUTCOMES_ROUTE), 409)


def _drop_inherited_tests(subclass, parent):
    # Only the outcome tests live here; every inherited test already runs in its own module.
    for ancestor in parent.__mro__:
        for name in vars(ancestor):
            if name.startswith('test_') and name not in vars(subclass):
                setattr(subclass, name, None)


_drop_inherited_tests(ComposeOutcomeTests, ComposeApiTests)
del ComposeApiTests

if __name__ == '__main__':
    unittest.main()
