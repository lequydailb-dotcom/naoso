"""The read-only compose outcomes route, called through the real ASGI app.

A 'cold' read may not decrypt, migrate, probe, build the live service or write. The
native packets used here are stored controls and are never executed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import sqlite3
from contextlib import closing
from contextlib import ExitStack
from unittest.mock import patch
import unittest

from test_improvement_compose_api import ComposeApiTests

OUTCOMES_ROUTE = '/compose-outcomes'


class ComposeOutcomeTests(ComposeApiTests):
    def forbid_side_effects(self):
        guards = ExitStack()
        guards.enter_context(
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Cold cannot decrypt')
            )
        )
        guards.enter_context(
            patch('improvement_store.ensure', side_effect=AssertionError('Cold cannot migrate'))
        )
        guards.enter_context(
            patch(
                'improvement_operation_adapter.ClaudeOperationAdapter.verify',
                side_effect=AssertionError('Cold cannot probe'),
            )
        )
        return guards

    async def read_outcomes_cold(self):
        self.live_service_allowed = False
        self.calls.clear()
        with self.forbid_side_effects():
            response = await self.request('GET', OUTCOMES_ROUTE)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('service', self.calls)
        self.assertNotIn('write', self.calls)
        # The response never echoes the internal brain id.
        self.assertNotIn(self.owner.brain_id, response.text)
        return response.json()['outcomes']

    def set_schema_version(self, version):
        with closing(self.scaffold.store._conn()) as connection:
            connection.execute('UPDATE improvement_schema SET version=? WHERE id=1', (version,))
            connection.commit()

    async def run_compose(self):
        return await self.control('compose', authorization_id=self.saved['authorization_id'])

    async def test_empty_off_old_schema_and_foreign_reads_are_cold(self):
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='outcomes-off-policy'
        )
        self.assertEqual(await self.read_outcomes_cold(), [])
        for old_version in (5, 6, 7):
            self.set_schema_version(old_version)
            self.assertEqual(await self.read_outcomes_cold(), [])

        # Another brain, no owner session, and an unknown experiment are all refused.
        foreign_brain = await self.request('GET', OUTCOMES_ROUTE + '?brain=other')
        self.assertEqual(foreign_brain.status_code, 403)
        no_session = await self.client.get(self.base + OUTCOMES_ROUTE)
        self.assertEqual(no_session.status_code, 403)
        unknown_experiment = await self.client.get(
            '/improvement-experiments/unknown/compose-outcomes',
            headers={'cookie': 'owner=yes'},
        )
        self.assertEqual(unknown_experiment.status_code, 403)

    async def test_interrupted_pending_start_is_recorded_without_replay(self):
        self.synthetic_native()
        start_request = {
            'authorization_id': self.saved['authorization_id'],
            'expected_generation': self.generation,
        }
        started = await asyncio.to_thread(
            self.service.composer._begin, self.owner, start_request, 'cold-outcomes-interrupted'
        )
        (pending,) = await self.read_outcomes_cold()
        self.assertEqual(
            (pending['status'], pending['operation_status']), ('operation_recorded', 'pending')
        )
        self.assertEqual(pending['operation_id'], started['operation_id'])
        self.assertEqual(pending['authority_status'], 'not_checked')
        self.assertFalse(pending['business_proof'])
        self.assertEqual(self.scaffold.queries, 0)

        experiment = self.service.records.get(self.owner, self.experiment)
        await self.service.cancel(
            self.owner,
            self.experiment,
            expected_generation=experiment['generation'],
            event_key='outcomes-stop-interrupted-start',
        )
        (cancelled,) = await self.read_outcomes_cold()
        self.assertEqual(
            (cancelled['status'], cancelled['operation_status']),
            ('operation_recorded', 'cancelled'),
        )

    async def test_invalid_output_has_outcome_without_publication_and_active_revoked_grant(self):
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
        compositions = (await self.request('GET', '/compositions')).json()['compositions']
        self.assertEqual(compositions, [])

    async def test_unknown_native_incomplete_is_not_qualified(self):
        self.synthetic_native(qualified=False)
        composed = await self.run_compose()
        self.assertEqual(composed['status'], 'native_incomplete')
        (outcome,) = await self.read_outcomes_cold()
        self.assertEqual(outcome['status'], 'native_incomplete')
        self.assertFalse(outcome['business_proof'])

    async def test_retain_base_links_publication_and_rejects_ambiguous_history(self):
        self.synthetic_native()
        composed = await self.run_compose()
        (outcome,) = await self.read_outcomes_cold()
        self.assertEqual(outcome['status'], 'keep_base')
        self.assertEqual(outcome['composition_id'], composed['composition_id'])

        with closing(self.scaffold.store._conn()) as connection:
            # History rows cannot be edited in place ...
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'immutable_improvement_history'):
                connection.execute(
                    "UPDATE improvement_events SET request_hash='bad' WHERE operation='compose_generate'"
                )
            # ... but a second, conflicting start event makes the history ambiguous.
            self.assets._event(
                connection,
                self.owner,
                'outcomes-ambiguous-start',
                'compose_generate_start',
                {
                    'authorization_id': self.saved['authorization_id'],
                    'expected_generation': self.generation,
                },
                {'experiment_id': self.experiment},
            )
            connection.commit()
        response = await self.request('GET', OUTCOMES_ROUTE)
        self.assertEqual(response.status_code, 409, response.text)


def _drop_inherited_tests(subclass, parent):
    # Only the outcome tests belong to this file; the parent's tests run in their own.
    for ancestor in parent.__mro__:
        for name in vars(ancestor):
            if name.startswith('test_') and name not in vars(subclass):
                setattr(subclass, name, None)


_drop_inherited_tests(ComposeOutcomeTests, ComposeApiTests)
del ComposeApiTests

if __name__ == '__main__':
    unittest.main()
