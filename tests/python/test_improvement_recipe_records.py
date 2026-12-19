"""Control cases of the cold record owner on real encrypted archive records and SQL CAS."""

from _paths import ROOT, SERVER  # noqa: F401
import importlib.util
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import improvement_store as improvement_store_mod
from resonance_store import GoalStore
import test_improvement_recipe_archive as fixture_module


class RecipeRecordTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_recipe_records'),
            'Actual cold RecipeRecords is absent',
        )
        self.f = fixture_module.RecipeArchiveTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.owner, self.assets = self.f.owner, self.f.assets
        from improvement_recipe_records import RecipeRecords

        self.records = RecipeRecords(self.assets)
        self.saved = self.f.capture()

    def test_read_present_metadata_off_without_migrate_host_body_or_native(self):
        self.assets.set_policy(self.owner, 'off', expected_version=0, event_key='cold-record-off')
        from improvement_recipe_records import RecipeRecords

        with (
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('No body decryption')
            ),
            patch.object(
                improvement_store_mod, 'ensure', side_effect=AssertionError('No migration')
            ),
            patch.object(
                GoalStore, '__init__', side_effect=AssertionError('No writable initialization')
            ),
        ):
            consumer = RecipeRecords(
                improvement_store_mod.read_existing(self.f.store.path, self.assets.blobs)
            )
            entry = consumer.get(self.owner, self.saved['recipe_id'])
            self.assertEqual(entry['record_status'], 'active')
            self.assertEqual(entry['authority_status'], 'not_checked')
            self.assertIsNone(entry['unavailability_reason'])
            self.assertNotIn('procedure', entry)
            self.assertEqual(consumer.list(self.owner), {'items': [entry], 'next_cursor': None})

    def test_exact_nine_fresh_metadata_and_owner_withdrawal_remain_supported_after_off(self):
        import improvement_recipe_schema as nine
        from improvement_recipe_records import RecipeRecords

        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='historical-nine-off'
        )
        # Put back only the historical trigger; archive, event and ciphertext
        # bytes remain as they were and no view refs are reclassified.
        with self.f.store._Tx(self.f.store) as conn:
            conn.execute('DROP TRIGGER improvement_recipe_trial_scope')
            conn.execute(
                next(
                    statement
                    for statement in nine.statements()
                    if statement.startswith('CREATE TRIGGER improvement_recipe_trial_scope ')
                )
            )
            conn.execute('UPDATE improvement_schema SET version=9')
            nine.assert_installed(conn)
        earlier = self.f.rows('improvement_recipes')
        with (
            patch.object(
                self.assets.blobs,
                'read',
                side_effect=AssertionError('Historical cold path cannot decrypt'),
            ),
            patch.object(
                improvement_store_mod,
                'ensure',
                side_effect=AssertionError('Historical cold path cannot migrate'),
            ),
            patch.object(
                self.f.host,
                '_snapshot_observe',
                side_effect=AssertionError('Historical cold path cannot refresh'),
            ),
        ):
            consumer = RecipeRecords(
                improvement_store_mod.read_existing(self.f.store.path, self.assets.blobs)
            )
            entry = consumer.get(self.owner, self.saved['recipe_id'])
            self.assertEqual(consumer.list(self.owner), {'items': [entry], 'next_cursor': None})
            self.assertEqual(entry['authority_status'], 'not_checked')
            outcome = self.records.revoke(
                self.owner,
                self.saved['recipe_id'],
                expected_generation=1,
                event_key='historical-nine-owner-revoke',
            )
            self.assertEqual(outcome['status'], 'revoked')
        self.assertEqual(improvement_store_mod._schema_version(self.f.store), 9)
        self.assertEqual(self.f.rows('improvement_recipes'), earlier)

    def test_revoke_cas_rerun_and_alien_identity_are_fresh(self):
        opts = {'expected_generation': 1, 'event_key': 'cold-owner-revoke'}
        with patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Cold control cannot decrypt')
        ):
            outcome = self.records.revoke(self.owner, self.saved['recipe_id'], **opts)
            self.assertEqual(outcome['status'], 'revoked')
            self.assertEqual(
                self.records.revoke(self.owner, self.saved['recipe_id'], **opts), outcome
            )
            entry = self.records.get(self.owner, self.saved['recipe_id'])
            self.assertEqual(entry['unavailability_reason'], 'revoked')
            self.assertEqual(self.f.capture(), self.saved)
            self.assertEqual(
                self.records.get(self.owner, self.saved['recipe_id'])['record_status'], 'revoked'
            )
            with self.assertRaises(improvement_store_mod.ConflictError):
                self.records.revoke(
                    self.owner,
                    self.saved['recipe_id'],
                    expected_generation=1,
                    event_key='cold-new-stale-revoke',
                )
            with self.assertRaises(PermissionError):
                self.records.get(self.f.source.other, self.saved['recipe_id'])
            self.assertEqual(
                self.records.list(self.f.source.other), {'items': [], 'next_cursor': None}
            )

    def test_source_withdrawal_and_elapsed_lapse_are_offline_without_sweep(self):
        expires = self.records.get(self.owner, self.saved['recipe_id'])['expires_at']
        with patch('improvement_recipe_records.time.time', return_value=expires + 1):
            self.assertEqual(
                self.records.get(self.owner, self.saved['recipe_id'])['unavailability_reason'],
                'expired',
            )
        self.f.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='cold-revoke-source',
        )
        self.assertEqual(
            self.records.get(self.owner, self.saved['recipe_id'])['source_grant_status'], 'revoked'
        )
        self.assertEqual(
            self.records.get(self.owner, self.saved['recipe_id'])['unavailability_reason'],
            'source_revoked',
        )

    def test_cursor_supersession_and_past_event_rerun(self):
        next_one = self.f.capture(
            key='archive-second-record', decision={**self.f.decision, 'cue': 'Second cue'}
        )
        entries = sorted([self.saved['recipe_id'], next_one['recipe_id']])
        first_page = self.records.list(self.owner, limit=1)
        self.assertEqual(first_page['items'][0]['recipe_id'], entries[0])
        self.assertEqual(first_page['next_cursor'], entries[0])
        last = self.records.list(self.owner, cursor=entries[0], limit=1)
        self.assertEqual(last['items'][0]['recipe_id'], entries[1])
        self.assertIsNone(last['next_cursor'])
        opts = {'expected_generation': 1, 'event_key': 'cold-owner-supersede'}
        with patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Cold transition cannot decrypt')
        ):
            outcome = self.records.supersede(
                self.owner, self.saved['recipe_id'], next_one['recipe_id'], **opts
            )
            self.records.revoke(
                self.owner,
                next_one['recipe_id'],
                expected_generation=1,
                event_key='cold-revoke-successor',
            )
            self.assertEqual(
                self.records.supersede(
                    self.owner, self.saved['recipe_id'], next_one['recipe_id'], **opts
                ),
                outcome,
            )
        self.assertEqual(
            self.records.get(self.owner, self.saved['recipe_id'])['record_status'], 'superseded'
        )

    def test_expired_successor_may_not_replace_active_record(self):
        next_one = self.f.capture(
            key='short-record',
            decision={**self.f.decision, 'cue': 'Short cue', 'expires_at': time.time() + 100},
        )
        with (
            patch('improvement_recipe_records.time.time', return_value=time.time() + 200),
            self.assertRaises(PermissionError),
        ):
            self.records.supersede(
                self.owner,
                self.saved['recipe_id'],
                next_one['recipe_id'],
                expected_generation=1,
                event_key='expired-successor-refusal',
            )

    def test_parallel_generation_cas_has_one_new_action(self):
        gate = threading.Barrier(2)

        def revoke(number):
            gate.wait(timeout=10)
            try:
                return self.records.revoke(
                    self.owner,
                    self.saved['recipe_id'],
                    expected_generation=1,
                    event_key='cold-concurrent-revoke-' + str(number),
                )
            except improvement_store_mod.ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as collection:
            outcomes = list(collection.map(revoke, range(2)))
        self.assertEqual(sum(entry is not None for entry in outcomes), 1)
        self.assertEqual(self.records.get(self.owner, self.saved['recipe_id'])['generation'], 2)

    def test_metadata_remains_past_after_new_normal_target_revision(self):
        from improvement_assets import capture_source

        previous = self.records.get(self.owner, self.saved['recipe_id'])
        self.f.source.skill.write_bytes(
            self.f.source.skill.read_bytes() + b'New canonical body revision.\n'
        )
        origin, unparsed = capture_source(
            self.f.source.brain, 'skill', 'report', pack_state_dir=self.f.source.root / 'packs'
        )
        self.assets.capture(
            self.owner,
            origin,
            unparsed,
            expected_generation=1,
            event_key='canonical-revision-after-archive',
        )
        with patch.object(
            self.assets.blobs,
            'read',
            side_effect=AssertionError('Historical metadata cannot decrypt'),
        ):
            self.assertEqual(self.records.get(self.owner, self.saved['recipe_id']), previous)

    def test_absent_state_is_source_offline_and_list_shape_is_closed(self):
        db_row = self.f.rows('improvement_recipes')[0]
        db_row.update(id='ir_missing_state', manifest_hash='f' * 64, manifest_blob_hash='f' * 64)
        with self.f.store._Tx(self.f.store) as conn:
            conn.execute(
                'INSERT INTO improvement_recipes('
                + ','.join(db_row)
                + ') VALUES('
                + ','.join('?' for _ in db_row)
                + ')',
                list(db_row.values()),
            )
        entry = self.records.get(self.owner, db_row['id'])
        self.assertEqual(entry['source_grant_status'], 'unavailable')
        self.assertEqual(entry['unavailability_reason'], 'source_revoked')
        self.assertEqual(
            set(entry),
            {
                'recipe_id',
                'manifest_hash',
                'experiment_id',
                'context_id',
                'target_id',
                'base_revision_id',
                'candidate_id',
                'comparison_report_id',
                'scope_hash',
                'engine_config_hash',
                'owner_rule_hash',
                'target_protected_hash',
                'language',
                'verdict',
                'checked_at',
                'expires_at',
                'created_at',
                'record_status',
                'generation',
                'reason',
                'successor_id',
                'source_grant_status',
                'unavailability_reason',
                'authority_status',
                'business_proof',
            },
        )
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.records.revoke(
                self.owner, db_row['id'], expected_generation=1, event_key='cold-deny-missing-state'
            )
        for invalid in (0, 101, True):
            with self.assertRaises(ValueError):
                self.records.list(self.owner, limit=invalid)

    def test_absent_source_grant_never_reports_active_even_without_sweep(self):
        with self.f.store._Tx(self.f.store) as conn:
            conn.execute(
                'DELETE FROM improvement_trial_context_grants WHERE brain_id=?',
                (self.owner.brain_id,),
            )
        entry = self.records.get(self.owner, self.saved['recipe_id'])
        self.assertEqual(entry['record_status'], 'unavailable')
        self.assertEqual(entry['source_grant_status'], 'unavailable')
        self.assertEqual(entry['unavailability_reason'], 'source_revoked')

    def test_absent_source_grant_does_not_block_actual_owner_state_withdrawal(self):
        with self.f.store._Tx(self.f.store) as conn:
            conn.execute(
                'DELETE FROM improvement_trial_context_grants WHERE brain_id=?',
                (self.owner.brain_id,),
            )
        with patch.object(
            self.assets.blobs,
            'read',
            side_effect=AssertionError('Revocation cannot decrypt source/body'),
        ):
            opts = {'expected_generation': 1, 'event_key': 'cold-revoke-missing-source-grant'}
            outcome = self.records.revoke(self.owner, self.saved['recipe_id'], **opts)
            self.assertEqual(outcome['status'], 'revoked')
            self.assertEqual(outcome['generation'], 2)
            self.assertEqual(
                self.records.revoke(self.owner, self.saved['recipe_id'], **opts), outcome
            )
        condition = self.f.rows('improvement_recipe_states')[0]
        self.assertEqual((condition['status'], condition['generation']), ('revoked', 2))


