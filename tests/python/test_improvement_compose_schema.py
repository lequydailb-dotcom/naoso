"""Real schema-7 stores migrate to the composition schema atomically.

The pinned historical ensure() builds the SQL and Fernet fixtures, so nothing here is a
hand-written stand-in schema. The operation fixture holds a real PREPARED lease, workspace
and call, with its declared synthetic verifier and ACL-only process controls (no engine
query). The selection fixture's completed results are labelled synthetic_storage_fixture
controls and are never treated as native, account or business evidence.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib
import importlib.util
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import improvement_store as IM
from resonance_store import GoalStore
import test_improvement_operation_execution as operations
import test_improvement_experiment_selection as selections


HISTORICAL = '79e5985c'
SCHEMA_MODULES = (
    'improvement_case_schema',
    'improvement_trial_schema',
    'improvement_candidate_schema',
    'improvement_experiment_schema',
    'improvement_operation_schema',
    'improvement_view_schema',
)
COMPOSITION_TABLES = {
    'improvement_compose_authorizations',
    'improvement_compose_grants',
    'improvement_compositions',
}
SELECTION_CHILD_TABLES = (
    'improvement_skill_candidates',
    'improvement_experiment_arms',
    'improvement_experiment_selections',
    'improvement_comparisons',
    'improvement_experiment_trial_links',
    'improvement_trial_results',
)
DELETE_GUARDED_TABLES = SELECTION_CHILD_TABLES[:3]


def _rows(connection, table):
    return connection.execute('SELECT * FROM "' + table + '" ORDER BY rowid')


class ComposeSchemaTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_compose_schema'),
            'Actual backed-up schema8 composition migration is absent',
        )
        self.schema = importlib.import_module('improvement_compose_schema')
        # The historical modules are loaded once and shared by every test in the class.
        cls = type(self)
        if not hasattr(cls, 'old'):
            cls.old = self.load_historical('improvement_store')
            cls.old_blocks = {name: self.load_historical(name) for name in SCHEMA_MODULES}

    @staticmethod
    def load_historical(name):
        import _improvement_history

        return _improvement_history.load(HISTORICAL, name, '_compose_historical7_' + name)

    def _build_with_old_ensure(self, fixture, label, build):
        """Run a borrowed fixture's setUp and build step while the schema-7 ensure is active."""
        with patch.object(IM, 'ensure', side_effect=self.old.ensure):
            fixture.setUp()
            self.addCleanup(lambda: self.assertTrue(fixture.doCleanups(), label))
            return build()

    def operation_fixture(self):
        fixture = operations.OperationExecutionTests()

        def build():
            service = fixture.execution()
            return (service, *fixture.prepared(service))

        service, record, token, receipt = self._build_with_old_ensure(
            fixture, 'Operation fixture cleanup failed', build
        )
        self.assertEqual(self.old._schema_version(fixture.store), 7)
        self.assertEqual(record['status'], 'prepared')
        last_call = record['attempts'][-1]['call_id']
        self.assertIsNone(service.ledger.get(last_call)['engine_at'])
        return fixture, service, record, token, receipt

    def selection_fixture(self):
        fixture = selections.ExperimentSelectionTests()
        self._build_with_old_ensure(fixture, 'Selection fixture cleanup failed', fixture.select)
        self.assertEqual(self.old._schema_version(fixture.store), 7)
        return fixture

    def empty_schema7_store(self):
        directory = tempfile.TemporaryDirectory(prefix='compose-schema7-')
        self.addCleanup(directory.cleanup)
        store = GoalStore(Path(directory.name) / 'resonance.sqlite3')
        self.old.ensure(store)
        self.assertEqual(self.old._schema_version(store), 7)
        return store

    @staticmethod
    def history(store):
        """Every improvement table (plus agent_calls) as ordered row tuples."""
        with closing(store._conn()) as connection:
            names = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND (name LIKE 'improvement_%' OR name='agent_calls') ORDER BY name"
                )
                if row[0] != 'improvement_schema'
            ]
            return {name: [tuple(row) for row in _rows(connection, name)] for name in names}

    @staticmethod
    def definitions(store):
        with closing(store._conn()) as connection:
            return [
                tuple(row)
                for row in connection.execute(
                    'SELECT type,name,tbl_name,sql FROM sqlite_master '
                    "WHERE name LIKE 'improvement_%' ORDER BY type,name"
                )
            ]

    @staticmethod
    def blobs(assets):
        root = assets.blobs.root
        return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob('*.enc')}

    @staticmethod
    def backups(store):
        return {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in store.path.parent.glob(store.path.name + '*.bak')
        }

    def snapshot(self, fixture):
        return self.history(fixture.store), self.blobs(fixture.assets)

    def assert_old_rows_kept(self, store, before):
        after = self.history(store)
        self.assertEqual({name: after[name] for name in before}, before)

    def assert_foreign_keys(self, store):
        with closing(store._conn()) as connection:
            self.assertEqual(connection.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def assert_write_refused(self, store, sql, args=()):
        with self.assertRaises(sqlite3.IntegrityError), store._Tx(store) as connection:
            connection.execute(sql, args)

    def assert_one_new_backup(self, store, earlier_backups, before_rows):
        """Exactly one new schema-7 backup appeared, holding the pre-migration rows."""
        after = self.backups(store)
        self.assertEqual({path: after[path] for path in earlier_backups}, earlier_backups)
        added = set(after) - set(earlier_backups)
        self.assertEqual(
            len(added), 1, 'one serialized schema7 backup, no existing backup overwritten'
        )
        with closing(sqlite3.connect(added.pop())) as connection:
            self.assertEqual(
                connection.execute('SELECT version FROM improvement_schema').fetchone()[0], 7
            )
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
            for name, rows in before_rows.items():
                self.assertEqual(_rows(connection, name).fetchall(), rows)
        return after

    def test_real_prepared_operation_children_call_ledger_blobs_guards_and_schema7_backup_survive(
        self,
    ):
        fixture, service, record, token, receipt = self.operation_fixture()
        store = fixture.store
        before, ciphertext = self.snapshot(fixture)
        earlier_backups = self.backups(store)
        for table in ('improvement_operations', 'improvement_operation_attempts', 'agent_calls'):
            self.assertTrue(before[table])

        IM.ensure(store)
        self.assertEqual(IM._schema_version(store), IM.SCHEMA_VERSION)
        self.assert_old_rows_kept(store, before)
        self.assertEqual(self.blobs(fixture.assets), ciphertext)
        self.assertEqual(service.workspace.validate(receipt)['data'], fixture.data)
        self.assert_foreign_keys(store)
        backups_after = self.assert_one_new_backup(store, earlier_backups, before)
        with closing(store._conn()) as connection:
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        self.assertTrue(COMPOSITION_TABLES <= tables)
        self.assert_write_refused(
            store, 'DELETE FROM improvement_operations WHERE id=?', (record['operation_id'],)
        )

        # The old reader refuses the newer schema without trying to back it up.
        with patch.object(
            store, '_backup_before', side_effect=AssertionError('Old reader cannot back up')
        ):
            with self.assertRaises(self.old.SchemaError):
                self.old.ensure(store)
        # Running the new ensure again changes nothing.
        IM.ensure(store)
        self.assert_old_rows_kept(store, before)
        self.assertEqual(self.backups(store), backups_after)
        self.assertEqual(IM._SCHEMA, self.old._SCHEMA)
        for name, historical in self.old_blocks.items():
            current = importlib.import_module(name)
            self.assertEqual(
                current.SCHEMA, historical.SCHEMA, name + ' old schema constants must be preserved'
            )
            self.assertEqual(
                current.IMMUTABLE,
                historical.IMMUTABLE,
                name + ' historical immutable inventory must be preserved',
            )

    def test_real_nonempty_proposal_arm_selection_and_outcome_children_survive(self):
        fixture = self.selection_fixture()
        store = fixture.store
        before, ciphertext = self.snapshot(fixture)
        for table in SELECTION_CHILD_TABLES:
            self.assertTrue(before[table], table)
        IM.ensure(store)
        self.assertEqual(IM._schema_version(store), IM.SCHEMA_VERSION)
        self.assert_old_rows_kept(store, before)
        self.assertEqual(self.blobs(fixture.assets), ciphertext)
        self.assert_foreign_keys(store)
        for table in DELETE_GUARDED_TABLES:
            with (
                self.subTest(table=table),
                self.assertRaises(sqlite3.IntegrityError),
                store._Tx(store) as connection,
            ):
                connection.execute('DELETE FROM ' + table)
        self.assert_old_rows_kept(store, before)

    def test_failure_after_actual_first_table_rebuild_rolls_back_schema7_records_and_guards(self):
        fixture, service, record, token, receipt = self.operation_fixture()
        store = fixture.store
        before, ciphertext = self.snapshot(fixture)
        definitions = self.definitions(store)
        real_rebuild = self.schema._rebuild_table
        rebuild_calls = []

        def rebuild_then_fail(*args, **kwargs):
            real_rebuild(*args, **kwargs)
            rebuild_calls.append(True)
            raise OSError('injected after actual table-copy/drop/rename boundary')

        with (
            patch.object(self.schema, '_rebuild_table', side_effect=rebuild_then_fail),
            self.assertRaises(OSError),
        ):
            IM.ensure(store)
        # One table was really rebuilt before the failure; the whole migration rolled back.
        self.assertEqual(rebuild_calls, [True])
        self.assertEqual(self.old._schema_version(store), 7)
        self.assertEqual(self.history(store), before)
        self.assertEqual(self.definitions(store), definitions)
        self.assertEqual(self.blobs(fixture.assets), ciphertext)
        self.assert_foreign_keys(store)
        self.assert_write_refused(
            store, 'DELETE FROM improvement_operations WHERE id=?', (record['operation_id'],)
        )

    def test_absent_or_modified_actual_schema7_operation_guard_is_not_silently_repaired(self):
        for replace_with_unknown in (False, True):
            with self.subTest(altered=replace_with_unknown):
                store = self.empty_schema7_store()
                with store._Tx(store) as connection:
                    connection.execute('DROP TRIGGER improvement_operation_delete')
                    if replace_with_unknown:
                        connection.execute(
                            'CREATE TRIGGER improvement_operation_delete BEFORE DELETE ON improvement_operations '
                            "BEGIN SELECT RAISE(ABORT,'different unknown guard'); END"
                        )
                before = self.history(store)
                definitions = self.definitions(store)
                earlier_backups = self.backups(store)
                with self.assertRaises((IM.SchemaError, IM.ConflictError)):
                    IM.ensure(store)
                self.assertEqual(self.old._schema_version(store), 7)
                self.assertEqual(self.history(store), before)
                self.assertEqual(self.definitions(store), definitions)
                self.assertEqual(
                    self.backups(store),
                    earlier_backups,
                    'refuse unknown schema before making a migration backup',
                )

    def test_two_actual_writers_serialize_one_schema7_backup_and_leave_ordinary_connections_fk_on(
        self,
    ):
        fixture = self.selection_fixture()
        store = fixture.store
        before = self.history(store)
        earlier_backups = self.backups(store)
        start_together = threading.Barrier(2)

        def migrate_and_read_fk_flag(_):
            start_together.wait(timeout=10)
            IM.ensure(store)
            with closing(store._conn()) as connection:
                return connection.execute('PRAGMA foreign_keys').fetchone()[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(migrate_and_read_fk_flag, (1, 2))), [1, 1])
        self.assertEqual(IM._schema_version(store), IM.SCHEMA_VERSION)
        self.assert_old_rows_kept(store, before)
        self.assert_one_new_backup(store, earlier_backups, before)
        self.assert_foreign_keys(store)

    def test_direct_ordinary_ordinal_three_cannot_bypass_typed_composition_publication(self):
        fixture = self.selection_fixture()
        store = fixture.store
        IM.ensure(store)
        before = self.history(store)
        with closing(store._conn()) as connection:
            forged = dict(
                connection.execute('SELECT * FROM improvement_skill_candidates LIMIT 1').fetchone()
            )
        # Ordinal 3 is reserved for composition publications; a plain insert must fail.
        forged.update(id='isc_unproven_direct_ordinal3', ordinal=3)
        columns = list(forged)
        insert_sql = (
            'INSERT INTO improvement_skill_candidates ('
            + ','.join(columns)
            + ') VALUES('
            + ','.join('?' for _ in columns)
            + ')'
        )
        self.assert_write_refused(store, insert_sql, [forged[key] for key in columns])
        self.assert_old_rows_kept(store, before)
        self.assert_foreign_keys(store)


if __name__ == '__main__':
    unittest.main()
