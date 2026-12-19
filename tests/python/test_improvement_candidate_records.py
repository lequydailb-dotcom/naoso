"""Candidate records on top of a real schema-3 store.

The upgrade must keep every M1 row it finds, and the metadata views over candidates must answer
without ever decrypting a private body.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import json
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
import improvement_case_schema as CASE_SCHEMA
import improvement_trial_schema as TRIAL_SCHEMA
import test_improvement_trial_host as fixtures

CandidateRecords = CANDIDATE_SCHEMA = None
if importlib.util.find_spec('improvement_candidate_records'):
    from improvement_candidate_records import CandidateRecords
    import improvement_candidate_schema as CANDIDATE_SCHEMA

SKILL_PATH = 'skills/report/SKILL.md'
EXPERIMENT = 'experiment-host'
SEEDED_CANDIDATE = 'isc-test-1'
SEEDED_AUTHORITY = 'ica-test-region'
# The three schema blocks that shipped before candidates, each with its write-once tables.
RELEASED_BLOCKS = (
    (
        IM._SCHEMA,
        (
            'improvement_revisions',
            'improvement_bundles',
            'improvement_bundle_assets',
            'improvement_events',
        ),
    ),
    (CASE_SCHEMA.SCHEMA, CASE_SCHEMA.IMMUTABLE),
    (TRIAL_SCHEMA.SCHEMA, TRIAL_SCHEMA.IMMUTABLE),
)
# Upgrade steps past version 3, in the order they must take their backups.
EXPECTED_BACKUPS = [
    ('improvement_compositions', '.pre-improvement-m2-compose.bak'),
    ('improvement_experiments', '.pre-improvement-m2-experiments.bak'),
    ('improvement_preparations', '.pre-improvement-m2-generated.bak'),
    ('improvement_effective_views', '.pre-improvement-m2-views.bak'),
]
CANDIDATE_COLUMNS = (
    'brain_id',
    'context_id',
    'experiment_id',
    'target_id',
    'base_revision_id',
    'base_hash',
    'base_generation',
    'ordinal',
    'content_hash',
    'byte_size',
    'patch_hash',
    'provenance_hash',
    'authority_id',
    'authority_generation',
    'semantic_status',
    'owner_event_key',
    'created_at',
)
WRITE_ONCE_STATEMENTS = (
    'UPDATE improvement_skill_candidates SET ordinal=2',
    'DELETE FROM improvement_skill_candidates',
    'UPDATE improvement_candidate_authorities SET start=1',
    'DELETE FROM improvement_candidate_authorities',
    'UPDATE improvement_candidate_authority_grants SET generation=99',
    'DELETE FROM improvement_candidate_authority_grants',
)
PRIVATE_FIELDS = ('replacement', 'provenance_json', 'body', 'private-answer', 'root', 'cli_path')
BAD_PAGE_ARGS = ({'limit': True}, {'limit': 0}, {'limit': 101}, {'cursor': '../path'})


def install_released_schema(store):
    """Stand-in for `IM.ensure` that lays down schema 3 only, never the newer upgrade path."""
    with store._Tx(store) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='improvement_schema'")
        if exists.fetchone():
            return
        for statements, write_once in RELEASED_BLOCKS:
            for statement in statements:
                db.execute(statement)
            IM._immutable_triggers(db, write_once)
        db.execute('INSERT INTO improvement_schema VALUES(1,3)')


def copy_candidate(new_id, *, only_seeded=True, **overrides):
    """SQL that clones the seeded candidate row under `new_id`, with some columns replaced."""
    picked = ','.join(overrides.get(column, column) for column in CANDIDATE_COLUMNS)
    sql = f"INSERT INTO improvement_skill_candidates SELECT '{new_id}',{picked} "
    sql += 'FROM improvement_skill_candidates'
    if only_seeded:
        sql += f" WHERE id='{SEEDED_CANDIDATE}'"
    return sql


def insert_row(db, table, row):
    columns = ','.join(row)
    marks = ','.join('?' * len(row))
    db.execute(f'INSERT INTO {table} ({columns}) VALUES({marks})', tuple(row.values()))


def no_decrypt(blobs, message):
    return patch.object(blobs, 'read', side_effect=AssertionError(message))


def read_one(db, sql):
    return db.execute(sql).fetchone()[0]


class CandidateRecordTests(unittest.TestCase):
    def setUp(self):
        # A real store with encrypted host bindings, case sets, a contract, the call ledger and
        # a reserved trial, all written by the schema-3 code.
        with patch.object(IM, 'ensure', side_effect=install_released_schema):
            self.h = fixtures.HostContextTests()
            self.h.setUp()
            self.context = self.h.create()
            self.f = self.h.f
            self.request = self.h.request(self.context)
            self.trial = self.f.trials.reserve(
                self.f.owner, self.request, event_key='legacy-reserved-trial'
            )
            self.qualification = self.f.cases.reserve_qualification(
                self.f.owner,
                self.request['case_set_id'],
                self.request['pins'],
                event_key='legacy-private-qualification',
            )
        self.rs = self.f.rs
        self.assets = self.f.assets
        self.owner = self.f.owner
        live_target = "SELECT * FROM improvement_targets WHERE brain_id=? AND status='live'"
        with closing(self.rs._conn()) as db:
            self.target = dict(db.execute(live_target, (self.owner.brain_id,)).fetchone())
        self.before = self.history()

    def records(self):
        self.assertIsNotNone(CandidateRecords, 'improvement_candidate_records is missing')
        return CandidateRecords(self.assets)

    def history(self):
        """Every row of every improvement table plus the call ledger, keyed by table."""
        listing = (
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND (name LIKE 'improvement_%' OR name='agent_calls') ORDER BY name"
        )
        snapshot = {}
        with closing(self.rs._conn()) as db:
            for (table,) in db.execute(listing).fetchall():
                if table == 'improvement_schema':
                    continue
                rows = db.execute('SELECT * FROM "' + table + '" ORDER BY rowid')
                snapshot[table] = [tuple(row) for row in rows]
        return snapshot

    def kept_history(self):
        """The current rows of only those tables that existed before the upgrade."""
        now = self.history()
        return {table: now[table] for table in self.before}

    def files(self):
        # SQLite's -wal and -shm side files appear and vanish with the last connection, on a
        # timing that varies by platform. They say nothing about migration, so they are left out.
        found = set()
        for path in self.f.root.rglob('*'):
            if path.is_file() and not path.name.endswith(('-wal', '-shm')):
                found.add(str(path.relative_to(self.f.root)))
        return found

    def assert_backup_holds_schema_three(self, path):
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(read_one(db, 'SELECT version FROM improvement_schema'), 3)
            self.assertEqual(
                read_one(db, 'SELECT id FROM improvement_trials'), self.trial['trial_id']
            )

    def test_cold_reads_on_schema_three_change_nothing(self):
        records = self.records()
        files_before = self.files()
        with no_decrypt(self.assets.blobs, 'a cold metadata read decrypted a blob'):
            self.assertEqual(records.list(self.owner, EXPERIMENT), [])
            with self.assertRaises(PermissionError):
                records.get(self.owner, 'candidate-absent')
            page = records.contexts(self.owner, SKILL_PATH)
            self.assertEqual([item['experiment_id'] for item in page['items']], [EXPERIMENT])
            self.assertEqual(page['items'][0]['grant_status'], 'active')
        self.assertEqual(IM._schema_version(self.rs), 3)
        self.assertEqual(self.history(), self.before)
        self.assertEqual(files_before, self.files())

    def test_upgrade_keeps_the_m1_trial_history_and_backs_it_up(self):
        IM.ensure(self.rs)
        self.assertEqual(
            IM._schema_version(self.rs), IM.SCHEMA_VERSION, 'upgrade stopped short of candidates'
        )
        self.assertEqual(self.kept_history(), self.before)
        trial = self.f.trials.get(self.owner, self.trial['trial_id'])
        self.assertEqual(trial['status'], 'reserved')
        self.assertEqual(self.h.host.get(self.owner, EXPERIMENT), self.context)
        backup = self.rs.path.with_name(self.rs.path.name + '.pre-improvement-m2-experiments.bak')
        self.assertTrue(backup.is_file(), 'no full backup of the schema-3 store was kept')
        self.assert_backup_holds_schema_three(backup)
        # Running again must neither reinstall triggers nor touch the backup.
        fingerprint = hashlib.sha256(backup.read_bytes()).hexdigest()
        IM.ensure(self.rs)
        self.assertEqual(hashlib.sha256(backup.read_bytes()).hexdigest(), fingerprint)

    def test_two_racing_upgrades_take_each_backup_once(self):
        both_ready = threading.Barrier(2)
        taken = []
        real_backup = self.rs._backup_before

        def logged_backup(*args):
            taken.append(args)
            return real_backup(*args)

        def upgrade(_worker):
            both_ready.wait()
            IM.ensure(self.rs)

        with (
            patch.object(self.rs, '_backup_before', side_effect=logged_backup),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            list(pool.map(upgrade, (1, 2)))
        self.assertEqual(taken, EXPECTED_BACKUPS)
        for _table, suffix in taken:
            self.assert_backup_holds_schema_three(
                self.rs.path.with_name(self.rs.path.name + suffix)
            )
        self.assertEqual(IM._schema_version(self.rs), IM.SCHEMA_VERSION)
        self.assertEqual(self.kept_history(), self.before)

    def test_a_broken_upgrade_leaves_schema_three_intact(self):
        self.assertIsNotNone(CANDIDATE_SCHEMA, 'improvement_candidate_schema is missing')
        broken = (*CANDIDATE_SCHEMA.SCHEMA, 'INVALID CANDIDATE MIGRATION')
        with patch.object(CANDIDATE_SCHEMA, 'SCHEMA', broken):
            with self.assertRaises(sqlite3.OperationalError):
                IM.ensure(self.rs)
        self.assertEqual(IM._schema_version(self.rs), 3)
        self.assertEqual(self.history(), self.before)
        IM.ensure(self.rs)
        self.assertEqual(IM._schema_version(self.rs), IM.SCHEMA_VERSION)

    def seed(self):
        """Write one authority, its grant and one candidate by plain SQL, so the table rules can
        be checked without going through owner staging."""
        IM.ensure(self.rs)
        records = self.records()
        target = self.target
        brain = self.owner.brain_id
        context_id = self.context['context_id']
        authority = {
            'id': SEEDED_AUTHORITY,
            'brain_id': brain,
            'context_id': context_id,
            'target_id': target['id'],
            'base_revision_id': target['current_revision_id'],
            'base_hash': target['source_hash'],
            'base_generation': target['generation'],
            'context_generation': 1,
            'kind': 'editable_region',
            'start': 0,
            'end': 1,
            'before_hash': target['source_hash'],
            'after_hash': None,
            'candidate_id': None,
            'source_authority_hash': 'd' * 64,
            'actor': self.owner.by,
            'created_at': 1.0,
        }
        candidate = {
            'id': SEEDED_CANDIDATE,
            'brain_id': brain,
            'context_id': context_id,
            'experiment_id': EXPERIMENT,
            'target_id': target['id'],
            'base_revision_id': target['current_revision_id'],
            'base_hash': target['source_hash'],
            'base_generation': target['generation'],
            'ordinal': 1,
            'content_hash': 'a' * 64,
            'byte_size': 10,
            'patch_hash': 'b' * 64,
            'provenance_hash': 'c' * 64,
            'authority_id': SEEDED_AUTHORITY,
            'authority_generation': 1,
            'semantic_status': 'unreviewed',
            'owner_event_key': 'seed-candidate-event',
            'created_at': 1.0,
        }
        with self.rs._Tx(self.rs) as db:
            insert_row(db, 'improvement_candidate_authorities', authority)
            db.execute(
                "INSERT INTO improvement_candidate_authority_grants VALUES(?,?,1,'active',NULL)",
                (SEEDED_AUTHORITY, brain),
            )
            insert_row(db, 'improvement_skill_candidates', candidate)
            self.assets._event(
                db,
                self.owner,
                'seed-candidate-event',
                'skill_candidate_stage',
                {},
                {'candidate_id': SEEDED_CANDIDATE},
            )
        return records

    def test_other_brains_see_nothing_and_revoke_is_exact(self):
        records = self.seed()

        def revoke(key):
            return records.revoke_authority(
                self.owner, SEEDED_AUTHORITY, expected_generation=1, event_key=key
            )

        with no_decrypt(self.assets.blobs, 'a metadata read touched a private blob'):
            metadata = records.get(self.owner, SEEDED_CANDIDATE)
            self.assertEqual(metadata['semantic_status'], 'unreviewed')
            self.assertEqual(metadata['edit_authority']['status'], 'active')
            self.assertEqual(len(records.list(self.owner, EXPERIMENT)), 1)
            with self.assertRaises(PermissionError):
                records.get(self.f.other, SEEDED_CANDIDATE)
            self.assertEqual(records.list(self.f.other, EXPERIMENT), [])
            revoked = revoke('revoke-edit-region')
            self.assertEqual(revoked['status'], 'revoked')
            self.assertEqual(revoked['generation'], 2)
            after = records.get(self.owner, SEEDED_CANDIDATE)
            self.assertEqual(after['edit_authority']['status'], 'revoked')
            # Same event key: the first result again. New key on the old generation: conflict.
            self.assertEqual(revoke('revoke-edit-region'), revoked)
            with self.assertRaises(IM.ConflictError):
                revoke('revoke-stale-region')
        shown = json.dumps(metadata)
        for field in PRIVATE_FIELDS:
            self.assertNotIn(field, shown)
        self.assertEqual(self.h.host.get(self.owner, EXPERIMENT)['grant_status'], 'active')

    def test_candidate_and_authority_rows_are_write_once(self):
        self.seed()
        regrant = (
            "UPDATE improvement_candidate_authority_grants SET brain_id='brain-b',status='revoked',"
            'generation=2,revoked_at=2'
        )
        with self.rs._Tx(self.rs) as db:
            for statement in WRITE_ONCE_STATEMENTS:
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(statement)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(copy_candidate('isc-duplicate', only_seeded=False))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(regrant)

    def test_context_pages_are_scoped_bounded_and_never_decrypt(self):
        records = self.records()
        with no_decrypt(self.assets.blobs, 'a context listing decrypted a binding'):
            self.assertEqual(records.contexts(self.f.other, SKILL_PATH)['items'], [])
            self.assertEqual(records.contexts(self.owner, 'skills/other/SKILL.md')['items'], [])
            page = records.contexts(self.owner, SKILL_PATH, limit=1)
            self.assertEqual(len(page['items']), 1)
            self.assertNotIn('baseline_context', page['items'][0])
            for bad in BAD_PAGE_ARGS:
                with self.subTest(changes=bad), self.assertRaises(ValueError):
                    records.contexts(self.owner, SKILL_PATH, **bad)
        with self.assertRaises(ValueError):
            records.contexts(self.owner, 'agents/report.md')

    def test_objectives_come_only_from_an_existing_case_set_link(self):
        records = self.records()
        second = self.h.host.create(
            self.owner,
            'experiment-another',
            self.h.capture['surface'],
            self.h.target_ids,
            source_refs=list(self.h.fixture_content),
            event_key='create-second-context',
        )
        with self.rs._Tx(self.rs) as db:
            contract = db.execute(
                'SELECT * FROM improvement_contracts WHERE brain_id=?', (self.owner.brain_id,)
            ).fetchone()
            link = {
                'context_id': self.context['context_id'],
                'experiment_id': EXPERIMENT,
                'contract_id': contract['id'],
                'contract_hash': contract['manifest_hash'],
                'case_set_id': self.request['case_set_id'],
                'manifest_hash': self.request['pins']['case_set_hash'],
                'counts': {'tuning': 1, 'qualification': 1, 'regression': 1},
                'grant_hash': self.context['grant_hash'],
            }
            self.assets._event(
                db, self.owner, 'link-public-objective', 'owner_trial_case_set', {}, link
            )
        objective = json.loads(contract['contract_json'])['objective']
        with no_decrypt(self.assets.blobs, 'a listing read a private source or answer'):
            first = records.contexts(self.owner, SKILL_PATH, limit=1)
            rest = records.contexts(self.owner, SKILL_PATH, limit=1, cursor=first['next_cursor'])
            self.assertIsNotNone(first['next_cursor'])
            self.assertIsNone(rest['next_cursor'])
            by_context = {row['context_id']: row for row in first['items'] + rest['items']}
            self.assertEqual(set(by_context), {self.context['context_id'], second['context_id']})
            self.assertEqual(
                by_context[self.context['context_id']]['objectives'],
                [{'contract_id': contract['id'], 'objective': objective}],
            )
            self.assertEqual(by_context[second['context_id']]['objectives'], [])

    def test_a_newer_unknown_schema_is_refused_untouched(self):
        with self.rs._Tx(self.rs) as db:
            db.execute('UPDATE improvement_schema SET version=999')
        hands_off = AssertionError('an unknown schema version was backed up')
        with patch.object(self.rs, '_backup_before', side_effect=hands_off):
            with self.assertRaisesRegex(IM.SchemaError, 'unsupported_improvement_schema'):
                IM.ensure(self.rs)
            with self.assertRaises(IM.SchemaError):
                self.records().list(self.owner, EXPERIMENT)
        with closing(self.rs._conn()) as db:
            self.assertEqual(read_one(db, 'SELECT version FROM improvement_schema'), 999)

    def test_a_revoked_context_takes_no_new_candidate(self):
        records = self.seed()
        self.h.host.revoke(
            self.owner,
            EXPERIMENT,
            expected_generation=1,
            event_key='revoke-context-before-candidate',
        )
        # The old row stays as history, but the database itself blocks a new one under the grant.
        stored = records.get(self.owner, SEEDED_CANDIDATE)
        self.assertEqual(stored['context_grant']['status'], 'revoked')
        unlinked = {'ordinal': '2', 'authority_id': 'NULL', 'authority_generation': 'NULL'}
        with self.rs._Tx(self.rs) as db, self.assertRaises(sqlite3.IntegrityError):
            db.execute(copy_candidate('isc-revoked', **unlinked))

    def test_two_ordinal_slots_take_two_candidates_but_not_three(self):
        self.seed()
        unlinked = {'authority_id': 'NULL', 'authority_generation': 'NULL'}
        with self.rs._Tx(self.rs) as db:
            db.execute(copy_candidate('isc-test-2', only_seeded=False, ordinal='2', **unlinked))
            self.assertEqual(read_one(db, 'SELECT COUNT(*) FROM improvement_skill_candidates'), 2)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(copy_candidate('isc-third', ordinal='3', **unlinked))

    def test_refused_revoke_and_orphan_candidate_write_nothing(self):
        records = self.seed()
        before = self.history()
        with self.assertRaises(PermissionError):
            records.revoke_authority(
                self.f.other,
                SEEDED_AUTHORITY,
                expected_generation=1,
                event_key='foreign-edit-revoke',
            )
        orphan = copy_candidate(
            'isc-orphan',
            ordinal='2',
            authority_id='NULL',
            authority_generation='NULL',
            owner_event_key="'missing-owner-event'",
        )
        with self.assertRaises(sqlite3.IntegrityError), self.rs._Tx(self.rs) as db:
            db.execute(orphan)
        self.assertEqual(self.history(), before)


if __name__ == '__main__':
    unittest.main()
