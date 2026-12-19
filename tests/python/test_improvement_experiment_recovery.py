"""Recovering an experiment only acts on trials actually linked to it.

An older trial of the same owner that is not linked must keep its journal and its
reservation, however broken or overdue they are.
"""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from contextlib import closing
from unittest.mock import patch

import test_improvement_experiment_service as service_fixture

EXPERIMENT_ID = 'association-experiment'
CORRUPT_JOURNAL = b'{"state":"corrupt"}'
LINKED_CALL_SQL = (
    'SELECT c.status,c.engine_at FROM agent_calls c JOIN improvement_trial_attempts a '
    'ON a.call_id=c.id WHERE a.trial_id=?'
)


def _clock_at(moment):
    return patch('improvement_trials.time.time', return_value=moment)


class ExperimentRecoveryScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Run the service fixture's setup on this test itself, so its cleanups are
        # registered with a real async runner instead of a bare, unstarted test case.
        await service_fixture.ExperimentServiceTests.asyncSetUp(self)
        self.trials = self.service.trials

    def unlinked_trial_id(self):
        """The trial admitted by the underlying fixture, which no experiment links to."""
        return self.h.h.h.admitted.trial_id

    def begin_stop(self):
        return self.plans.records.begin_stop(
            self.owner,
            EXPERIMENT_ID,
            kind='cancelled',
            reason='owner_requested',
            expected_generation=self.h.frozen['generation'],
            event_key='stop-before-scoped-recovery',
        )

    async def recover(self, event_key):
        return await self.service.recover(self.owner, EXPERIMENT_ID, event_key=event_key)

    def status_of(self, trial_id):
        return self.trials.get(self.owner, trial_id)['status']

    async def test_unlinked_damaged_terminal_journal_cannot_block_experiment_closure(self):
        trial_id = self.unlinked_trial_id()
        current = self.trials.get(self.owner, trial_id)
        self.trials.cancel(
            self.owner,
            trial_id,
            expected_generation=current['generation'],
            event_key='cancel-old-unlinked-trial',
        )
        _, journal = self.trials.workspace._paths(trial_id, 1)
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_bytes(CORRUPT_JOURNAL)

        self.begin_stop()
        recovered = await self.recover('recover-empty-with-old-corrupt-journal')
        self.assertEqual(recovered['current']['phase'], 'cancelled')
        # Not this experiment's trial, so its broken journal is left as found.
        self.assertEqual(journal.read_bytes(), CORRUPT_JOURNAL)

    async def test_empty_experiment_recovery_does_not_settle_an_unlinked_lapsed_reservation(self):
        trial_id = self.unlinked_trial_id()
        deadline = self.trials.get(self.owner, trial_id)['request']['deadline_at']
        self.begin_stop()
        with _clock_at(deadline + 1):
            recovered = await self.recover('recover-empty-not-unlinked-reservation')
        self.assertEqual(recovered['current']['phase'], 'cancelled')
        self.assertEqual(self.status_of(trial_id), 'reserved')
        # The owner-wide trial recovery is what settles it.
        settled = self.trials.recover(self.owner, now=deadline + 2)
        self.assertEqual(settled['not_run'], 1)

    async def test_actual_linked_lapsed_attempt_run_is_settled_without_touching_unlinked_attempt_run(
        self,
    ):
        linked = self.h.reserve()
        unlinked_id = self.unlinked_trial_id()
        unlinked = self.trials.get(self.owner, unlinked_id)
        both_overdue = max(linked['request']['deadline_at'], unlinked['request']['deadline_at'])
        with _clock_at(both_overdue + 1):
            recovered = await self.recover('recover-only-actual-linked-expired')

        self.assertEqual(recovered['current']['phase'], 'probing')
        self.assertEqual(self.status_of(linked['trial_id']), 'not_run')
        self.assertEqual(self.status_of(unlinked_id), 'reserved')
        with closing(self.assets.store._conn()) as connection:
            call = connection.execute(LINKED_CALL_SQL, (linked['trial_id'],)).fetchone()
        self.assertEqual(call['status'], 'refunded')
        self.assertIsNone(call['engine_at'])


if __name__ == '__main__':
    unittest.main()