class PastRecipeRecordsTests(unittest.TestCase):
    def test_actual_official_eight_reader_is_empty_and_named_record_offline_without_migration(
        self,
    ):
        import test_improvement_recipe_schema as historical
        from improvement_blobs import RevisionBlobs
        from improvement_recipe_records import RecipeRecords
        from resonance_store import Principal

        historical.RecipeSchemaTests.setUpClass()
        with tempfile.TemporaryDirectory() as folder:
            base_dir = Path(folder)
            database = GoalStore(base_dir / 'resonance.sqlite3')
            historical.RecipeSchemaTests.old.ensure(database)
            self.assertEqual(improvement_store_mod._schema_version(database), 8)
            holder = Principal('owner', 'owner', str(base_dir / 'brain'))
            blobs = RevisionBlobs(base_dir / 'assets')
            with (
                patch.object(
                    improvement_store_mod,
                    'ensure',
                    side_effect=AssertionError('Cold records cannot migrate'),
                ),
                patch.object(
                    blobs, 'read', side_effect=AssertionError('Cold records cannot decrypt')
                ),
            ):
                consumer = RecipeRecords(improvement_store_mod.read_existing(database.path, blobs))
                self.assertEqual(consumer.list(holder), {'items': [], 'next_cursor': None})
                with self.assertRaises(PermissionError):
                    consumer.get(holder, 'ir_old_missing')
            self.assertEqual(improvement_store_mod._schema_version(database), 8)


if __name__ == '__main__':
    unittest.main()
