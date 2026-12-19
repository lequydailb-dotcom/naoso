"""Schema-7 stores move to the composition schema in one atomic step.

Fixtures are built by the pinned historical ensure() over real SQL and Fernet, never by a schema
written out by hand. The operation fixture carries a real PREPARED lease, workspace and call,
with its declared synthetic verifier and ACL-only process controls, so no engine is queried. The
completed results of the selection fixture are synthetic_storage_fixture controls and never count
as native, account or business evidence.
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

import improvement_store as store_code
from resonance_store import GoalStore
import test_improvement_operation_execution as operations
import test_improvement_experiment_selection as selection_suite

OLD_COMMIT = '79e5985c'
SCHEMA_BLOCKS = [
    'improvement_case_schema',
    'improvement_trial_schema',
    'improvement_candidate_schema',
    'improvement_experiment_schema',
    'improvement_operation_schema',
    'improvement_view_schema',
]
NEW_TABLES = frozenset(
    ['improvement_compose_authorizations', 'improvement_compose_grants', 'improvement_compositions']
)
SELECTION_CHILDREN = [
    'improvement_skill_candidates',
    'improvement_experiment_arms',
    'improvement_experiment_selections',
    'improvement_comparisons',
    'improvement_experiment_trial_links',
    'improvement_trial_results',
]
# The first three children refuse a DELETE outright.
NO_DELETE = SELECTION_CHILDREN[:3]
OPERATION_DELETE = 'DELETE FROM improvement_operations WHERE id=?'
TABLE_LIST = (
    "SELECT name FROM sqlite_master WHERE type='table' "
    "AND (name LIKE 'improvement_%' OR name='agent_calls') ORDER BY name"
)
SHAPE_LIST = (
    'SELECT type,name,tbl_name,sql FROM sqlite_master '
    "WHERE name LIKE 'improvement_%' ORDER BY type,name"
)


def ordered(connection, table):
    return connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')


def historical(name):
    from _improvement_history import load

    return load(OLD_COMMIT, name, f'_compose_historical7_{name}')


# Snapshot readers. Other test files borrow them through the class below.


def table_rows(store):
    """Rows of every improvement table and of agent_calls, as ordered tuples."""
    with closing(store._conn()) as conn:
        names = [r[0] for r in conn.execute(TABLE_LIST) if r[0] != 'improvement_schema']
        return {t: [tuple(r) for r in ordered(conn, t)] for t in names}


def table_shapes(store):
    with closing(store._conn()) as conn:
        return [tuple(r) for r in conn.execute(SHAPE_LIST)]


def sealed_files(assets):
    base = assets.blobs.root
    return {str(p.relative_to(base)): p.read_bytes() for p in base.rglob('*.enc')}


def backup_digests(store):
    found = store.path.parent.glob(store.path.name + '*.bak')
    return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in found}


class ComposeSchemaTests(unittest.TestCase):
    history = staticmethod(table_rows)
    definitions = staticmethod(table_shapes)
    blobs = staticmethod(sealed_files)
    backups = staticmethod(backup_digests)

    def setUp(self):
        spec = importlib.util.find_spec('improvement_compose_schema')
        self.assertIsNotNone(spec, 'Actual backed-up schema8 composition migration is absent')
        self.migration = importlib.import_module('improvement_compose_schema')
        # Loading the historical modules is slow, so the class keeps the first copy.
        kind = type(self)
        if not hasattr(kind, 'old'):
            kind.old = historical('improvement_store')
            kind.old_blocks = {name: historical(name) for name in SCHEMA_BLOCKS}

    # Fixtures

    def under_old_ensure(self, sample, cleanup_message, step):
        """setUp a borrowed fixture and run `step` with the schema-7 ensure swapped in."""
        with patch.object(store_code, 'ensure', side_effect=self.old.ensure):
            sample.setUp()
            self.addCleanup(lambda: self.assertTrue(sample.doCleanups(), cleanup_message))
            return step()

    def operation_fixture(self):
        sample = operations.OperationExecutionTests()

        def step():
            runner = sample.execution()
            return runner, sample.prepared(runner)

        runner, prepared = self.under_old_ensure(sample, 'Operation fixture cleanup failed', step)
        record, token, receipt = prepared
        self.expect_old_version(sample.store)
        self.assertEqual(record['status'], 'prepared')
        call_id = record['attempts'][-1]['call_id']
        self.assertIsNone(runner.ledger.get(call_id)['engine_at'])
        return sample, runner, record, token, receipt

    def selection_fixture(self):
        sample = selection_suite.ExperimentSelectionTests()
        self.under_old_ensure(sample, 'Selection fixture cleanup failed', sample.select)
        self.expect_old_version(sample.store)
        return sample

    def blank_schema7(self):
        folder = tempfile.TemporaryDirectory(prefix='compose-schema7-')
        self.addCleanup(folder.cleanup)
        db = GoalStore(Path(folder.name) / 'resonance.sqlite3')
        self.old.ensure(db)
        self.expect_old_version(db)
        return db

    def capture(self, sample):
        return table_rows(sample.store), sealed_files(sample.assets)

    # Checks

    def expect_old_version(self, db):
        self.assertEqual(self.old._schema_version(db), 7)

    def expect_new_version(self, db):
        self.assertEqual(store_code._schema_version(db), store_code.SCHEMA_VERSION)

    def expect_rows_kept(self, db, earlier):
        now = table_rows(db)
        self.assertEqual({t: now[t] for t in earlier}, earlier)

    def assert_foreign_keys(self, db):
        with closing(db._conn()) as conn:
            self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def expect_refused(self, db, sql, params=()):
        with self.assertRaises(sqlite3.IntegrityError), db._Tx(db) as conn:
            conn.execute(sql, params)

    def expect_single_backup(self, db, prior, earlier_rows):
        """One new schema-7 backup exists, it holds the rows from before the migration."""
        now = backup_digests(db)
        self.assertEqual({p: now[p] for p in prior}, prior)
        fresh = set(now) - set(prior)
        self.assertEqual(
            len(fresh), 1, 'one serialized schema7 backup, no existing backup overwritten'
        )
        with closing(sqlite3.connect(fresh.pop())) as conn:
            version = conn.execute('SELECT version FROM improvement_schema').fetchone()[0]
            self.assertEqual(version, 7)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            for table, kept in earlier_rows.items():
                self.assertEqual(ordered(conn, table).fetchall(), kept)
        return now

    # Tests

    def test_prepared_operation_rows_ledger_blobs_and_guards_survive_with_one_backup(self):
        sample, runner, record, _token, receipt = self.operation_fixture()
        db = sample.store
        earlier, sealed = self.capture(sample)
        prior = backup_digests(db)
        for table in ['improvement_operations', 'improvement_operation_attempts', 'agent_calls']:
            self.assertTrue(earlier[table])

        store_code.ensure(db)
        self.expect_new_version(db)
        self.expect_rows_kept(db, earlier)
        self.assertEqual(sealed_files(sample.assets), sealed)
        self.assertEqual(runner.workspace.validate(receipt)['data'], sample.data)
        self.assert_foreign_keys(db)
        after = self.expect_single_backup(db, prior, earlier)
        with closing(db._conn()) as conn:
            cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            present = {r[0] for r in cursor}
        self.assertTrue(NEW_TABLES <= present)
        self.expect_refused(db, OPERATION_DELETE, (record['operation_id'],))

        # An old reader refuses the newer schema and never tries to back it up.
        no_backup = patch.object(
            db, '_backup_before', side_effect=AssertionError('Old reader cannot back up')
        )
        with no_backup, self.assertRaises(self.old.SchemaError):
            self.old.ensure(db)
        # A second run of the new ensure is a no-op.
        store_code.ensure(db)
        self.expect_rows_kept(db, earlier)
        self.assertEqual(backup_digests(db), after)
        self.assertEqual(store_code._SCHEMA, self.old._SCHEMA)
        for name, old_block in self.old_blocks.items():
            live = importlib.import_module(name)
            self.assertEqual(
                live.SCHEMA, old_block.SCHEMA, f'{name} old schema constants must be preserved'
            )
            self.assertEqual(
                live.IMMUTABLE,
                old_block.IMMUTABLE,
                f'{name} historical immutable inventory must be preserved',
            )

    def test_selection_children_with_rows_survive_and_keep_their_delete_guards(self):
        sample = self.selection_fixture()
        db = sample.store
        earlier, sealed = self.capture(sample)
        for table in SELECTION_CHILDREN:
            self.assertTrue(earlier[table], table)
        store_code.ensure(db)
        self.expect_new_version(db)
        self.expect_rows_kept(db, earlier)
        self.assertEqual(sealed_files(sample.assets), sealed)
        self.assert_foreign_keys(db)
        for table in NO_DELETE:
            with self.subTest(table=table):
                with self.assertRaises(sqlite3.IntegrityError), db._Tx(db) as conn:
                    conn.execute(f'DELETE FROM {table}')
        self.expect_rows_kept(db, earlier)

    def test_failure_after_the_first_real_table_rebuild_rolls_everything_back(self):
        sample, _runner, record, _token, _receipt = self.operation_fixture()
        db = sample.store
        earlier, sealed = self.capture(sample)
        shape = table_shapes(db)
        real_rebuild = self.migration._rebuild_table
        copies = []

        def rebuild_and_break(*args, **kwargs):
            real_rebuild(*args, **kwargs)
            copies.append(True)
            raise OSError('failure injected once a real table copy, drop and rename is done')

        broken = patch.object(self.migration, '_rebuild_table', side_effect=rebuild_and_break)
        with broken, self.assertRaises(OSError):
            store_code.ensure(db)
        # One table really was rebuilt before failing; the migration as a whole rolled back.
        self.assertEqual(copies, [True])
        self.expect_old_version(db)
        self.assertEqual(table_rows(db), earlier)
        self.assertEqual(table_shapes(db), shape)
        self.assertEqual(sealed_files(sample.assets), sealed)
        self.assert_foreign_keys(db)
        self.expect_refused(db, OPERATION_DELETE, (record['operation_id'],))

    def test_missing_or_changed_schema7_operation_guard_is_refused_not_repaired(self):
        for swapped in [False, True]:
            with self.subTest(altered=swapped):
                db = self.blank_schema7()
                with db._Tx(db) as conn:
                    conn.execute('DROP TRIGGER improvement_operation_delete')
                    if swapped:
                        conn.execute(
                            'CREATE TRIGGER improvement_operation_delete BEFORE DELETE ON improvement_operations '
                            "BEGIN SELECT RAISE(ABORT,'different unknown guard'); END"
                        )
                earlier = table_rows(db)
                shape = table_shapes(db)
                prior = backup_digests(db)
                with self.assertRaises((store_code.SchemaError, store_code.ConflictError)):
                    store_code.ensure(db)
                self.expect_old_version(db)
                self.assertEqual(table_rows(db), earlier)
                self.assertEqual(table_shapes(db), shape)
                self.assertEqual(
                    backup_digests(db),
                    prior,
                    'refuse unknown schema before making a migration backup',
                )

    def test_two_concurrent_migrators_make_one_backup_and_keep_foreign_keys_on(self):
        db = self.selection_fixture().store
        earlier = table_rows(db)
        prior = backup_digests(db)
        together = threading.Barrier(2)

        def migrate(_index):
            together.wait(timeout=10)
            store_code.ensure(db)
            with closing(db._conn()) as conn:
                return conn.execute('PRAGMA foreign_keys').fetchone()[0]

        with ThreadPoolExecutor(2) as workers:
            flags = list(workers.map(migrate, (1, 2)))
        self.assertEqual(flags, [1, 1])
        self.expect_new_version(db)
        self.expect_rows_kept(db, earlier)
        self.expect_single_backup(db, prior, earlier)
        self.assert_foreign_keys(db)

    def test_plain_insert_at_ordinal_three_cannot_skip_typed_composition_publication(self):
        db = self.selection_fixture().store
        store_code.ensure(db)
        earlier = table_rows(db)
        with closing(db._conn()) as conn:
            row = conn.execute('SELECT * FROM improvement_skill_candidates LIMIT 1').fetchone()
        # Ordinal 3 belongs to composition publications, so a direct insert has to fail.
        forged = {**dict(row), 'id': 'isc_unproven_direct_ordinal3', 'ordinal': 3}
        names = list(forged)
        marks = ','.join('?' * len(names))
        insert = f'INSERT INTO improvement_skill_candidates ({",".join(names)}) VALUES({marks})'
        self.expect_refused(db, insert, [forged[n] for n in names])
        self.expect_rows_kept(db, earlier)
        self.assert_foreign_keys(db)


if __name__ == '__main__':
    unittest.main()
