"""Controls for the v10 migration that rely on triggers only; synthetic fixtures are no native proof."""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import subprocess
import sys
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_store as improvement_store_mod
import improvement_recipe_schema as nine_module
import test_improvement_recipe_schema as history_module


class RecipeViewSchemaTests(unittest.TestCase):
    history = staticmethod(history_module.RecipeSchemaTests.history)
    definitions = staticmethod(history_module.RecipeSchemaTests.definitions)
    blobs = staticmethod(history_module.RecipeSchemaTests.blobs)
    backups = staticmethod(history_module.RecipeSchemaTests.backups)
    insert = history_module.RecipeSchemaTests.insert
    recipe = history_module.RecipeSchemaTests.recipe
    ref = history_module.RecipeSchemaTests.ref
    seal = history_module.RecipeSchemaTests.seal
    transition = history_module.RecipeSchemaTests.transition

    @classmethod
    def setUpClass(cls):
        history_module.RecipeSchemaTests.setUpClass()
        import _improvement_history

        cls.old = _improvement_history.load(
            'c93cb718', 'improvement_store', '_recipe_official9_store'
        )
        cls.old_schema = _improvement_history.load(
            'c93cb718', 'improvement_recipe_schema', '_recipe_official9_schema'
        )

    def test_nine_literals_and_every_unmodified_recipe_definition_stay_exact(self):
        import improvement_recipe_view_schema as ten
        from improvement_compose_schema import _name

        self.assertEqual(nine_module.SCHEMA, self.old_schema.SCHEMA)
        self.assertEqual(nine_module.IMMUTABLE, self.old_schema.IMMUTABLE)
        self.assertEqual(nine_module.statements(), self.old_schema.statements())
        historical_sql, current_sql = self.old_schema.statements(), ten.statements()
        self.assertEqual(len(historical_sql), len(current_sql))
        self.assertEqual(
            [
                _name(previous)
                for previous, present in zip(historical_sql, current_sql)
                if previous != present
            ],
            ['improvement_recipe_trial_scope'],
        )

    def fixture(self, *, prepared=False, compose=False):
        helper = history_module.RecipeSchemaTests()
        helper.old = history_module.RecipeSchemaTests.old
        sample = helper.fixture(prepared=prepared, compose=compose)
        self.addCleanup(
            lambda: self.assertTrue(helper.doCleanups(), 'Actual fixture cleanup failed')
        )
        self.old.ensure(sample.store)
        self.assertEqual(improvement_store_mod._schema_version(sample.store), 9)
        return sample

    def populated(self):
        sample = self.fixture()
        self.insert(sample.store, 'improvement_recipes', self.recipe(sample))
        self.insert(sample.store, 'improvement_recipe_trial_refs', self.ref(sample))
        self.seal(sample)
        self.transition(
            sample, status='erased', generation=2, reason='owner_erased', changed_at=102
        )
        return sample

    def test_populated_nine_trigger_only_migration_retains_history_ciphertext_and_backup(self):
        sample = self.populated()
        earlier, defs, ciphertext = (
            self.history(sample.store),
            self.definitions(sample.store),
            self.blobs(sample.assets),
        )
        copies = self.backups(sample.store)
        with patch.object(
            nine_module,
            'migrate',
            side_effect=AssertionError('Installed9 must not recreate recipes'),
        ):
            improvement_store_mod.ensure(sample.store)
        self.assertEqual(
            improvement_store_mod._schema_version(sample.store),
            improvement_store_mod.SCHEMA_VERSION,
        )
        self.assertEqual(
            {lookup_key: self.history(sample.store)[lookup_key] for lookup_key in earlier}, earlier
        )
        self.assertEqual(self.blobs(sample.assets), ciphertext)
        later = {db_row[1]: db_row for db_row in self.definitions(sample.store)}
        altered = [db_row[1] for db_row in defs if later[db_row[1]] != db_row]
        self.assertEqual(altered, ['improvement_recipe_trial_scope'])
        made = set(self.backups(sample.store)) - set(copies)
        self.assertEqual(len(made), 1)
        copy_one = made.pop()
        self.assertTrue(str(copy_one).endswith('.pre-improvement-m2-recipe-views.bak'))
        with closing(sqlite3.connect(copy_one)) as conn:
            self.assertEqual(
                conn.execute('SELECT version FROM improvement_schema').fetchone()[0], 9
            )
            conn.row_factory = sqlite3.Row
            nine_module.assert_installed(conn)
            for relation, db_rows in earlier.items():
                self.assertEqual(
                    [
                        tuple(db_row)
                        for db_row in conn.execute('SELECT * FROM ' + relation + ' ORDER BY rowid')
                    ],
                    db_rows,
                )
        persisted = self.backups(sample.store)
        with patch.object(
            sample.store, '_backup_before', side_effect=AssertionError('Repeated10 cannot back up')
        ):
            improvement_store_mod.ensure(sample.store)
        self.assertEqual(self.backups(sample.store), persisted)
        with self.assertRaises(self.old.SchemaError):
            self.old.ensure(sample.store)

    def test_prepared_lease_call_and_workspace_survive_nine_to_ten(self):
        sample = self.fixture(prepared=True)
        earlier, ciphertext = self.history(sample.store), self.blobs(sample.assets)
        improvement_store_mod.ensure(sample.store)
        self.assertEqual(
            improvement_store_mod._schema_version(sample.store),
            improvement_store_mod.SCHEMA_VERSION,
        )
        self.assertEqual(
            {lookup_key: self.history(sample.store)[lookup_key] for lookup_key in earlier}, earlier
        )
        self.assertEqual(ciphertext, self.blobs(sample.assets))
        self.assertEqual(
            sample.prepared_service.workspace.validate(sample.prepared_receipt)['data'],
            sample.data,
        )

    def test_actual_encrypted_nine_recipe_and_withdrawal_event_survive_trigger_migration(self):
        import test_improvement_recipe_archive as archives
        from improvement_recipe_records import RecipeRecords

        sample = archives.RecipeArchiveTests()
        with patch.object(improvement_store_mod, 'ensure', side_effect=self.old.ensure):
            sample.setUp()
            self.addCleanup(
                lambda: self.assertTrue(sample.doCleanups(), 'Actual archive cleanup failed')
            )
            persisted = sample.capture()
            records = RecipeRecords(sample.assets)
            withdrawn = records.revoke(
                sample.owner,
                persisted['recipe_id'],
                expected_generation=1,
                event_key='nine-recipe-owner-revoke',
            )
            sample.assets.set_policy(
                sample.owner, 'off', expected_version=0, event_key='nine-recipe-owner-off'
            )
        self.assertEqual(improvement_store_mod._schema_version(sample.store), 9)
        earlier, ciphertext, copies = (
            self.history(sample.store),
            self.blobs(sample.assets),
            self.backups(sample.store),
        )
        self.assertTrue(
            sample.assets.blobs._path(sample.owner.brain_id, persisted['manifest_hash'])
            .read_bytes()
            .startswith(b'enc:')
        )
        improvement_store_mod.ensure(sample.store)
        self.assertEqual(
            improvement_store_mod._schema_version(sample.store),
            improvement_store_mod.SCHEMA_VERSION,
        )
        # Version11 merely adds the empty activation table; no historical row changes.
        self.assertEqual(
            {lookup_key: self.history(sample.store)[lookup_key] for lookup_key in earlier}, earlier
        )
        self.assertEqual(self.blobs(sample.assets), ciphertext)
        self.assertEqual(len(set(self.backups(sample.store)) - set(copies)), 1)
        with patch.object(
            sample.assets.blobs,
            'read',
            side_effect=AssertionError('Historical control cannot decrypt'),
        ):
            self.assertEqual(
                records.get(sample.owner, persisted['recipe_id'])['record_status'], 'revoked'
            )
            self.assertEqual(
                records.revoke(
                    sample.owner,
                    persisted['recipe_id'],
                    expected_generation=1,
                    event_key='nine-recipe-owner-revoke',
                ),
                withdrawn,
            )

    def test_interrupted_trigger_replacement_rolls_back_nine_and_reattempt_retains_backup(self):
        import improvement_recipe_view_schema as ten

        sample = self.populated()
        earlier, defs = self.history(sample.store), self.definitions(sample.store)
        observed_value = ten.statements()
        cause = next(
            statement
            for statement in observed_value
            if statement.startswith('CREATE TRIGGER improvement_recipe_trial_scope ')
        )
        with (
            patch.object(
                ten,
                'statements',
                return_value=tuple(
                    statement.replace(' BEFORE INSERT ', ' INVALID INSERT ')
                    if statement == cause
                    else statement
                    for statement in observed_value
                ),
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            improvement_store_mod.ensure(sample.store)
        self.assertEqual(improvement_store_mod._schema_version(sample.store), 9)
        self.assertEqual(self.history(sample.store), earlier)
        self.assertEqual(self.definitions(sample.store), defs)
        persisted = self.backups(sample.store)
        improvement_store_mod.ensure(sample.store)
        self.assertEqual(
            improvement_store_mod._schema_version(sample.store),
            improvement_store_mod.SCHEMA_VERSION,
        )
        self.assertEqual(self.backups(sample.store), persisted)

    def test_two_first_writers_publish_one_ten_and_preserve_exact_nine_backup(self):
        sample = self.populated()
        earlier, copies = self.history(sample.store), self.backups(sample.store)
        gate = threading.Barrier(2)

        def do_write(_):
            gate.wait(timeout=10)
            improvement_store_mod.ensure(sample.store)
            with closing(sample.store._conn()) as conn:
                return conn.execute('PRAGMA foreign_keys').fetchone()[0]

        with ThreadPoolExecutor(max_workers=2) as collection:
            self.assertEqual(list(collection.map(do_write, (1, 2))), [1, 1])
        self.assertEqual(
            improvement_store_mod._schema_version(sample.store),
            improvement_store_mod.SCHEMA_VERSION,
        )
        self.assertEqual(len(set(self.backups(sample.store)) - set(copies)), 1)
        self.assertEqual(
            {lookup_key: self.history(sample.store)[lookup_key] for lookup_key in earlier}, earlier
        )

    def test_altered_nine_incomplete_ten_reserved_collision_and_future_decline_before_backup(self):
        for edit_op in ('altered9', 'partial10', 'reserved', 'foreign_artifact', 'future'):
            with self.subTest(mutation=edit_op):
                sample = self.fixture()
                with sample.store._Tx(sample.store) as conn:
                    if edit_op == 'altered9':
                        conn.execute('DROP TRIGGER improvement_recipe_trial_scope')
                        conn.execute(
                            'CREATE TRIGGER improvement_recipe_trial_scope BEFORE INSERT ON improvement_recipe_trial_refs BEGIN SELECT 1; END'
                        )
                    elif edit_op == 'reserved':
                        conn.execute('CREATE TABLE improvement_recipe_view_scope(private TEXT)')
                    elif edit_op == 'foreign_artifact':
                        conn.execute(
                            'CREATE TRIGGER IMPROVEMENT_RECIPE_PRIVATE BEFORE INSERT ON improvement_events BEGIN SELECT 1; END'
                        )
                    else:
                        conn.execute(
                            'UPDATE improvement_schema SET version=?',
                            (
                                10
                                if edit_op == 'partial10'
                                else improvement_store_mod.SCHEMA_VERSION + 1,
                            ),
                        )
                earlier, defs, copies = (
                    self.history(sample.store),
                    self.definitions(sample.store),
                    self.backups(sample.store),
                )
                with self.assertRaises(
                    (improvement_store_mod.ConflictError, improvement_store_mod.SchemaError)
                ):
                    improvement_store_mod.ensure(sample.store)
                self.assertEqual(self.history(sample.store), earlier)
                self.assertEqual(self.definitions(sample.store), defs)
                self.assertEqual(self.backups(sample.store), copies)

    def test_current_ten_role_and_compose_guards_decline_changed_effective_recipe_family(self):
        import improvement_operation_schema as roles
        import improvement_recipe_view_schema as ten

        sample = self.fixture(compose=True)
        with closing(sample.store._conn()) as conn:
            sample.service._connection(conn)
            roles.assert_installed(conn)
        improvement_store_mod.ensure(sample.store)
        with closing(sample.store._conn()) as conn:
            roles.assert_installed(conn)
            sample.service._connection(conn)
            ten.assert_installed(conn)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            with self.assertRaises(improvement_store_mod.ConflictError):
                nine_module.assert_installed(conn)
        with sample.store._Tx(sample.store) as conn:
            conn.execute('DROP TRIGGER improvement_recipe_trial_scope')
            conn.execute(
                'CREATE TRIGGER improvement_recipe_trial_scope BEFORE INSERT ON improvement_recipe_trial_refs BEGIN SELECT 1; END'
            )
        with closing(sample.store._conn()) as conn:
            with self.assertRaisesRegex(
                improvement_store_mod.ConflictError, 'operation_schema_changed'
            ):
                roles.assert_installed(conn)
            with self.assertRaisesRegex(
                improvement_store_mod.ConflictError, 'operation_schema_changed'
            ):
                sample.service._connection(conn)
            with self.assertRaises(improvement_store_mod.ConflictError):
                ten.assert_installed(conn)


if __name__ == '__main__':
    unittest.main()
