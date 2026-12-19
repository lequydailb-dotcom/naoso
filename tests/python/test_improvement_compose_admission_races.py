"""Compose admission: refusals at the real SQL layer and at the final source check.

Every legitimate consent and operation record comes from the genuine owner fixture. The history
or state edits injected here are negative controls that roll back; none of them stands for a
native qualification, a provider call or business evidence.
"""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from contextlib import closing
from unittest.mock import patch

from improvement_compose_permissions import ComposePermissions
import test_improvement_compose_admission as admission

LATE_EVENT_KEY = 'late-duplicate-compose-negative'
STATE_DRIFT_SQL = (
    'UPDATE improvement_experiments SET updated_at=updated_at+1',
    "UPDATE improvement_experiments SET phase=CASE WHEN phase='probing' THEN 'comparing' ELSE 'probing' END",
)


class _ForcedRollback(Exception):
    """Raised on purpose so a transaction never commits."""


class ComposeAdmissionSqlBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.case = admission.ComposeAdmissionTests()
        self.case.setUp()
        self.addCleanup(lambda: self.assertTrue(self.case.doCleanups()))

    def transaction(self):
        return self.case.store._Tx(self.case.store)

    def test_direct_records_reject_foreign_consent_and_a_revoked_reservation(self):
        case = self.case
        with self.assertRaises(admission.DENIED), self.transaction() as db:
            foreign = case.request(compose_authorization_id='icpa_foreign')
            case.records._create_in(
                db,
                case.owner,
                foreign,
                foreign['input_hash'],
                expected_generation=case.saved['experiment_generation'],
                event_key='direct-foreign-compose',
            )
        self.assertEqual(case.f.rows('improvement_operations'), [])

        created = case.create()
        case.f.service.revoke(
            case.owner,
            case.saved['authorization_id'],
            expected_generation=1,
            event_key='direct-reserve-revoked',
        )
        with self.assertRaises(admission.DENIED), self.transaction() as db:
            case.records._reserve_attempt_in(
                db,
                case.owner,
                created['operation_id'],
                expected_generation=1,
                event_key='direct-reserve-no-call',
            )
        case.assert_no_new_call()

    def test_state_drift_is_blocked_by_sql_and_a_forged_row_is_refused_by_current(self):
        case = self.case
        created = case.create()

        for statement in STATE_DRIFT_SQL:
            with (
                self.subTest(mutation=statement),
                self.assertRaises(_ForcedRollback),
                self.transaction() as db,
            ):
                # The immutable-state trigger already refuses these edits ahead of the current
                # guard; the test must respect that real boundary, not go around it.
                with self.assertRaises(admission.sqlite3.IntegrityError):
                    db.execute(statement)
                raise _ForcedRollback()

        with closing(case.store._conn()) as db:
            stored = dict(case.raw_operation(db, created['operation_id']))
            forged = {**stored, 'created_at': stored['created_at'] + 1}
            with self.assertRaises(admission.DENIED):
                case.f.service.current(
                    db, case.owner, case.saved['authorization_id'], operation=forged
                )
        case.execution.guard(case.owner, created['operation_id'])

    def test_history_written_after_the_source_fence_fails_the_final_sql_check(self):
        case = self.case
        created = case.create()
        real_fence = ComposePermissions._fence

        def fence_then_duplicate(service, db, principal, before, observed):
            real_fence(service, db, principal, before, observed)
            duplicate_payload = {
                'request': case.request(),
                'input_blob_hash': case.saved['input_hash'],
                'expected_generation': case.saved['experiment_generation'],
            }
            case.assets._event(
                db, principal, LATE_EVENT_KEY, 'operation_create', duplicate_payload, created
            )

        with self.assertRaises(admission.DENIED), self.transaction() as db:
            with patch.object(ComposePermissions, '_fence', fence_then_duplicate):
                case.f.service.current(
                    db,
                    case.owner,
                    case.saved['authorization_id'],
                    operation=case.raw_operation(db, created['operation_id']),
                )
        event_keys = [row['event_key'] for row in case.f.rows('improvement_events')]
        self.assertFalse(any(key == LATE_EVENT_KEY for key in event_keys))
        case.execution.guard(case.owner, created['operation_id'])


if __name__ == '__main__':
    unittest.main()
