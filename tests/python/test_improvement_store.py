"""The M0 improvement history is append-only and lives in the real shared SQLite store;
no engine is involved.

Other test files borrow ImprovementStoreTests.setUp (it must only set attributes: root,
rs, blobs, store, owner, other) and read the module names TEST_ROOT and RS.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

TEST_ROOT = Path(tempfile.mkdtemp(prefix='imp-store-'))
# resonance_store reads these at import, so they go first.
for env_name, folder in (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
):
    os.environ[env_name] = str(TEST_ROOT / folder)

import resonance_store as RS  # noqa: E402

if importlib.util.find_spec('improvement_store'):
    import improvement_store as IM
    from improvement_blobs import RevisionBlobs
else:
    IM = None

SKILL_BYTES = b'---\nname: Report\n---\nKeep owner rules.\r\n'
SKILL_REF = 'skills/report/SKILL.md'
WRITE_LEFTOVERS = '.write-*'


class ImprovementStoreTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IM, 'The immutable improvement foundation is not implemented')
        self.root = Path(tempfile.mkdtemp(prefix='case-', dir=TEST_ROOT))
        self.owner = RS.Principal('owner', 'owner', 'brain-a')
        self.other = RS.Principal('owner', 'owner', 'brain-b')
        self.rs = RS.GoalStore(self.root / 'resonance.sqlite3')
        self.blobs = RevisionBlobs(self.root / 'assets')
        self.store = IM.ImprovementStore(self.rs, self.blobs)

    def source(self, content=SKILL_BYTES, identity='inode-1'):
        """A skill snapshot whose hashes match content, returned with the content itself."""
        digest = hashlib.sha256(content).hexdigest()
        snapshot = IM.SourceSnapshot(
            'skill', SKILL_REF, digest, digest, True, 'user_protected', identity
        )
        return snapshot, content

    def capture(self, key='capture-0001', **kwargs):
        snapshot, content = self.source(**kwargs)
        return self.store.capture(self.owner, snapshot, content, event_key=key)

    def capture_bytes(self, content, key, generation=None, store=None):
        snapshot, raw = self.source(content)
        return (store or self.store).capture(
            self.owner, snapshot, raw, event_key=key, expected_generation=generation
        )

    def stored_files(self):
        return list((self.root / 'assets').rglob('*.enc'))

    def original_bytes_of(self, revision_id):
        return self.store.read_revision(self.owner, revision_id)

    def test_reading_defaults_creates_no_schema_and_no_blob_folder(self):
        self.assertEqual(self.store.get_policy(self.owner), {'mode': 'suggest', 'version': 0})
        self.assertEqual(self.store.targets(self.owner), [])
        self.assertFalse((self.root / 'assets').exists())
        table_lookup = "SELECT name FROM sqlite_master WHERE name='improvement_targets'"
        with self.rs._conn() as db:
            self.assertIsNone(db.execute(table_lookup).fetchone())

    def test_read_only_opener_never_creates_or_writes_a_database(self):
        absent = self.root / 'missing.sqlite3'
        self.assertIsNone(IM.read_existing(absent, self.blobs))
        self.assertFalse(absent.exists())
        database = self.root / 'resonance.sqlite3'
        self.assertIsNone(IM.read_existing(database, self.blobs))
        captured = self.capture()
        reader = IM.read_existing(database, self.blobs)
        self.assertEqual(reader.read_revision(self.owner, captured['revision_id']), SKILL_BYTES)
        with reader.store._conn() as db, self.assertRaises(sqlite3.OperationalError):
            db.execute('CREATE TABLE forbidden_write(value TEXT)')

    def test_capture_keeps_exact_bytes_and_a_replay_returns_the_same_record(self):
        captured = self.capture()
        self.assertEqual(captured, self.capture())
        self.assertEqual(captured['revision_id'], self.capture('capture-0002')['revision_id'])
        self.assertEqual(len(self.store.revisions(self.owner, captured['target_id'])), 1)
        self.assertEqual(self.original_bytes_of(captured['revision_id']), SKILL_BYTES)
        self.assertEqual(captured['generation'], 1)
        for blob_file in self.stored_files():
            stored_text = blob_file.read_text()
            self.assertTrue(stored_text.startswith('enc:'))
            self.assertNotIn('Keep owner rules', stored_text)

    def test_reusing_an_event_key_with_new_content_is_a_conflict(self):
        self.capture()
        with self.assertRaises(IM.ConflictError):
            self.capture_bytes(b'Changed content', 'capture-0001', generation=1)
        self.assertEqual(len(self.store.events(self.owner)), 1)

    def test_new_bytes_need_the_current_generation_and_old_revisions_stay(self):
        captured = self.capture()
        newer = b'Different bytes, same source incarnation'
        with self.assertRaises(IM.ConflictError):
            self.capture_bytes(newer, 'refresh-0001')
        refreshed = self.capture_bytes(newer, 'refresh-0002', generation=1)
        self.assertEqual(refreshed['target_id'], captured['target_id'])
        self.assertEqual(refreshed['generation'], 2)
        self.assertNotEqual(refreshed['revision_id'], captured['revision_id'])
        self.assertEqual(len(self.store.revisions(self.owner, captured['target_id'])), 2)
        self.assertEqual(self.original_bytes_of(captured['revision_id']), SKILL_BYTES)

    def test_other_brains_and_agents_can_neither_read_nor_change_assets(self):
        captured = self.capture()
        self.assertEqual(self.store.targets(self.other), [])
        outsiders = (self.other, RS.Principal('agent', 'pretend-owner', 'brain-a'))
        for outsider in outsiders:
            with self.assertRaises(PermissionError):
                self.store.read_revision(outsider, captured['revision_id'])
            with self.assertRaises(PermissionError):
                self.store.retire(
                    outsider, captured['target_id'], expected_generation=1, event_key='retire-other'
                )
        with self.assertRaises(PermissionError):
            self.store.create_bundle(
                self.other, [captured['revision_id']], event_key='bundle-other'
            )

    def test_a_retired_target_is_never_reused_by_a_later_capture(self):
        captured = self.capture()

        def retire_once():
            return self.store.retire(
                self.owner, captured['target_id'], expected_generation=1, event_key='retire-0001'
            )

        retired = retire_once()
        self.assertEqual(retired['status'], 'retired')
        self.assertEqual(retired, retire_once())
        recreated = self.capture('capture-new', identity='inode-2')
        self.assertNotEqual(recreated['target_id'], captured['target_id'])
        self.assertEqual(self.original_bytes_of(captured['revision_id']), SKILL_BYTES)

    def test_a_replaced_file_starts_a_new_target(self):
        captured = self.capture()
        snapshot, raw = self.source(identity='replacement-inode')
        replacement = self.store.capture(
            self.owner, snapshot, raw, event_key='replace-0001', expected_generation=1
        )
        self.assertNotEqual(captured['target_id'], replacement['target_id'])
        self.assertEqual(len(self.store.targets(self.owner)), 1)

    def test_revision_and_bundle_rows_cannot_be_updated(self):
        captured = self.capture()
        revision_ids = [captured['revision_id']]
        bundle = self.store.create_bundle(self.owner, revision_ids, event_key='bundle-0001')
        self.assertEqual(
            bundle, self.store.create_bundle(self.owner, revision_ids, event_key='bundle-0001')
        )
        forbidden_updates = (
            ('improvement_revisions', 'content_hash', captured['revision_id']),
            ('improvement_bundles', 'manifest_hash', bundle['bundle_id']),
        )
        with self.rs._Tx(self.rs) as tx:
            for table, column, row_id in forbidden_updates:
                with self.assertRaises(sqlite3.IntegrityError):
                    tx.execute(f'UPDATE {table} SET {column}=? WHERE id=?', ('bad', row_id))

    def test_policy_off_stops_capture_and_no_mode_grants_execution(self):
        def switch_off():
            return self.store.set_policy(
                self.owner, 'off', expected_version=0, event_key='policy-0001'
            )

        policy = switch_off()
        self.assertEqual(policy, {'mode': 'off', 'version': 1})
        self.assertEqual(policy, switch_off())
        with self.assertRaises(PermissionError):
            self.capture()
        with self.assertRaises(ValueError):
            self.store.set_policy(
                self.owner, 'auto_scoped', expected_version=1, event_key='policy-0002'
            )
        with self.assertRaises(IM.ConflictError):
            self.store.set_policy(
                self.owner, 'suggest', expected_version=0, event_key='policy-0003'
            )
        self.assertFalse((self.root / 'assets').exists())

    def test_two_parallel_refreshes_produce_one_winner(self):
        captured = self.capture()
        both_ready = threading.Barrier(2)

        def refresh(number):
            separate_store = IM.ImprovementStore(self.rs, self.blobs)
            snapshot, raw = self.source(f'change-{number}'.encode())
            both_ready.wait()
            try:
                return separate_store.capture(
                    self.owner, snapshot, raw, event_key=f'race-000{number}', expected_generation=1
                )
            except IM.ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(refresh, (1, 2)))
        self.assertEqual(sum(outcome is not None for outcome in outcomes), 1)
        self.assertEqual(len(self.store.revisions(self.owner, captured['target_id'])), 2)

    def test_damaged_or_missing_blob_is_never_returned(self):
        captured = self.capture()
        blob_file = self.stored_files()[0]
        blob_file.write_text('enc:corrupted', encoding='utf-8')
        with self.assertRaises(IM.AssetUnavailable):
            self.original_bytes_of(captured['revision_id'])
        blob_file.unlink()
        with self.assertRaises(IM.AssetUnavailable):
            self.original_bytes_of(captured['revision_id'])

    def test_sharing_conflict_on_publish_accepts_a_verified_competitor(self):
        content = b'Same authorized content from concurrent publishers.\r\n'
        digest = hashlib.sha256(content).hexdigest()
        final_path = self.blobs._path(self.owner.brain_id, digest)
        competitor_bytes = []

        def competitor_wins(temporary, destination):
            self.assertEqual(Path(destination), final_path)
            sealed = Path(temporary).read_bytes()
            final_path.write_bytes(sealed)
            competitor_bytes.append(sealed)
            raise PermissionError('Synthetic Windows sharing conflict at atomic replace')

        with patch('improvement_blobs.os.replace', side_effect=competitor_wins):
            self.assertEqual(self.blobs.write(self.owner.brain_id, content), digest)
        self.assertEqual(self.blobs.read(self.owner.brain_id, digest), content)
        self.assertEqual(final_path.read_bytes(), competitor_bytes[0])
        self.assertEqual(list(final_path.parent.glob(WRITE_LEFTOVERS)), [])

    def test_sharing_conflict_never_accepts_or_overwrites_a_corrupt_competitor(self):
        content = b'Corrupt competitor must remain unavailable.'
        final_path = self.blobs._path(self.owner.brain_id, hashlib.sha256(content).hexdigest())
        corrupt = b'enc:corrupt-competing-history'

        def corrupt_competitor_wins(temporary, destination):
            final_path.write_bytes(corrupt)
            raise PermissionError('Synthetic Windows sharing conflict')

        with (
            patch('improvement_blobs.os.replace', side_effect=corrupt_competitor_wins),
            self.assertRaises(IM.AssetUnavailable),
        ):
            self.blobs.write(self.owner.brain_id, content)
        self.assertEqual(final_path.read_bytes(), corrupt)
        self.assertEqual(list(final_path.parent.glob(WRITE_LEFTOVERS)), [])

    def test_permission_denied_with_no_competitor_is_still_an_error(self):
        content = b'No existing content means permission denial is not success.'
        final_path = self.blobs._path(self.owner.brain_id, hashlib.sha256(content).hexdigest())
        denied = PermissionError('Synthetic denial')
        with (
            patch('improvement_blobs.os.replace', side_effect=denied),
            self.assertRaises(PermissionError),
        ):
            self.blobs.write(self.owner.brain_id, content)
        self.assertFalse(final_path.exists())
        self.assertEqual(list(final_path.parent.glob(WRITE_LEFTOVERS)), [])

    def test_empty_revision_still_fails_when_its_blob_is_damaged(self):
        captured = self.capture(content=b'')
        self.assertEqual(self.original_bytes_of(captured['revision_id']), b'')
        self.stored_files()[0].write_text('enc:corrupted', encoding='ascii')
        with self.assertRaises(IM.AssetUnavailable):
            self.original_bytes_of(captured['revision_id'])

    def test_migration_can_repeat_and_refuses_a_newer_schema(self):
        self.capture()
        for _ in range(2):
            IM.ensure(self.rs)
        self.assertEqual(len(self.store.events(self.owner)), 1)
        with self.rs._Tx(self.rs) as tx:
            tx.execute('UPDATE improvement_schema SET version=999 WHERE id=1')
        with self.assertRaises(IM.SchemaError):
            IM.ensure(self.rs)

    def test_two_first_migrations_take_only_one_backup(self):
        both_ready = threading.Barrier(2)
        backup_calls = []
        real_backup = self.rs._backup_before

        def slow_backup(*args):
            backup_calls.append(args)
            time.sleep(0.1)
            return real_backup(*args)

        def migrate(_worker):
            both_ready.wait()
            try:
                IM.ensure(self.rs)
            except Exception as error:
                return type(error).__name__
            return None

        with (
            patch.object(self.rs, '_backup_before', side_effect=slow_backup),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            errors = list(workers.map(migrate, (1, 2)))
        self.assertEqual(errors, [None, None])
        self.assertEqual(len(backup_calls), 1)
        self.assertEqual(self.store.targets(self.owner), [])

    def test_bytes_that_do_not_match_the_digest_write_nothing(self):
        snapshot, raw = self.source()
        with self.assertRaises(ValueError):
            self.store.capture(self.owner, snapshot, raw + b'tampered', event_key='tamper-0001')
        self.assertEqual(self.store.targets(self.owner), [])

    def test_a_failing_migration_step_rolls_back_every_new_table(self):
        broken_schema = (*IM._SCHEMA, 'INVALID MIGRATION STATEMENT')
        with (
            patch.object(IM, '_SCHEMA', broken_schema),
            self.assertRaises(sqlite3.OperationalError),
        ):
            IM.ensure(self.rs)
        table_lookup = "SELECT name FROM sqlite_master WHERE name LIKE 'improvement_%'"
        with self.rs._conn() as db:
            self.assertEqual(db.execute(table_lookup).fetchall(), [])
        IM.ensure(self.rs)
        self.assertEqual(self.store.targets(self.owner), [])

    def test_an_encryption_failure_leaves_no_partial_metadata(self):
        plaintext_blobs = RevisionBlobs(
            self.root / 'failed-assets', encrypt=lambda value: 'plain:' + value
        )
        leaky_store = IM.ImprovementStore(self.rs, plaintext_blobs)
        with self.assertRaises(IM.AssetUnavailable):
            self.capture_bytes(SKILL_BYTES, 'encrypt-failure', store=leaky_store)
        self.assertEqual(leaky_store.targets(self.owner), [])
        self.assertEqual(leaky_store.events(self.owner), [])

    def test_reverting_to_earlier_bytes_points_back_at_the_earlier_revision(self):
        captured = self.capture()
        self.capture_bytes(b'Second version', 'second-version', generation=1)
        restored = self.capture_bytes(SKILL_BYTES, 'restore-source', generation=2)
        self.assertEqual(restored['revision_id'], captured['revision_id'])
        self.assertEqual(
            self.store.targets(self.owner)[0].get('current_revision_id'), captured['revision_id']
        )
        self.assertEqual(self.store.targets(self.owner)[0]['generation'], 3)

    def test_kind_must_agree_with_the_file_location(self):
        snapshot, raw = self.source()
        mislabelled = IM.SourceSnapshot(
            'agent',
            snapshot.canonical_ref,
            snapshot.source_hash,
            snapshot.protected_hash,
            True,
            snapshot.ownership,
            snapshot.identity,
        )
        with self.assertRaises(ValueError):
            self.store.capture(self.owner, mislabelled, raw, event_key='wrong-source-kind')

    def test_after_a_revert_the_next_revision_has_the_reverted_parent(self):
        captured = self.capture()
        self.capture_bytes(b'Version B', 'parent-second', generation=1)
        self.capture_bytes(SKILL_BYTES, 'parent-restore', generation=2)
        latest = self.capture_bytes(b'Version C', 'parent-third', generation=3)
        by_id = {row['id']: row for row in self.store.revisions(self.owner, captured['target_id'])}
        self.assertEqual(by_id[latest['revision_id']]['parent_id'], captured['revision_id'])

    def test_policy_off_blocks_new_bundles_yet_replays_old_ones(self):
        revision_ids = [self.capture()['revision_id']]
        earlier = self.store.create_bundle(
            self.owner, revision_ids, event_key='bundle-before-disabled'
        )
        self.store.set_policy(
            self.owner, 'off', expected_version=0, event_key='disable-before-bundle'
        )
        events_before = self.store.events(self.owner)
        replayed = self.store.create_bundle(
            self.owner, revision_ids, event_key='bundle-before-disabled'
        )
        self.assertEqual(replayed, earlier)
        with self.assertRaisesRegex(PermissionError, 'improvement_disabled'):
            self.store.create_bundle(
                self.owner, revision_ids, event_key='new-bundle-while-disabled'
            )
        self.assertEqual(self.store.events(self.owner), events_before)


if __name__ == '__main__':
    unittest.main()
