"""Compose admission must refuse at the real SQL layer and at the final source check.

The consent and operation history that should pass always comes from the real owner fixture.
Whatever a test injects (history rows, state changes) is a negative control that has to be
rolled back. None of it counts as native qualification, a provider call or business evidence.
"""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from contextlib import closing
from unittest.mock import patch

from improvement_compose_permissions import ComposePermissions
import test_improvement_compose_admission as admission

LATE_EVENT_KEY = 'late-duplicate-compose-negative'
# Two edits that keep the generation but change the experiment row.
SAME_GENERATION_DRIFT = (
    'UPDATE improvement_experiments SET updated_at=updated_at+1',
    "UPDATE improvement_experiments SET phase=CASE WHEN phase='probing' THEN 'comparing' ELSE 'probing' END",
)


class RollbackControl(Exception):
    """Raised on purpose so the transaction around a negative control rolls back."""


class ComposeAdmissionRaceTests(unittest.TestCase):
    def setUp(self):
        self.f = admission.ComposeAdmissionTests()
        self.f.setUp()
        self.addCleanup(lambda: self.assertTrue(self.f.doCleanups()))

    def transaction(self):
        return self.f.store._Tx(self.f.store)

    def test_metadata_owner_rejects_foreign_consent_and_revoked_direct_reservation_without_host_wrapper(
        self,
    ):
        fixture = self.f
        # Straight to the record layer, skipping the host wrapper, with someone else's consent.
        with self.assertRaises(admission.DENIED), self.transaction() as connection:
            foreign = fixture.request(compose_authorization_id='icpa_foreign')
            fixture.records._create_in(
                connection,
                fixture.owner,
                foreign,
                foreign['input_hash'],
                expected_generation=fixture.saved['experiment_generation'],
                event_key='direct-foreign-compose',
            )
        self.assertEqual(fixture.f.rows('improvement_operations'), [])

        operation = fixture.create()
        fixture.f.service.revoke(
            fixture.owner,
            fixture.saved['authorization_id'],
            expected_generation=1,
            event_key='direct-reserve-revoked',
        )
        # With the consent revoked, a direct reservation must not reach the provider.
        with self.assertRaises(admission.DENIED), self.transaction() as connection:
            fixture.records._reserve_attempt_in(
                connection,
                fixture.owner,
                operation['operation_id'],
                expected_generation=1,
                event_key='direct-reserve-no-call',
            )
        fixture.assert_no_new_call()

    def test_sql_forbids_same_generation_state_drift_and_current_refuses_forged_operation_row(self):
        fixture = self.f
        operation = fixture.create()
        for mutation in SAME_GENERATION_DRIFT:
            with (
                self.subTest(mutation=mutation),
                self.assertRaises(RollbackControl),
                self.transaction() as connection,
            ):
                # The immutable-state trigger already stops these before the current() guard
                # runs. That real boundary is what we check, so nothing bypasses it.
                with self.assertRaises(admission.sqlite3.IntegrityError):
                    connection.execute(mutation)
                raise RollbackControl()
        with closing(fixture.store._conn()) as connection:
            stored = dict(fixture.raw_operation(connection, operation['operation_id']))
            forged = {**stored, 'created_at': stored['created_at'] + 1}
            with self.assertRaises(admission.DENIED):
                fixture.f.service.current(
                    connection, fixture.owner, fixture.saved['authorization_id'], operation=forged
                )
        # The genuine operation is still accepted afterwards.
        fixture.execution.guard(fixture.owner, operation['operation_id'])

    def test_creation_history_mutation_later_full_source_fence_is_refused_by_final_sql_expect(self):
        fixture = self.f
        operation = fixture.create()
        real_fence = ComposePermissions._fence

        def fence_then_duplicate(service, connection, principal, before, observed):
            real_fence(service, connection, principal, before, observed)
            # After the fence passes, add a second creation event for the same request.
            duplicate_payload = {
                'request': fixture.request(),
                'input_blob_hash': fixture.saved['input_hash'],
                'expected_generation': fixture.saved['experiment_generation'],
            }
            fixture.assets._event(
                connection,
                principal,
                LATE_EVENT_KEY,
                'operation_create',
                duplicate_payload,
                operation,
            )

        with self.assertRaises(admission.DENIED), self.transaction() as connection:
            with patch.object(ComposePermissions, '_fence', fence_then_duplicate):
                fixture.f.service.current(
                    connection,
                    fixture.owner,
                    fixture.saved['authorization_id'],
                    operation=fixture.raw_operation(connection, operation['operation_id']),
                )
        event_keys = [record['event_key'] for record in fixture.f.rows('improvement_events')]
        self.assertFalse(any(key == LATE_EVENT_KEY for key in event_keys))
        fixture.execution.guard(fixture.owner, operation['operation_id'])


if __name__ == '__main__':
    unittest.main()
