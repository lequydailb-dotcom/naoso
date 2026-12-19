"""Real SQLite and Fernet archive controls; synthetic results give no right to retrieve."""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import hashlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import improvement_store as improvement_store_mod
from resonance_store import GoalStore, Principal
import test_improvement_compose_schema as history_module
import test_improvement_compose_permissions as permissions
import test_improvement_experiment_selection as selection_module


class RecipeSchemaTests(unittest.TestCase):
    history = staticmethod(history_module.ComposeSchemaTests.history)
    definitions = staticmethod(history_module.ComposeSchemaTests.definitions)
    blobs = staticmethod(history_module.ComposeSchemaTests.blobs)
    backups = staticmethod(history_module.ComposeSchemaTests.backups)

    @classmethod
    def setUpClass(cls):
        import _improvement_history

        unparsed = _improvement_history.source('3fad8de8', 'improvement_store')
        cls.old_raw_hash = hashlib.sha256(unparsed).hexdigest()
        cls.old = _improvement_history.load(
            '3fad8de8', 'improvement_store', '_recipe_official8_store'
        )

    def fixture(self, *, compose=False, prepared=False):
        if prepared:
            sample = history_module.operations.OperationExecutionTests()
        elif compose:
            sample = permissions.ComposePermissionTests()
        else:
            sample = selection_module.ExperimentSelectionTests()
        with patch.object(improvement_store_mod, 'ensure', side_effect=self.old.ensure):
            sample.setUp()
            self.addCleanup(
                lambda: self.assertTrue(sample.doCleanups(), 'Actual fixture cleanup failed')
            )
            if prepared:
                svc = sample.execution()
                sample.prepared_receipt = sample.prepared(svc)[-1]
                sample.prepared_service = svc
            if compose:
                sample.authorize()
        self.assertEqual(improvement_store_mod._schema_version(sample.store), 8)
        return sample

    def insert(self, store, table, row):
        with store._Tx(store) as conn:
            conn.execute(
                'INSERT INTO '
                + table
                + '('
                + ','.join(row)
                + ') VALUES('
                + ','.join('?' for _ in row)
                + ')',
                list(row.values()),
            )

    def recipe(self, fixture, identifier='recipe-a', **changes):
        with closing(fixture.store._conn()) as conn:
            contender = conn.execute(
                'SELECT * FROM improvement_skill_candidates ORDER BY ordinal'
            ).fetchone()
            ctx = conn.execute(
                'SELECT * FROM improvement_trial_contexts WHERE id=?', (contender['context_id'],)
            ).fetchone()
            destination = conn.execute(
                'SELECT * FROM improvement_targets WHERE id=?', (contender['target_id'],)
            ).fetchone()
            summary = conn.execute(
                'SELECT * FROM improvement_comparison_reports ORDER BY rowid'
            ).fetchone()
        checksum = hashlib.sha256(identifier.encode()).hexdigest()
        db_row = dict(
            id=identifier,
            brain_id=contender['brain_id'],
            experiment_id=contender['experiment_id'],
            context_id=contender['context_id'],
            target_id=contender['target_id'],
            base_revision_id=contender['base_revision_id'],
            candidate_id=contender['id'],
            comparison_report_id=summary['id'],
            manifest_hash=checksum,
            manifest_blob_hash=checksum,
            source_basis_hash='1' * 64,
            scope_hash=ctx['scope_hash'],
            engine_config_hash=ctx['engine_config_hash'],
            owner_rule_hash='2' * 64,
            target_protected_hash=destination['protected_hash'],
            source_authority_hash='3' * 64,
            language='en',
            verdict='untested',
            checked_at=100.0,
            created_at=101.0,
            expires_at=201.0,
            actor='fixture-owner',
        )
        db_row.update(changes)
        return db_row

    def ref(self, fixture, recipe_id='recipe-a', **changes):
        with closing(fixture.store._conn()) as conn:
            outcome = conn.execute(
                'SELECT * FROM improvement_trial_results ORDER BY rowid'
            ).fetchone()
        db_row = dict(
            recipe_id=recipe_id,
            brain_id=outcome['brain_id'],
            position=0,
            trial_id=outcome['trial_id'],
            attempt=outcome['attempt'],
            result_id=outcome['id'],
            result_hash=outcome['result_hash'],
            trace_hash='4' * 64,
            trace_count=1,
        )
        db_row.update(changes)
        return db_row

    def seal(self, fixture, identifier='recipe-a', **changes):
        db_row = dict(
            recipe_id=identifier,
            brain_id=fixture.owner.brain_id,
            status='active',
            generation=1,
            reason=None,
            successor_id=None,
            changed_at=101.0,
        )
        db_row.update(changes)
        self.insert(fixture.store, 'improvement_recipe_states', db_row)

    def transition(self, fixture, identifier='recipe-a', **changes):
        with fixture.store._Tx(fixture.store) as conn:
            conn.execute(
                'UPDATE improvement_recipe_states SET '
                + ','.join(lookup_key + '=?' for lookup_key in changes)
                + ' WHERE recipe_id=?',
                [*changes.values(), identifier],
            )

    def test_fresh_store_installs_actual_archive_and_exact_version_ten(self):
        with tempfile.TemporaryDirectory(prefix='recipe-fresh-') as folder:
            repo_store = GoalStore(Path(folder) / 'resonance.sqlite3')
            improvement_store_mod.ensure(repo_store)
            self.assertEqual(
                improvement_store_mod._schema_version(repo_store),
                improvement_store_mod.SCHEMA_VERSION,
                'Actual additive recipe migration is absent',
            )
            with closing(repo_store._conn()) as conn:
                importlib.import_module('improvement_recipe_view_schema').assert_installed(conn)
                self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_official_nonempty_eight_is_additive_retains_compose_history_and_ciphertext(self):
        sample = self.fixture(compose=True)
        earlier, defs, ciphertext, copies = (
            self.history(sample.store),
            self.definitions(sample.store),
            self.blobs(sample.assets),
            self.backups(sample.store),
        )
        self.assertTrue(earlier['improvement_compose_authorizations'])
        self.assertTrue(earlier['improvement_comparison_reports'])
        import improvement_compose_schema as compose

        with patch.object(
            compose, 'migrate', side_effect=AssertionError('Installed8 must never rebuild')
        ):
            improvement_store_mod.ensure(sample.store)
        later = self.history(sample.store)
        self.assertEqual({lookup_key: later[lookup_key] for lookup_key in earlier}, earlier)
        new_definitions = {db_row[1]: db_row for db_row in self.definitions(sample.store)}
        self.assertEqual([new_definitions[db_row[1]] for db_row in defs], defs)
        self.assertEqual(ciphertext, self.blobs(sample.assets))
        made = set(self.backups(sample.store)) - set(copies)
        self.assertEqual(len(made), 1)
        copy_one = made.pop()
        self.assertTrue(str(copy_one).endswith('.pre-improvement-m2-recipes.bak'))
        with closing(sqlite3.connect(copy_one)) as conn:
            self.assertEqual(
                conn.execute('SELECT version FROM improvement_schema').fetchone()[0], 8
            )
            for relation, db_rows in earlier.items():
                self.assertEqual(
                    conn.execute('SELECT * FROM ' + relation + ' ORDER BY rowid').fetchall(),
                    db_rows,
                )
        persisted = self.backups(sample.store)
        with patch.object(
            sample.store, '_backup_before', side_effect=AssertionError('Repeated9 cannot back up')
        ):
            improvement_store_mod.ensure(sample.store)
        self.assertEqual(self.backups(sample.store), persisted)
        with self.assertRaises(self.old.SchemaError):
            self.old.ensure(sample.store)

    def test_actual_prepared_lease_workspace_and_call_remain_unchanged(self):
        sample = self.fixture(prepared=True)
        earlier, ciphertext = self.history(sample.store), self.blobs(sample.assets)
        improvement_store_mod.ensure(sample.store)
        self.assertEqual(
            {lookup_key: self.history(sample.store)[lookup_key] for lookup_key in earlier}, earlier
        )
        self.assertEqual(self.blobs(sample.assets), ciphertext)
        self.assertEqual(
            sample.prepared_service.workspace.validate(sample.prepared_receipt)['data'],
            sample.data,
        )

    def test_known_eight_fresh_reader_neither_migrates_nor_decrypts(self):
        sample = self.fixture()
        earlier = self.definitions(sample.store)
        with (
            patch.object(
                improvement_store_mod,
                'ensure',
                side_effect=AssertionError('Cold read cannot migrate'),
            ),
            patch.object(
                sample.assets.blobs, 'read', side_effect=AssertionError('Metadata cannot decrypt')
            ),
        ):
            consumer = improvement_store_mod.read_existing(sample.store.path, sample.assets.blobs)
            self.assertTrue(consumer.targets(sample.owner))
        self.assertEqual(improvement_store_mod._schema_version(sample.store), 8)
        self.assertEqual(self.definitions(sample.store), earlier)

    def predecessor(self, version):
        folder = tempfile.TemporaryDirectory(prefix='recipe-older-')
        self.addCleanup(folder.cleanup)
        repo_store = GoalStore(Path(folder.name) / 'resonance.sqlite3')
        chunks = ['case', 'trial', 'candidate', 'experiment', 'operation', 'view']
        with repo_store._Tx(repo_store) as conn:
            for statement in improvement_store_mod._SCHEMA:
                conn.execute(statement)
            improvement_store_mod._immutable_triggers(
                conn,
                (
                    'improvement_revisions',
                    'improvement_bundles',
                    'improvement_bundle_assets',
                    'improvement_events',
                ),
            )
            for label in chunks[: version - 1]:
                chunk = importlib.import_module('improvement_' + label + '_schema')
                for statement in chunk.SCHEMA:
                    conn.execute(statement)
                improvement_store_mod._immutable_triggers(conn, chunk.IMMUTABLE)
            conn.execute('INSERT INTO improvement_schema VALUES(1,?)', (version,))
        return repo_store

    def test_known_one_through_seven_follow_actual_predecessor_sql(self):
        import improvement_compose_schema as compose

        for revision in range(1, 8):
            with self.subTest(version=revision):
                repo_store = self.predecessor(revision)
                improvement_store_mod.ensure(repo_store)
                self.assertEqual(
                    improvement_store_mod._schema_version(repo_store),
                    improvement_store_mod.SCHEMA_VERSION,
                )
                with closing(repo_store._conn()) as conn:
                    compose.assert_installed(conn)
                    importlib.import_module('improvement_recipe_view_schema').assert_installed(conn)
                    self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)

    def test_drafts_collisions_incomplete_nine_and_future_decline_before_backup(self):
        for edit_op in ('missing', 'changed', 'collision', 'partial9', 'future11'):
            with self.subTest(mutation=edit_op):
                sample = self.fixture()
                with sample.store._Tx(sample.store) as conn:
                    if edit_op in ('missing', 'changed'):
                        conn.execute('DROP TRIGGER improvement_composer_permission')
                        if edit_op == 'changed':
                            conn.execute(
                                'CREATE TRIGGER improvement_composer_permission BEFORE INSERT ON improvement_operations BEGIN SELECT 1; END'
                            )
                    elif edit_op == 'collision':
                        conn.execute('CREATE TABLE improvement_recipe_private(secret TEXT)')
                    else:
                        conn.execute(
                            'UPDATE improvement_schema SET version=?',
                            (9 if edit_op == 'partial9' else 11,),
                        )
                earlier, defs, copies = (
                    self.history(sample.store),
                    self.definitions(sample.store),
                    self.backups(sample.store),
                )
                with self.assertRaises(
                    (improvement_store_mod.SchemaError, improvement_store_mod.ConflictError)
                ):
                    improvement_store_mod.ensure(sample.store)
                self.assertEqual(self.history(sample.store), earlier)
                self.assertEqual(self.definitions(sample.store), defs)
                self.assertEqual(self.backups(sample.store), copies)

    def test_interrupted_middle_ddl_rolls_back_finished_eight_and_reattempt_holds_backup(self):
        sample = self.fixture()
        schema = importlib.import_module('improvement_recipe_schema')
        earlier, defs = self.history(sample.store), self.definitions(sample.store)
        observed_value = schema.statements()
        with (
            patch.object(
                schema,
                'statements',
                return_value=(*observed_value[:2], 'INVALID INJECTED SQL', *observed_value[2:]),
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            improvement_store_mod.ensure(sample.store)
        self.assertEqual(improvement_store_mod._schema_version(sample.store), 8)
        self.assertEqual(self.history(sample.store), earlier)
        self.assertEqual(self.definitions(sample.store), defs)
        copies = self.backups(sample.store)
        improvement_store_mod.ensure(sample.store)
        self.assertEqual(self.backups(sample.store), copies)
        with closing(sample.store._conn()) as conn:
            self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_case_insensitive_private_table_collision_declines_before_backup(self):
        sample = self.fixture()
        with sample.store._Tx(sample.store) as conn:
            conn.execute('CREATE TABLE IMPROVEMENT_RECIPES(private TEXT)')
        defs, copies = self.definitions(sample.store), self.backups(sample.store)
        with self.assertRaises(
            (
                improvement_store_mod.SchemaError,
                improvement_store_mod.ConflictError,
                sqlite3.OperationalError,
            )
        ):
            improvement_store_mod.ensure(sample.store)
        self.assertEqual(improvement_store_mod._schema_version(sample.store), 8)
        self.assertEqual(self.definitions(sample.store), defs)
        self.assertEqual(
            self.backups(sample.store),
            copies,
            'SQLite identifiers collide regardless of case; refuse before backup',
        )

    def test_two_connections_first_writers_publish_one_nine_and_one_preserved_backup(self):
        sample = self.fixture()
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

    def test_genuine_recipe_refs_seal_and_history_immutable(self):
        sample = self.fixture()
        improvement_store_mod.ensure(sample.store)
        self.insert(sample.store, 'improvement_recipes', self.recipe(sample))
        self.insert(sample.store, 'improvement_recipe_trial_refs', self.ref(sample))
        self.seal(sample)
        for relation in ('improvement_recipes', 'improvement_recipe_trial_refs'):
            for step in (
                'DELETE FROM ' + relation,
                'UPDATE ' + relation + ' SET brain_id=brain_id',
            ):
                with (
                    self.subTest(action=step),
                    self.assertRaises(sqlite3.IntegrityError),
                    sample.store._Tx(sample.store) as conn,
                ):
                    conn.execute(step)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(sample.store, 'improvement_recipe_trial_refs', self.ref(sample, position=1))

    def test_recipe_identity_scope_hash_dates_report_and_contender_mismatches_fail_sql(self):
        sample = self.fixture(compose=True)
        improvement_store_mod.ensure(sample.store)
        with closing(sample.store._conn()) as conn:
            next_one = conn.execute(
                'SELECT id FROM improvement_skill_candidates WHERE ordinal=2'
            ).fetchone()[0]
            other_target = conn.execute(
                'SELECT id FROM improvement_targets WHERE id!=?',
                (self.recipe(sample)['target_id'],),
            ).fetchone()
        deltas = [
            dict(brain_id='other-brain'),
            dict(context_id='missing'),
            dict(experiment_id='missing'),
            dict(base_revision_id='missing'),
            dict(target_id='missing'),
            dict(candidate_id=next_one),
            dict(scope_hash='a' * 64),
            dict(engine_config_hash='a' * 64),
            dict(target_protected_hash='a' * 64),
            dict(manifest_hash='A' * 64),
            dict(manifest_hash='g' * 64),
            dict(manifest_blob_hash='a' * 64),
            dict(source_basis_hash='1' * 63),
            dict(owner_rule_hash=''),
            dict(source_authority_hash='z' * 64),
            dict(language='fr'),
            dict(verdict='eligible'),
            dict(actor=''),
            dict(id=''),
            dict(checked_at=-1),
            dict(checked_at=102),
            dict(created_at=2**53),
            dict(expires_at=101),
            dict(expires_at=2592102),
            dict(created_at='tomorrow'),
            dict(checked_at=None),
            dict(comparison_report_id='missing'),
        ]
        if other_target:
            deltas.append(dict(target_id=other_target[0]))
        for delta in deltas:
            with self.subTest(change=delta), self.assertRaises(sqlite3.IntegrityError):
                self.insert(sample.store, 'improvement_recipes', self.recipe(sample, **delta))
        # SQL pins the owner-rule metadata but does not authenticate how the host derived it.
        self.insert(
            sample.store,
            'improvement_recipes',
            self.recipe(sample, owner_rule_hash='a' * 64, comparison_report_id=None),
        )

    def test_trial_refs_require_actual_same_trial_attempt_result_and_owned_experiment(self):
        sample = self.fixture()
        improvement_store_mod.ensure(sample.store)
        self.insert(sample.store, 'improvement_recipes', self.recipe(sample))
        with closing(sample.store._conn()) as conn:
            counterpart = conn.execute(
                'SELECT id FROM improvement_trial_results ORDER BY rowid DESC'
            ).fetchone()[0]
        for delta in (
            dict(brain_id='other'),
            dict(result_id=counterpart),
            dict(result_hash='a' * 64),
            dict(trial_id='missing'),
            dict(attempt=2),
            dict(attempt=3),
            dict(position=-1),
            dict(position=4000),
            dict(position=0.5),
            dict(trace_count=0),
            dict(trace_count=1.5),
            dict(trace_hash='A' * 64),
        ):
            with self.subTest(change=delta), self.assertRaises(sqlite3.IntegrityError):
                self.insert(
                    sample.store, 'improvement_recipe_trial_refs', self.ref(sample, **delta)
                )
        self.insert(sample.store, 'improvement_recipe_trial_refs', self.ref(sample))

    def test_present_alien_and_unrelated_context_base_experiment_and_trial_may_not_be_rebound(
        self,
    ):
        sample = self.fixture()
        improvement_store_mod.ensure(sample.store)
        pristine = self.recipe(sample)
        contents = b'---\nname: foreign\n---\nPreserve foreign owner rules.\n'
        checksum = hashlib.sha256(contents).hexdigest()
        alien = sample.assets.capture(
            Principal('owner', 'other-owner', 'foreign-brain'),
            improvement_store_mod.SourceSnapshot(
                'skill',
                'skills/foreign/SKILL.md',
                checksum,
                checksum,
                True,
                'user_protected',
                'foreign-inode',
            ),
            contents,
            event_key='fixture-foreign-source',
        )
        with closing(sample.store._conn()) as conn:
            ctx = dict(
                conn.execute(
                    'SELECT * FROM improvement_trial_contexts WHERE id=?', (pristine['context_id'],)
                ).fetchone()
            )
            revision = dict(
                conn.execute(
                    'SELECT * FROM improvement_revisions WHERE id=?',
                    (pristine['base_revision_id'],),
                ).fetchone()
            )
            experiment = dict(conn.execute('SELECT * FROM improvement_experiments').fetchone())
            outcome = dict(
                conn.execute('SELECT * FROM improvement_trial_results ORDER BY rowid').fetchone()
            )
            trial = dict(
                conn.execute(
                    'SELECT * FROM improvement_trials WHERE id=?', (outcome['trial_id'],)
                ).fetchone()
            )
        ctx.update(id='unrelated-context', experiment_id='unrelated-experiment')
        self.insert(sample.store, 'improvement_trial_contexts', ctx)
        revision.update(id='unrelated-base', manifest_hash='d' * 64)
        self.insert(sample.store, 'improvement_revisions', revision)
        sample.h.h.plans().records.begin_stop(
            sample.owner,
            pristine['experiment_id'],
            kind='cancelled',
            reason='owner_requested',
            expected_generation=sample.saved['generation'],
            event_key='fixture-stop-for-other-experiment',
        )
        with sample.store._Tx(sample.store) as conn:
            conn.execute(
                "UPDATE improvement_experiments SET phase='cancelled',generation=generation+1 WHERE id=?",
                (pristine['experiment_id'],),
            )
        self.insert(
            sample.store,
            'improvement_trial_context_grants',
            dict(
                context_id=ctx['id'],
                brain_id=ctx['brain_id'],
                generation=1,
                status='active',
                revoked_at=None,
            ),
        )
        experiment.update(
            id='unrelated-experiment', context_id=ctx['id'], phase='proposed', generation=1
        )
        self.insert(sample.store, 'improvement_experiments', experiment)
        for delta in (
            dict(brain_id='foreign-brain'),
            dict(target_id=alien['target_id']),
            dict(base_revision_id=alien['revision_id']),
            dict(base_revision_id=revision['id']),
            dict(context_id=ctx['id']),
            dict(experiment_id=experiment['id']),
        ):
            with self.subTest(change=delta), self.assertRaises(sqlite3.IntegrityError):
                self.insert(sample.store, 'improvement_recipes', self.recipe(sample, **delta))
        self.insert(sample.store, 'improvement_recipes', pristine)
        # A finished result and attempt really exist, yet this extra trial has no owned
        # preparation or comparison link. A result id alone cannot grant membership.
        trial.update(id='unlinked-trial', logical_key='unlinked-logical')
        self.insert(sample.store, 'improvement_trials', trial)
        from agent_ledger import CallLedger

        with sample.store._Tx(sample.store) as conn:
            invocation = CallLedger(sample.store).reserve(
                purpose='improve_probe',
                reason_ref='fixture-unlinked',
                brain_id=sample.owner.brain_id,
                context_ref='fixture-unlinked',
                obligation=True,
                mirror_ref='fixture-unlinked',
                attempt=1,
                now=101,
                c=conn,
            )
        self.insert(
            sample.store,
            'improvement_trial_attempts',
            dict(
                trial_id=trial['id'],
                brain_id=trial['brain_id'],
                attempt=1,
                status='completed',
                call_id=invocation,
                created_at=101,
                updated_at=101,
            ),
        )
        outcome.update(id='unlinked-result', trial_id=trial['id'])
        self.insert(sample.store, 'improvement_trial_results', outcome)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(
                sample.store,
                'improvement_recipe_trial_refs',
                self.ref(sample, trial_id=trial['id'], result_id=outcome['id']),
            )

    def test_availability_cas_revoke_lapse_supersession_and_terminal_erasure(self):
        sample = self.fixture()
        improvement_store_mod.ensure(sample.store)
        identifiers = ('recipe-a', 'recipe-b', 'recipe-c', 'recipe-d', 'recipe-other', 'recipe-vi')
        for ident in identifiers:
            self.insert(
                sample.store,
                'improvement_recipes',
                self.recipe(
                    sample,
                    ident,
                    owner_rule_hash='a' * 64 if ident == 'recipe-other' else '2' * 64,
                    language='vi' if ident == 'recipe-vi' else 'en',
                ),
            )
        for delta in (
            dict(status='revoked'),
            dict(generation=2),
            dict(reason='owner_revoked'),
            dict(successor_id='recipe-b'),
            dict(changed_at=102),
        ):
            with self.subTest(initial=delta), self.assertRaises(sqlite3.IntegrityError):
                self.seal(sample, **delta)
        for ident in identifiers:
            self.seal(sample, ident)
        for delta in (
            dict(status='active', generation=2),
            dict(status='revoked', reason=None, generation=2),
            dict(status='revoked', reason='owner_revoked', generation=1),
            dict(status='revoked', reason='owner_revoked', generation=2, changed_at=100),
            dict(status='expired', reason='retention_expired', generation=2, changed_at=200),
            dict(status='superseded', reason='superseded', successor_id='recipe-a', generation=2),
            dict(
                status='superseded', reason='superseded', successor_id='recipe-other', generation=2
            ),
            dict(status='superseded', reason='superseded', successor_id='recipe-vi', generation=2),
            dict(recipe_id='recipe-b', generation=2),
            dict(brain_id='foreign-brain', generation=2),
            dict(status='erased', reason='owner_erased', generation=2, changed_at=2**53),
            dict(status='revoked', reason='owner_revoked', successor_id='recipe-b', generation=2),
        ):
            with self.subTest(update=delta), self.assertRaises(sqlite3.IntegrityError):
                self.transition(sample, **delta)
        self.transition(
            sample, status='revoked', reason='owner_revoked', generation=2, changed_at=102
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.transition(sample, status='active', reason=None, generation=3)
        self.transition(
            sample, status='erased', reason='source_erased', generation=3, changed_at=103
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.transition(
                sample, status='erased', reason='owner_erased', generation=4, changed_at=104
            )
        self.transition(
            sample,
            'recipe-b',
            status='expired',
            reason='retention_expired',
            generation=2,
            changed_at=201,
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.transition(
                sample,
                'recipe-c',
                status='superseded',
                reason='superseded',
                successor_id='recipe-b',
                generation=2,
            )
        self.transition(
            sample,
            'recipe-b',
            status='erased',
            reason='owner_erased',
            generation=3,
            changed_at=202,
        )
        self.transition(
            sample,
            'recipe-c',
            status='superseded',
            reason='superseded',
            successor_id='recipe-d',
            generation=2,
            changed_at=102,
        )
        self.transition(
            sample,
            'recipe-c',
            status='erased',
            reason='owner_erased',
            successor_id=None,
            generation=3,
            changed_at=103,
        )
        with (
            self.assertRaises(sqlite3.IntegrityError),
            sample.store._Tx(sample.store) as conn,
        ):
            conn.execute('DELETE FROM improvement_recipe_states')

    def test_sql_replace_may_not_rewrite_history_or_remove_a_withdrawal_tombstone(self):
        sample = self.fixture()
        improvement_store_mod.ensure(sample.store)
        formula = self.recipe(sample)
        reference = self.ref(sample)
        self.insert(sample.store, 'improvement_recipes', formula)
        self.insert(sample.store, 'improvement_recipe_trial_refs', reference)
        for relation, db_row in (
            ('improvement_recipes', dict(formula, verdict='helped')),
            ('improvement_recipes', dict(formula, id='recipe-replacement')),
            ('improvement_recipe_trial_refs', dict(reference, trace_hash='e' * 64)),
            ('improvement_recipe_trial_refs', dict(reference, position=1)),
        ):
            with (
                self.subTest(table=relation),
                self.assertRaises(sqlite3.IntegrityError),
                sample.store._Tx(sample.store) as conn,
            ):
                conn.execute(
                    'INSERT OR REPLACE INTO '
                    + relation
                    + '('
                    + ','.join(db_row)
                    + ') VALUES('
                    + ','.join('?' for _ in db_row)
                    + ')',
                    list(db_row.values()),
                )
        self.seal(sample)
        self.transition(
            sample, status='revoked', reason='owner_revoked', generation=2, changed_at=102
        )
        with (
            self.assertRaises(sqlite3.IntegrityError),
            sample.store._Tx(sample.store) as conn,
        ):
            conn.execute(
                "INSERT OR REPLACE INTO improvement_recipe_states VALUES(?,?,'active',1,NULL,NULL,101)",
                ('recipe-a', sample.owner.brain_id),
            )

    def test_embedded_nul_suffix_may_not_extend_any_archive_checksum(self):
        sample = self.fixture()
        improvement_store_mod.ensure(sample.store)
        formula = self.recipe(sample)
        fields = (
            'source_basis_hash',
            'scope_hash',
            'engine_config_hash',
            'owner_rule_hash',
            'target_protected_hash',
            'source_authority_hash',
        )

        def malformed(value):
            return value + '\0suffix', value + '\0', value[:32] + '\0' + value[32:]

        deltas = [
            {attribute_name: value}
            for attribute_name in fields
            for value in malformed(formula[attribute_name])
        ]
        deltas.extend(
            dict(manifest_hash=value, manifest_blob_hash=value)
            for value in malformed(formula['manifest_hash'])
        )
        for delta in deltas:
            db_row = dict(formula, **delta)
            with (
                self.subTest(recipe_digests=tuple(delta)),
                closing(sample.store._conn()) as conn,
            ):
                conn.execute('BEGIN IMMEDIATE')
                try:
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            'INSERT INTO improvement_recipes('
                            + ','.join(db_row)
                            + ') VALUES('
                            + ','.join('?' for _ in db_row)
                            + ')',
                            list(db_row.values()),
                        )
                finally:
                    conn.rollback()
        self.insert(sample.store, 'improvement_recipes', formula)
        for attribute_name in ('result_hash', 'trace_hash'):
            for value in malformed(self.ref(sample)[attribute_name]):
                reference = self.ref(sample, **{attribute_name: value})
                with (
                    self.subTest(ref_digest=attribute_name, value=value),
                    closing(sample.store._conn()) as conn,
                ):
                    conn.execute('BEGIN IMMEDIATE')
                    try:
                        with self.assertRaises(sqlite3.IntegrityError):
                            conn.execute(
                                'INSERT INTO improvement_recipe_trial_refs('
                                + ','.join(reference)
                                + ') VALUES('
                                + ','.join('?' for _ in reference)
                                + ')',
                                list(reference.values()),
                            )
                    finally:
                        conn.rollback()

    def test_nine_role_and_concrete_compose_connection_authenticate_both_guard_families(self):
        sample = self.fixture(compose=True)
        improvement_store_mod.ensure(sample.store)
        import improvement_operation_schema as operations

        with closing(sample.store._conn()) as conn:
            sample.service._connection(conn)
            operations.assert_installed(conn)
        for cause in ('improvement_composer_permission', 'improvement_recipe_states_update'):
            with sample.store._Tx(sample.store) as conn:
                conn.execute('DROP TRIGGER ' + cause)
            for validate in (sample.service._connection, operations.assert_installed):
                with (
                    closing(sample.store._conn()) as conn,
                    self.assertRaises(
                        (improvement_store_mod.ConflictError, improvement_store_mod.SchemaError)
                    ),
                ):
                    validate(conn)
            if cause == 'improvement_composer_permission':
                import improvement_compose_schema as compose

                statement = next(
                    statement
                    for statement in compose.statements()
                    if statement.startswith('CREATE TRIGGER ' + cause + ' ')
                )
                with sample.store._Tx(sample.store) as conn:
                    conn.execute(statement)


if __name__ == '__main__':
    unittest.main()
