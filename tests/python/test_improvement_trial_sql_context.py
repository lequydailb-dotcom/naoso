"""Trial context read from the real session and workflow SQLite databases.

The projection borrows the host's own open connections, reads one consistent
snapshot, returns only the session/project/asset/workflow fields a trial needs
and never writes, migrates, repairs or opens a fresh connection to the source.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ast
import hashlib
import importlib.util
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='trial-sql-context-'))
# Point state into scratch before any NAOTA module reads the environment.
SCRATCH_ENV_FOLDERS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'BRAIN_PATH': 'brain',
    'SOURCES_PATH': 'sources',
}
for variable, folder in SCRATCH_ENV_FOLDERS.items():
    os.environ[variable] = str(SCRATCH / folder)

from evidence_store import redact  # noqa: E402
from resonance_store import Principal  # noqa: E402

if importlib.util.find_spec('improvement_trial_sql_context'):
    import improvement_trial_sql_context as S
else:
    S = None

SOURCE_MISSING = 'Concrete host source retention is missing'
TOP_LEVEL_KEYS = {
    'version',
    'session',
    'project',
    'project_files',
    'project_links',
    'session_files',
    'session_links',
    'latest_workflow',
}
SESSION_KEYS = {
    'id',
    'brain',
    'channel',
    'engine',
    'model',
    'project_id',
    'pinned_provider',
    'pinned_model',
    'archived',
}
# Every channel other than the plain web dashboard is outside what a trial may replay.
UNSUPPORTED_CHANNELS = (
    'agent:writer',
    'agent:naota-core',
    'coding:phien',
    'team:one',
    'workflow:one',
    'telegram:one',
    'adaptive',
    'dashboard',
    '',
)


def schema_from_source(filename, name):
    """The literal schema string assigned to `name` in a server module, read without importing it."""
    tree = ast.parse((SERVER / filename).read_text(encoding='utf-8'))
    return next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    )


def make_link(link, target):
    """A junction on Windows, a directory symlink elsewhere; return mklink's exit code."""
    if os.name == 'nt':
        result = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True
        )
        return result.returncode
    link.symlink_to(target, target_is_directory=True)
    return 0


def file_names(folder):
    return {path.name for path in folder.iterdir()}


def forbid_new_connections():
    return patch.object(
        S.sqlite3, 'connect', side_effect=AssertionError('unexpected source connect')
    )


