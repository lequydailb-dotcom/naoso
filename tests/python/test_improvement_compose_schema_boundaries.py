"""Database-level limits on compose rows, checked on a real private store.

The store comes from the existing labelled synthetic storage fixture; no account or
native model is involved. The pending compose rows written here only exercise schema
and permission constraints and never claim a composition actually ran.
"""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_compose_schema as schema
import improvement_store as IM
import agent_ledger as ledger_module
import test_improvement_compose_schema as migration
import test_improvement_experiment_selection as selections

AUTHORIZATION_ID = 'ica_schema_only'
OPERATION_ID = 'io_schema_only'
RESULT_ID = 'ior_schema_only'
SYNTHETIC_OUTPUT = {
    'evidence_origin': 'synthetic_storage_fixture',
    'business_proof': False,
    'model_executed': False,
}


def _insert_row(connection, table, values):
    columns = list(values)
    connection.execute(
        'INSERT INTO '
        + table
        + ' ('
        + ','.join(columns)
        + ') VALUES('
        + ','.join('?' for _ in columns)
        + ')',
        list(values.values()),
    )


class _RollbackOnPurpose(Exception):
    """Raised inside a transaction to prove an insert succeeds, then undo it."""


class ComposeSchemaBoundaryTests(unittest.TestCase):
    def fixture(self):
        store_fixture = selections.ExperimentSelectionTests()
        store_fixture.setUp()
        self.addCleanup(
            lambda: self.assertTrue(store_fixture.doCleanups(), 'Fixture cleanup failed')
        )
        return store_fixture

    def authorization(self, f, identifier=AUTHORIZATION_ID):
        """Insert a compose authorization for the fixture's experiment and return that experiment."""
        with f.store._Tx(f.store) as connection:
            experiment = dict(
                connection.execute('SELECT * FROM improvement_experiments').fetchone()
            )
            context_generation = connection.execute(
                'SELECT generation FROM improvement_trial_context_grants WHERE context_id=?',
                (experiment['context_id'],),
            ).fetchone()[0]
            connection.execute(
                'INSERT INTO improvement_compose_authorizations VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (
                    identifier,
                    f.owner.brain_id,
                    experiment['id'],
                    experiment['context_id'],
                    experiment['definition_hash'],
                    'a' * 64,
                    'b' * 64,
                    context_generation,
                    0,
                    f.owner.by,
                    time.time(),
                ),
            )
        return experiment

    @staticmethod
    def grant(f, identifier=AUTHORIZATION_ID):
        with f.store._Tx(f.store) as connection:
            connection.execute(
                "INSERT INTO improvement_compose_grants VALUES(?,?,1,'active',NULL)",
                (identifier, f.owner.brain_id),
            )

    @staticmethod
    def operation(f, row, *, identifier=OPERATION_ID, permission=AUTHORIZATION_ID, **changes):
        request = {
            'definition_hash': row['definition_hash'],
            'compose_authorization_id': permission,
        }
        now = time.time()
        values = {
            'id': identifier,
            'brain_id': f.owner.brain_id,
            'experiment_id': row['id'],
            'context_id': row['context_id'],
            'kind': 'compose',
            'role': 'composer',
            'purpose': 'improve_compose',
            'candidate_id': None,
            'parent_id': None,
            'request_hash': IM._hash(request),
            'request_json': IM._json(request),
            'input_hash': 'a' * 64,
            'input_blob_hash': 'a' * 64,
            'status': 'pending',
            'generation': 1,
            'attempt': 0,
            'created_at': now,
            'updated_at': now,
        }
        values.update(changes)
        with f.store._Tx(f.store) as connection:
            _insert_row(connection, 'improvement_operations', values)

    def prepared_compose(self):
        f = self.fixture()
        experiment = self.authorization(f)
        self.grant(f)
        return f, experiment

    def test_pending_composer_requires_exact_active_permission_and_cannot_be_a_proposal(self):
        f = self.fixture()
        experiment = self.authorization(f)
        # Without an active grant no compose operation can be stored.
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'compose_permission_required'):
            self.operation(f, experiment)
        self.grant(f)
        mismatches = (
            {'permission': 'ica_foreign'},
            {'input_hash': 'c' * 64, 'input_blob_hash': 'c' * 64},
            {'role': 'improver'},
            {'purpose': 'improve_propose'},
        )
        for changes in mismatches:
            with self.subTest(changes=changes), self.assertRaises(sqlite3.IntegrityError):
                self.operation(f, experiment, **changes)
        self.operation(f, experiment)
        # Only one compose operation is allowed per authorization.
        with self.assertRaises(sqlite3.IntegrityError):
            self.operation(f, experiment, identifier='io_second_compose')
        with closing(f.store._conn()) as connection:
            stored = connection.execute(
                "SELECT * FROM improvement_operations WHERE kind='compose'"
            ).fetchone()
            self.assertEqual(
                (stored['kind'], stored['role'], stored['purpose'], stored['attempt']),
                ('compose', 'composer', 'improve_compose', 0),
            )
            attempt_count = connection.execute(
                'SELECT count(*) FROM improvement_operation_attempts WHERE operation_id=?',
                (stored['id'],),
            ).fetchone()[0]
            self.assertEqual(attempt_count, 0)

    def test_revoked_compose_permission_cannot_reactivate_rebind_remove_or_admit_an_operation(self):
        f, experiment = self.prepared_compose()
        with f.store._Tx(f.store) as connection:
            connection.execute(
                "UPDATE improvement_compose_grants SET status='revoked',generation=2,revoked_at=?",
                (time.time(),),
            )
        forbidden_after_revoke = (
            "UPDATE improvement_compose_grants SET status='active',generation=1,revoked_at=NULL",
            "UPDATE improvement_compose_grants SET authorization_id='ica_foreign'",
            'DELETE FROM improvement_compose_grants',
            'DELETE FROM improvement_compose_authorizations',
        )
        for sql in forbidden_after_revoke:
            with (
                self.subTest(sql=sql),
                self.assertRaises(sqlite3.IntegrityError),
                f.store._Tx(f.store) as connection,
            ):
                connection.execute(sql)
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'compose_permission_required'):
            self.operation(f, experiment)

    def test_sealed_selection_cannot_gain_a_new_compose_authorization(self):
        f = self.fixture()
        f.select()
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'compose_authorization_scope_mismatch'):
            self.authorization(f)

    def seed_completed_compose(self, f, experiment, stamp):
        """Walk the compose operation through reserve, run and settle using real constraints.

        Only the ledger's purpose allowlist is patched, so this is storage state only: no
        runner, profile or model is invoked. Returns the settled call id and output blob.
        """
        ledger = ledger_module.CallLedger(f.store)
        output = f.assets.blobs.write(f.owner.brain_id, IM._json(SYNTHETIC_OUTPUT).encode())
        allowed_purposes = (*ledger_module.PURPOSES, 'improve_compose')
        with (
            patch.object(ledger_module, 'PURPOSES', allowed_purposes),
            f.store._Tx(f.store) as c,
        ):
            call = ledger.reserve(
                purpose='improve_compose',
                reason_ref='improvement_operation:io_schema_only:attempt:1',
                brain_id=f.owner.brain_id,
                context_ref='improvement:' + experiment['id'],
                mirror_ref='improvement_operation:io_schema_only',
                obligation=True,
                attempt=1,
                now=stamp,
                c=c,
            )
            self.assertIsNotNone(call)
            c.execute(
                'INSERT INTO improvement_operation_attempts(operation_id,brain_id,attempt,status,call_id,created_at,updated_at) '
                "VALUES('io_schema_only',?,1,'reserved',?,?,?)",
                (f.owner.brain_id, call, stamp, stamp),
            )
            c.execute(
                "UPDATE improvement_operations SET status='reserved',generation=generation+1,attempt=1 WHERE id='io_schema_only'"
            )
            c.execute(
                "UPDATE improvement_operations SET status='prepared',generation=generation+1 WHERE id='io_schema_only'"
            )
            self.assertTrue(
                ledger._mark_engine_in(c, call, 'synthetic_storage_fixture', 'unexecuted', stamp)
            )
            c.execute(
                "UPDATE improvement_operation_attempts SET status='running',engine_at=? WHERE operation_id='io_schema_only'",
                (stamp,),
            )
            c.execute(
                "UPDATE improvement_operations SET status='running',generation=generation+1 WHERE id='io_schema_only'"
            )
            self.assertTrue(ledger._settle_in(c, call, 'ok', None, None, None, stamp))
            c.execute(
                "UPDATE improvement_operation_attempts SET status='completed' WHERE operation_id='io_schema_only'"
            )
            c.execute(
                "UPDATE improvement_operations SET status='completed',generation=generation+1 WHERE id='io_schema_only'"
            )
            c.execute(
                "INSERT INTO improvement_operation_results VALUES('ior_schema_only','io_schema_only',?,1,?,?,?)",
                (f.owner.brain_id, output, output, stamp),
            )
        return call, output

    def test_last_composition_rechecks_the_actual_call_identity_after_settlement(self):
        f, experiment = self.prepared_compose()
        self.operation(f, experiment)
        stamp = time.time()
        call, output = self.seed_completed_compose(f, experiment, stamp)
        composition = (
            'ic_schema_only',
            f.owner.brain_id,
            experiment['id'],
            OPERATION_ID,
            RESULT_ID,
            AUTHORIZATION_ID,
            'a' * 64,
            'b' * 64,
            output,
            'd' * 64,
            'd' * 64,
            'keep_base',
            None,
            None,
            None,
            None,
            stamp,
        )
        # Build one placeholder per real value (17 columns) instead of loosening any constraint.
        insert_sql = (
            'INSERT INTO improvement_compositions VALUES('
            + ','.join('?' for _ in composition)
            + ')'
        )

        # Positive control: with the true call identity the row is accepted.
        with self.assertRaises(_RollbackOnPurpose), f.store._Tx(f.store) as c:
            c.execute(insert_sql, composition)
            raise _RollbackOnPurpose()
        # Any change to the settled call's identity makes the composition refuse.
        foreign_identities = (
            ('attempt', 2),
            ('context_ref', 'improvement:foreign'),
            ('mirror_ref', 'improvement_operation:foreign'),
            ('reason_ref', 'foreign_attempt'),
        )
        for field, foreign in foreign_identities:
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(sqlite3.IntegrityError, 'composition_scope_mismatch'),
            ):
                with f.store._Tx(f.store) as c:
                    c.execute('UPDATE agent_calls SET ' + field + '=? WHERE id=?', (foreign, call))
                    c.execute(insert_sql, composition)
                    self.fail('Foreign settled call identity admitted a composition publication')

    def test_foreign_key_failure_after_real_copy_refuses_commit_and_restores_history(self):
        migration_tests = migration.ComposeSchemaTests()
        migration_tests.setUp()
        self.addCleanup(
            lambda: self.assertTrue(
                migration_tests.doCleanups(), 'Historical fixture cleanup failed'
            )
        )
        f, service, record, token, receipt = migration_tests.operation_fixture()
        before = migration_tests.history(f.store)
        definitions = migration_tests.definitions(f.store)
        real_rebuild = schema._rebuild_table
        broke_child = []

        def rebuild_and_orphan_attempts(connection, *args, **kwargs):
            outcome = real_rebuild(connection, *args, **kwargs)
            # After the first real rebuild, point attempts at a parent that does not exist.
            if not broke_child:
                connection.execute(
                    "UPDATE improvement_operation_attempts SET operation_id='io_missing_parent'"
                )
                broke_child.append(True)
            return outcome

        with (
            patch.object(schema, '_rebuild_table', side_effect=rebuild_and_orphan_attempts),
            self.assertRaisesRegex(IM.SchemaError, 'compose_migration_foreign_key_violation'),
        ):
            IM.ensure(f.store)
        self.assertEqual(broke_child, [True])
        self.assertEqual(IM._schema_version(f.store), 7)
        self.assertEqual(migration_tests.history(f.store), before)
        self.assertEqual(migration_tests.definitions(f.store), definitions)
        migration_tests.assert_foreign_keys(f.store)


if __name__ == '__main__':
    unittest.main()