def open_wal_writer(path):
    """An autocommit connection in WAL mode that never checkpoints, so data stays in the -wal file."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA wal_autocheckpoint=0')
    return conn


class SqlContextTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(S, 'Strict read-only SQL context is not implemented')
        self.root = Path(tempfile.mkdtemp(prefix='fixture-', dir=SCRATCH))
        self.brain = self.root / 'brain'
        self.other = self.root / 'other-brain'
        self.brain.mkdir()
        self.other.mkdir()
        self.principal = Principal('owner', 'owner-1', str(self.brain.resolve()))
        self.sessions = self.root / 'sessions.db'
        self.workflows = self.root / 'workflows.db'

        self.writer = open_wal_writer(self.sessions)
        self.addCleanup(self.writer.close)
        self.writer.executescript(schema_from_source('sessions.py', '_SCHEMA_SQL'))
        # Columns production adds by migration after the base schema.
        for column in ('project_id', 'pinned_provider', 'pinned_model'):
            self.writer.execute(f'ALTER TABLE sessions ADD COLUMN {column} TEXT')
        self.writer.execute('ALTER TABLE projects ADD COLUMN instructions TEXT')
        self.writer.execute(
            'INSERT INTO sessions(id,brain,engine,model,channel,project_id,created_at,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?)',
            ('session-1', str(self.brain), 'cli', 'sonnet', 'web', 'project-1', 1, 1),
        )
        self.writer.execute(
            'INSERT INTO projects(id,brain,name,instructions,created_at,updated_at) VALUES(?,?,?,?,?,?)',
            ('project-1', str(self.brain), 'Owner Project', ' Preserve this owner rule.\r\n', 1, 1),
        )

        self.workflow_scribe = open_wal_writer(self.workflows)
        self.addCleanup(self.workflow_scribe.close)
        self.workflow_scribe.executescript(schema_from_source('workflow_runs.py', '_SCHEMA'))
        self.session_lock = threading.RLock()
        self.workflow_lock = threading.RLock()

    def collector(self, **changes):
        session_db = changes.pop('session_db', self.sessions)
        workflow_db = changes.pop('workflow_db', self.workflows)
        # Hand over the host's open connections for whichever default databases are used.
        host_sources = {}
        if hasattr(S, 'ExistingSQLiteSource'):
            if session_db == self.sessions:
                host_sources[self.sessions] = S.ExistingSQLiteSource(
                    self.sessions, self.writer, self.session_lock
                )
            if workflow_db == self.workflows:
                host_sources[self.workflows] = S.ExistingSQLiteSource(
                    self.workflows, self.workflow_scribe, self.workflow_lock
                )
        if host_sources or 'existing_sources' in changes:
            changes.setdefault('existing_sources', host_sources)
        return S.SQLiteContextProjection(
            session_db,
            workflow_db,
            principal_type=changes.pop('principal_type', Principal),
            redactor=changes.pop('redactor', redact),
            **changes,
        )

    def capture(self, **changes):
        projection = changes.pop('collector', None) or self.collector()
        return projection(
            changes.pop('principal', self.principal),
            changes.pop('session_id', 'session-1'),
            changes.pop('project_id', 'project-1'),
            **changes,
        )

    def sessions_only(self, **changes):
        """A projection reading only a sessions database, with no workflow source."""
        return self.collector(workflow_db=None, **changes)

    def add_file(
        self, identifier='file-1', *, path='notes/price.md', pinned=0, added_at=1, session=False
    ):
        table, owner_column = (
            ('session_files', 'session_id') if session else ('project_files', 'project_id')
        )
        owner_id = 'session-1' if session else 'project-1'
        self.writer.execute(
            f'INSERT INTO {table}(id,{owner_column},path,name,pinned,added_at) VALUES(?,?,?,?,?,?)',
            (identifier, owner_id, path, 'Price', pinned, added_at),
        )

    def backup_copy(self, name, journal_mode):
        copy_path = self.root / name
        conn = sqlite3.connect(copy_path, isolation_level=None)
        try:
            self.writer.backup(conn)
            mode = conn.execute(f'PRAGMA journal_mode={journal_mode}').fetchone()[0]
        finally:
            conn.close()
        return copy_path, mode

    def assert_refused_without_touching(self, copy_path, message):
        """Capturing from copy_path must raise ValueError and leave the folder byte-for-byte alone."""
        names_before = file_names(self.root)
        bytes_before = {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()}
        refused = False
        try:
            self.capture(collector=self.collector(session_db=copy_path, workflow_db=None))
        except ValueError:
            refused = True
        self.assertEqual(names_before, file_names(self.root))
        self.assertEqual(bytes_before, {path: path.read_bytes() for path in bytes_before})
        self.assertTrue(refused, message)

    # The projection itself -------------------------------------------------------

    def test_exact_projection_preserves_full_instructions_and_omits_private_history(self):
        long_rule = ' \r\n' + 'Owner rule. ' * 500 + 'TAIL\r\n '
        self.writer.execute('UPDATE projects SET instructions=?', (long_rule,))
        self.writer.execute(
            'INSERT INTO messages(session_id,role,content,ts) VALUES(?,?,?,?)',
            (
                'session-1',
                'user',
                'PRIVATE HISTORY Authorization: Bearer syntheticcredential0000',
                1,
            ),
        )
        self.writer.execute(
            'UPDATE sessions SET pinned_provider=?,pinned_model=?',
            ('anthropic-cli', 'sonnet-pinned'),
        )
        self.add_file()
        self.add_file('session-file', path='notes/session.md', session=True)
        self.writer.execute(
            'INSERT INTO project_links VALUES(?,?,?,?,?,?)',
            ('link-1', 'project-1', 'https://example.org', 'Reference', 1, 2),
        )
        context = self.capture()
        self.assertEqual(set(context), TOP_LEVEL_KEYS)
        self.assertEqual(context['version'], 1)
        self.assertEqual(set(context['session']), SESSION_KEYS)
        self.assertEqual(context['session']['pinned_model'], 'sonnet-pinned')
        self.assertEqual(
            context['project'],
            {
                'id': 'project-1',
                'brain': str(self.brain),
                'name': 'Owner Project',
                'instructions': long_rule,
            },
        )
        self.assertEqual(
            context['project_files'],
            [
                {
                    'id': 'file-1',
                    'path': 'notes/price.md',
                    'name': 'Price',
                    'pinned': 0,
                    'added_at': 1.0,
                }
            ],
        )
        self.assertEqual(context['session_files'][0]['path'], 'notes/session.md')
        self.assertEqual(context['project_links'][0]['url'], 'https://example.org')
        self.assertIsNone(context['latest_workflow'])
        self.assertNotIn('PRIVATE HISTORY', str(context))

    def test_asset_order_uses_pinned_added_at_then_rowid_and_replay_is_stable(self):
        self.add_file('older-pinned', path='a.md', pinned=1, added_at=1)
        self.add_file('same-time-first', path='b.md', pinned=0, added_at=9)
        self.add_file('same-time-second', path='c.md', pinned=0, added_at=9)
        self.assertEqual(
            [row['id'] for row in self.capture()['project_files']],
            ['older-pinned', 'same-time-second', 'same-time-first'],
        )
        self.assertEqual(self.capture(), self.capture())

    def test_membership_reorder_rules_and_engine_pin_changes_are_semantic(self):
        self.add_file()
        original = self.capture()
        self.add_file('new', path='new.md', added_at=3)
        with_new_file = self.capture()
        self.assertNotEqual(original, with_new_file)
        self.writer.execute("UPDATE project_files SET pinned=1 WHERE id='file-1'")
        reordered = self.capture()
        self.assertNotEqual(with_new_file, reordered)
        self.assertEqual(reordered['project_files'][0]['id'], 'file-1')
        self.writer.execute("UPDATE projects SET instructions='Changed owner rule'")
        self.assertNotEqual(reordered, self.capture())
        before_pin = self.capture()
        self.writer.execute("UPDATE sessions SET pinned_model='other-model'")
        self.assertNotEqual(before_pin, self.capture())

    def test_unrelated_message_and_session_bookkeeping_changes_do_not_invalidate(self):
        before = self.capture()
        self.writer.execute(
            "INSERT INTO messages(session_id,role,content,ts) VALUES('session-1','assistant','PRIVATE',2)"
        )
        self.writer.execute(
            "UPDATE sessions SET title='New title',msg_count=99,updated_at=999,compact_summary='PRIVATE'"
        )
        self.assertEqual(before, self.capture())

    def test_latest_workflow_uses_only_own_brain_and_production_rowid_tiebreak(self):
        runs = (
            ('older', self.brain, 'Older', 1),
            ('first', self.brain, 'First', 9),
            ('second', self.brain, 'Second', 9),
            ('other', self.other, 'PRIVATE OTHER', 999),
        )
        for run_id, brain, name, started_at in runs:
            self.workflow_scribe.execute(
                'INSERT INTO workflow_runs(id,brain,slug,name,started_at,status,input,output) VALUES(?,?,?,?,?,?,?,?)',
                (
                    run_id,
                    str(brain),
                    'flow',
                    name,
                    started_at,
                    'done',
                    'PRIVATE INPUT',
                    'PRIVATE OUTPUT',
                ),
            )
        context = self.capture()
        self.assertEqual(
            context['latest_workflow'],
            {
                'id': 'second',
                'brain': str(self.brain),
                'name': 'Second',
                'started_at': 9.0,
                'status': 'done',
            },
        )
        self.assertNotIn('PRIVATE', str(context))
        self.assertIsNone(self.capture(collector=self.sessions_only())['latest_workflow'])

    def test_no_project_is_explicit_and_requires_matching_empty_request(self):
        self.writer.execute('UPDATE sessions SET project_id=NULL')
        context = self.capture(project_id='')
        self.assertIsNone(context['project'])
        self.assertEqual(context['project_files'], [])
        self.assertEqual(context['project_links'], [])
        with self.assertRaises((PermissionError, ValueError)):
            self.capture()

    # Borrowing the host's connections ---------------------------------------------

    def test_wal_uncheckpointed_data_is_visible_without_immutable_connection(self):
        self.assertTrue(Path(str(self.sessions) + '-wal').is_file())
        self.assertEqual(self.capture()['session']['id'], 'session-1')
        self.writer.execute("UPDATE projects SET instructions='WAL NEW RULE'")
        self.assertEqual(self.capture()['project']['instructions'], 'WAL NEW RULE')

    def test_unguarded_wal_requires_concrete_source_and_never_attempts_a_new_connection(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), SOURCE_MISSING)
        with forbid_new_connections():
            with self.assertRaisesRegex(ValueError, 'sql_context_lifetime_required'):
                self.capture(collector=self.collector(existing_sources={}))

    def test_unmatched_delete_journal_source_is_rejected_without_a_new_connection(self):
        copy_path, _ = self.backup_copy('unmatched-delete.db', 'DELETE')
        # Header bytes 18-19 are the file format versions: 1 means rollback journal.
        self.assertEqual(copy_path.read_bytes()[18:20], b'\x01\x01')
        names_before = file_names(self.root)
        with forbid_new_connections():
            with self.assertRaises(Exception) as caught:
                self.capture(
                    collector=self.collector(
                        session_db=copy_path, workflow_db=None, existing_sources={}
                    )
                )
        self.assertIsInstance(caught.exception, ValueError)
        self.assertIn('sql_context_lifetime_required', str(caught.exception))
        self.assertEqual(names_before, file_names(self.root))

    def test_nonempty_rollback_journal_is_rejected_before_native_sql_reads(self):
        hot_journal = self.root / 'sessions.db-journal'
        hot_journal.write_bytes(b'unresolved hot rollback journal')
        journal_bytes = hot_journal.read_bytes()
        statements = []
        self.writer.set_trace_callback(statements.append)
        with self.assertRaisesRegex(ValueError, 'sql_context_hot_journal'):
            self.capture()
        self.assertEqual(statements, [])
        self.assertEqual(hot_journal.read_bytes(), journal_bytes)

    def test_concrete_sources_make_no_new_connections_and_preserve_host_settings(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), SOURCE_MISSING)

        def dict_rows(cursor, values):
            return {column[0]: value for column, value in zip(cursor.description, values)}

        self.writer.row_factory = dict_rows
        authorized_actions = []
        self.writer.set_authorizer(
            lambda *arguments: authorized_actions.append(arguments[0]) or sqlite3.SQLITE_OK
        )
        progress_calls = []
        self.writer.set_progress_handler(lambda: progress_calls.append(True) or 0, 1)
        query_only_before = self.writer.execute('PRAGMA query_only').fetchone()['query_only']
        with forbid_new_connections():
            context = self.capture()
        self.assertEqual(context['session']['id'], 'session-1')
        # The host's own hooks and settings are still in place afterwards.
        self.assertIs(self.writer.row_factory, dict_rows)
        self.assertEqual(
            self.writer.execute('PRAGMA query_only').fetchone()['query_only'], query_only_before
        )
        self.assertFalse(self.writer.in_transaction)
        self.writer.execute("UPDATE sessions SET title='host mutation still permitted'")
        self.assertIn(sqlite3.SQLITE_UPDATE, authorized_actions)
        self.assertTrue(progress_calls)

    def test_concrete_source_lock_prevents_cooperative_host_close_until_capture_finishes(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), SOURCE_MISSING)
        conn = sqlite3.connect(self.sessions, isolation_level=None, check_same_thread=False)
        conn.execute('SELECT id FROM sessions').fetchall()
        self.addCleanup(conn.close)
        host_lock, close_attempted, closed = threading.Lock(), threading.Event(), threading.Event()
        closers = []

        def host_closes_connection():
            close_attempted.set()
            with host_lock:
                conn.close()
                closed.set()

        # The redactor runs mid-capture, which is when the host tries to close.
        def redact_while_host_tries_to_close(payload):
            closer = threading.Thread(target=host_closes_connection)
            closers.append(closer)
            closer.start()
            self.assertTrue(close_attempted.wait(1))
            self.assertFalse(
                closed.wait(0.05), 'Capture failed to retain the host close/mutation lock'
            )
            return redact(payload)

        source = S.ExistingSQLiteSource(self.sessions, conn, host_lock)
        context = self.capture(
            collector=self.sessions_only(
                existing_sources={self.sessions: source},
                redactor=redact_while_host_tries_to_close,
            )
        )
        self.assertEqual(context['session']['id'], 'session-1')
        for closer in closers:
            closer.join(2)
            self.assertFalse(closer.is_alive())
        self.assertTrue(closed.is_set())

    def test_concrete_source_rejects_wrong_database_closed_connection_and_preexisting_transaction(
        self,
    ):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), SOURCE_MISSING)
        workflow_conn_for_sessions = S.ExistingSQLiteSource(
            self.sessions, self.workflow_scribe, self.session_lock
        )
        with self.assertRaisesRegex(ValueError, 'sql_context_connection_mismatch'):
            self.capture(
                collector=self.sessions_only(
                    existing_sources={self.sessions: workflow_conn_for_sessions}
                )
            )
        self.writer.execute('BEGIN')
        try:
            with self.assertRaisesRegex(ValueError, 'sql_context_transaction_active'):
                self.capture()
            self.assertTrue(
                self.writer.in_transaction, 'Collector rolled back a transaction it did not own'
            )
        finally:
            self.writer.rollback()
        conn = sqlite3.connect(self.sessions, isolation_level=None)
        conn.close()
        closed_source = S.ExistingSQLiteSource(self.sessions, conn, self.session_lock)
        with self.assertRaises(ValueError):
            self.capture(
                collector=self.sessions_only(existing_sources={self.sessions: closed_source})
            )

    def test_same_physical_source_is_reused_once_for_both_context_projections(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), SOURCE_MISSING)
        self.writer.executescript(schema_from_source('workflow_runs.py', '_SCHEMA'))
        statements = []
        self.writer.set_trace_callback(statements.append)
        context = self.capture(collector=self.collector(workflow_db=self.sessions))
        self.assertEqual(context['session']['id'], 'session-1')
        self.assertEqual(sum(sql == 'BEGIN' for sql in statements), 1)
        self.assertEqual(sum(sql == 'ROLLBACK' for sql in statements), 1)

    def test_existing_connection_temp_tables_cannot_shadow_authorized_main_tables(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), SOURCE_MISSING)
        self.writer.execute('CREATE TEMP TABLE sessions AS SELECT * FROM main.sessions')
        self.writer.execute("UPDATE temp.sessions SET model='TEMP POISON'")
        self.assertEqual(self.capture()['session']['model'], 'sonnet')

    def test_existing_source_requires_native_connection_and_native_shared_lock(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), SOURCE_MISSING)
        for conn, lock in ((object(), self.session_lock), (self.writer, object())):
            with self.subTest(connection=conn, lock=lock), self.assertRaises(ValueError):
                S.ExistingSQLiteSource(self.sessions, conn, lock)

    def test_read_transaction_sees_one_snapshot_during_concurrent_membership_and_rule_edits(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), SOURCE_MISSING)
        before = self.capture()
        host_writer, edited = self.writer, False

        # Right after the session row is read, another writer commits new rules and files.
        class EditingCursor(sqlite3.Cursor):
            def execute(cursor, sql, *args, **kwargs):
                nonlocal edited
                result = super().execute(sql, *args, **kwargs)
                if 'FROM main.sessions WHERE id' in sql and not edited:
                    host_writer.execute('BEGIN IMMEDIATE')
                    host_writer.execute("UPDATE projects SET instructions='new concurrent rule'")
                    host_writer.execute(
                        "INSERT INTO project_files VALUES('new','project-1','new.md','New',1,99)"
                    )
                    host_writer.execute('COMMIT')
                    edited = True
                return result

        class EditingConnection(sqlite3.Connection):
            def cursor(connection, *args, **kwargs):
                return super().cursor(*args, **kwargs, factory=EditingCursor)

        conn = sqlite3.connect(self.sessions, isolation_level=None, factory=EditingConnection)
        self.addCleanup(conn.close)
        conn.execute('SELECT id FROM sessions').fetchall()
        source = S.ExistingSQLiteSource(self.sessions, conn, threading.RLock())
        with forbid_new_connections():
            during_edit = self.capture(
                collector=self.sessions_only(existing_sources={self.sessions: source})
            )
        self.assertTrue(edited)
        self.assertEqual(during_edit, before)
        after = self.capture()
        self.assertEqual(after['project']['instructions'], 'new concurrent rule')
        self.assertEqual(after['project_files'][0]['id'], 'new')

    def test_existing_source_reads_preserve_directory_database_and_wal_contents(self):
        digests = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in self.root.iterdir()
            if path.name.endswith(('.db', '-wal'))
        }
        names_before = file_names(self.root)
        with forbid_new_connections():
            self.capture()
        self.assertEqual(names_before, file_names(self.root))
        self.assertEqual(
            digests, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in digests}
        )

    # Database files the projection must refuse -----------------------------------

    def test_wal_copy_without_shm_is_rejected_without_creating_reader_artifacts(self):
        copy_path = self.root / 'missing-shm.db'
        copy_path.write_bytes(self.sessions.read_bytes())
        (self.root / 'missing-shm.db-wal').write_bytes(
            Path(str(self.sessions) + '-wal').read_bytes()
        )
        self.assertFalse(Path(str(copy_path) + '-shm').exists())
        self.assert_refused_without_touching(
            copy_path, 'Incomplete WAL sidecars must fail before SQLite opens'
        )

    def test_closed_wal_mode_database_without_both_sidecars_is_rejected_without_creation(self):
        copy_path, mode = self.backup_copy('closed-wal.db', 'WAL')
        self.assertEqual(mode, 'wal')
        # Header bytes 18-19 are the file format versions: 2 means WAL.
        self.assertEqual(copy_path.read_bytes()[18:20], b'\x02\x02')
        self.assertFalse(Path(str(copy_path) + '-wal').exists())
        self.assertFalse(Path(str(copy_path) + '-shm').exists())
        self.assert_refused_without_touching(
            copy_path, 'Persisted WAL mode needs both existing sidecars'
        )

    def test_missing_and_corrupt_database_do_not_create_repair_or_backup_files(self):
        missing = self.root / 'not-created.db'
        files_before = set(self.root.iterdir())
        with self.assertRaises(ValueError):
            self.capture(collector=self.collector(session_db=missing))
        self.assertEqual(files_before, set(self.root.iterdir()))
        corrupt = self.root / 'corrupt.db'
        corrupt.write_bytes(b'not an SQLite database')
        files_before = set(self.root.iterdir())
        with self.assertRaises(ValueError):
            self.capture(collector=self.collector(session_db=corrupt))
        self.assertEqual(corrupt.read_bytes(), b'not an SQLite database')
        self.assertEqual(files_before, set(self.root.iterdir()))

    def test_missing_schema_and_views_never_become_empty_success_or_migrate(self):
        # A view posing as a table is not the table.
        self.writer.execute('ALTER TABLE projects RENAME TO projects_actual')
        self.writer.execute('CREATE VIEW projects AS SELECT * FROM projects_actual')
        with self.assertRaises(ValueError):
            self.capture()
        self.writer.execute('DROP VIEW projects')
        self.writer.execute('ALTER TABLE projects_actual RENAME TO projects')
        # A dropped table is an error, and the projection must not recreate it.
        self.writer.execute('DROP TABLE session_links')
        with self.assertRaises(ValueError):
            self.capture()
        self.assertIsNone(
            self.writer.execute(
                "SELECT name FROM sqlite_master WHERE name='session_links'"
            ).fetchone()
        )
        self.workflow_scribe.execute('DROP TABLE workflow_runs')
        with self.assertRaises(ValueError):
            self.capture()

    def test_path_authority_rejects_relative_paths_and_real_junctions(self):
        with self.assertRaises(ValueError):
            self.collector(session_db=Path('relative.db'))
        link = self.root / 'linked'
        exit_code = make_link(link, self.root)
        if os.name == 'nt':
            self.assertEqual(exit_code, 0)
        with self.assertRaises(ValueError):
            self.capture(collector=self.collector(session_db=link / 'sessions.db'))

    def test_dangling_sqlite_sidecar_junction_is_rejected_before_sqlite_opens(self):
        copy_path = self.root / 'clone.db'
        with sqlite3.connect(copy_path) as conn:
            self.writer.backup(conn)
            conn.execute('PRAGMA journal_mode=DELETE')
        copy_conn = sqlite3.connect(copy_path, isolation_level=None)
        self.addCleanup(copy_conn.close)
        copy_conn.execute('SELECT id FROM sessions').fetchall()
        exit_code = make_link(self.root / 'clone.db-wal', self.root / 'absent-sidecar-target')
        if os.name == 'nt':
            self.assertEqual(exit_code, 0)
        with self.assertRaisesRegex(ValueError, 'linked_sql_context_path'):
            source = S.ExistingSQLiteSource(copy_path, copy_conn, threading.RLock())
            self.capture(
                collector=self.collector(
                    session_db=copy_path, workflow_db=None, existing_sources={copy_path: source}
                )
            )

    def test_filesystem_permission_error_does_not_echo_private_source_paths(self):
        real_stat = S._checked_stat

        def stat_denying_sessions(path, **kwargs):
            if path == self.sessions:
                raise PermissionError('PRIVATE SOURCE PATH')
            return real_stat(path, **kwargs)

        with patch.object(S, '_checked_stat', side_effect=stat_denying_sessions):
            with self.assertRaises(Exception) as caught:
                self.capture()
        self.assertIsInstance(caught.exception, ValueError)
        self.assertNotIn('PRIVATE SOURCE PATH', str(caught.exception))

    # Who may read and which sessions qualify --------------------------------------

    def test_missing_session_project_mismatch_and_project_cross_brain_fail_closed(self):
        for arguments in (
            {'session_id': 'missing'},
            {'project_id': ''},
            {'project_id': 'another-project'},
        ):
            with (
                self.subTest(arguments=arguments),
                self.assertRaises((PermissionError, ValueError)),
            ):
                self.capture(**arguments)
        self.writer.execute('UPDATE projects SET brain=?', (str(self.other),))
        with self.assertRaises(PermissionError):
            self.capture()

    def test_only_real_owner_with_existing_canonical_root_may_read(self):
        lookalike = SimpleNamespace(kind='owner', id='owner-1', brain_id=str(self.brain))
        not_allowed = (
            lookalike,
            Principal('agent', 'owner-1', str(self.brain)),
            Principal('owner', '', str(self.brain)),
            Principal('owner', 'owner-1', 'brain'),
            Principal('owner', 'owner-1', str(self.root / 'missing')),
            Principal('owner', 'owner-1', str(self.other)),
        )
        for principal in not_allowed:
            with (
                self.subTest(principal=principal),
                self.assertRaises((PermissionError, ValueError)),
            ):
                self.capture(principal=principal)

    def test_legacy_brain_alias_needs_explicit_independently_canonicalized_mapping(self):
        self.writer.execute("UPDATE sessions SET brain='brain'")
        self.writer.execute("UPDATE projects SET brain='brain'")
        with self.assertRaises(PermissionError):
            self.capture()
        aliased = self.collector(default_brain_aliases={'brain': self.brain.resolve()})
        self.assertEqual(self.capture(collector=aliased)['session']['brain'], 'brain')
        with self.assertRaises((PermissionError, ValueError)):
            self.capture(
                collector=self.collector(default_brain_aliases={'brain': self.other.resolve()})
            )
        with self.assertRaises(ValueError):
            self.collector(default_brain_aliases={'brain': Path('relative')})

    def test_non_dashboard_archived_and_unknown_surface_columns_are_unsupported(self):
        for channel in UNSUPPORTED_CHANNELS:
            self.writer.execute('UPDATE sessions SET channel=?', (channel,))
            with self.subTest(channel=channel), self.assertRaises(ValueError):
                self.capture()
        self.writer.execute("UPDATE sessions SET channel='web',archived=1")
        with self.assertRaises(ValueError):
            self.capture()
        self.writer.execute('UPDATE sessions SET archived=0')
        # A column the projection does not know could change behavior, so it is refused.
        self.writer.execute('ALTER TABLE sessions ADD COLUMN pinned_folder TEXT')
        self.writer.execute("UPDATE sessions SET pinned_folder='elsewhere'")
        with self.assertRaises(ValueError):
            self.capture()

    # Row values -----------------------------------------------------------------

    def test_bad_types_nonfinite_numbers_and_credentials_are_not_returned(self):
        self.add_file()
        for instructions in (
            sqlite3.Binary(b'binary'),
            'Authorization: Bearer syntheticcredential123456789',
        ):
            self.writer.execute('UPDATE projects SET instructions=?', (instructions,))
            with self.subTest(instructions=instructions), self.assertRaises(ValueError):
                self.capture()
        self.writer.execute("UPDATE projects SET instructions='safe'")
        for pinned in (2, 'true'):
            self.writer.execute('UPDATE project_files SET pinned=?', (pinned,))
            with self.subTest(pinned=pinned), self.assertRaises(ValueError):
                self.capture()
        self.writer.execute('UPDATE project_files SET pinned=0,added_at=?', (float('inf'),))
        with self.assertRaises(ValueError):
            self.capture()

    def test_numeric_primary_key_is_not_accepted_as_a_string_session_identity(self):
        self.writer.execute('DROP TABLE sessions')
        self.writer.execute(
            'CREATE TABLE sessions(id INTEGER PRIMARY KEY,brain TEXT,channel TEXT,engine TEXT,model TEXT,'
            'project_id TEXT,pinned_provider TEXT,pinned_model TEXT,archived INTEGER)'
        )
        self.writer.execute(
            "INSERT INTO sessions VALUES(1,?,'web',NULL,NULL,NULL,NULL,NULL,0)", (str(self.brain),)
        )
        with self.assertRaises(ValueError):
            self.capture(session_id='1', project_id='')

    def test_duplicate_membership_and_duplicate_session_rows_are_ambiguous(self):
        self.add_file()
        self.add_file('alias', path='notes/price.md')
        with self.assertRaises(ValueError):
            self.capture()
        self.writer.execute('DELETE FROM project_files')
        # Rebuild sessions without its primary key so the same row can exist twice.
        self.writer.execute('CREATE TABLE duplicate_sessions AS SELECT * FROM sessions')
        self.writer.execute('INSERT INTO duplicate_sessions SELECT * FROM sessions')
        self.writer.execute('DROP TABLE sessions')
        self.writer.execute('ALTER TABLE duplicate_sessions RENAME TO sessions')
        with self.assertRaises(ValueError):
            self.capture()

    def test_inventory_and_payload_limits_fail_instead_of_truncating(self):
        for index in range(3):
            self.add_file(f'file-{index}', path=f'notes/{index}.md')
        with patch.object(S, 'MAX_CONTEXT_ROWS', 2), self.assertRaises(ValueError):
            self.capture()
        self.writer.execute('UPDATE projects SET instructions=?', ('x' * 5000,))
        with patch.object(S, 'MAX_CONTEXT_BYTES', 1024), self.assertRaises(ValueError):
            self.capture()

    def test_inplace_redaction_cannot_rewrite_owner_instructions_and_claim_capture_success(self):
        def redactor_rewriting_instructions(payload):
            payload['project']['instructions'] = '[REDACTED]'
            return payload

        with self.assertRaisesRegex(ValueError, 'credential_bearing_sql_context'):
            self.capture(collector=self.collector(redactor=redactor_rewriting_instructions))

    # Construction ---------------------------------------------------------------

    def test_import_and_dependency_validation_do_not_load_config_or_main(self):
        # A fresh interpreter proves importing the module pulls in none of these.
        script = (
            'import sys; sys.path.insert(0, ' + repr(str(SERVER)) + '); '
            'import improvement_trial_sql_context; '
            "assert 'config' not in sys.modules; assert 'main' not in sys.modules; "
            "assert 'sessions' not in sys.modules; assert 'workflow_runs' not in sys.modules"
        )
        result = subprocess.run([sys.executable, '-c', script], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', errors='replace'))
        for bad_type in (None, Principal('owner', 'one', str(self.brain)), 1):
            with self.subTest(principal_type=bad_type), self.assertRaises(ValueError):
                self.collector(principal_type=bad_type)
        for bad_redactor in (None, 1):
            with self.subTest(redactor=bad_redactor), self.assertRaises(ValueError):
                self.collector(redactor=bad_redactor)

        async def async_redactor(value):
            return value

        with self.assertRaises(ValueError):
            self.collector(redactor=async_redactor)


if __name__ == '__main__':
    unittest.main()
