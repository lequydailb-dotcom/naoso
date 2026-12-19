"""The SQL context projection reads real SQLite files without ever changing them.

Each test builds a fresh sessions.db and workflows.db from the production schema
text (parsed out of server/sessions.py and server/workflow_runs.py), keeps a
host writer connection open in WAL mode, and then checks that a capture is
read-only, limited to the owner's brain and self-consistent.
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
SCRATCH_DIRS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
)
for variable, folder in SCRATCH_DIRS:
    os.environ[variable] = str(SCRATCH / folder)

from evidence_store import redact  # noqa: E402
from resonance_store import Principal  # noqa: E402

if importlib.util.find_spec('improvement_trial_sql_context'):
    import improvement_trial_sql_context as S
else:
    S = None

NO_SOURCE_CLASS = 'Concrete host source retention is missing'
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
CHILD_IMPORT_CHECK = (
    'import sys\n'
    'sys.path.insert(0, {server})\n'
    'import improvement_trial_sql_context\n'
    "assert 'config' not in sys.modules; assert 'main' not in sys.modules\n"
    "assert 'sessions' not in sys.modules; assert 'workflow_runs' not in sys.modules\n"
)


def schema_literal(filename, name):
    """Read the string constant ``name`` from a server module without importing it."""
    module = ast.parse((SERVER / filename).read_text(encoding='utf-8'))
    for statement in module.body:
        if not isinstance(statement, ast.Assign):
            continue
        if any(isinstance(target, ast.Name) and target.id == name for target in statement.targets):
            return ast.literal_eval(statement.value)
    raise StopIteration(name)


def insert_row(connection, table, **values):
    columns = ','.join(values)
    slots = ','.join('?' for _ in values)
    connection.execute(
        'INSERT INTO ' + table + '(' + columns + ') VALUES(' + slots + ')', tuple(values.values())
    )


def open_wal_writer(path, schema):
    """A host style autocommit writer that never checkpoints, so the WAL stays full."""
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute('PRAGMA journal_mode=WAL')
    writer.execute('PRAGMA wal_autocheckpoint=0')
    writer.executescript(schema)
    return writer


def forbid_new_connections():
    """Fail loudly if the projection tries to open its own SQLite connection."""
    return patch.object(
        S.sqlite3, 'connect', side_effect=AssertionError('unexpected source connect')
    )


def make_link(link, target):
    """Point ``link`` at ``target``: a junction on Windows, a symlink elsewhere."""
    if os.name == 'nt':
        return subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True
        )
    link.symlink_to(target, target_is_directory=True)
    return None


def names_in(folder):
    return {entry.name for entry in folder.iterdir()}


def wal_sidecar(database):
    return Path(str(database) + '-wal')


def shm_sidecar(database):
    return Path(str(database) + '-shm')


class SqlContextTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(S, 'Strict read-only SQL context is not implemented')
        self.root = Path(tempfile.mkdtemp(prefix='fixture-', dir=SCRATCH))
        self.brain = self.root / 'brain'
        self.other = self.root / 'other-brain'
        for folder in (self.brain, self.other):
            folder.mkdir()
        self.principal = Principal('owner', 'owner-1', str(self.brain.resolve()))
        self.sessions = self.root / 'sessions.db'
        self.workflows = self.root / 'workflows.db'

        self.writer = open_wal_writer(self.sessions, schema_literal('sessions.py', '_SCHEMA_SQL'))
        self.addCleanup(self.writer.close)
        # Columns that later migrations add on a live install.
        for column in ('project_id', 'pinned_provider', 'pinned_model'):
            self.writer.execute(f'ALTER TABLE sessions ADD COLUMN {column} TEXT')
        self.writer.execute('ALTER TABLE projects ADD COLUMN instructions TEXT')
        insert_row(
            self.writer,
            'sessions',
            id='session-1',
            brain=str(self.brain),
            engine='cli',
            model='sonnet',
            channel='web',
            project_id='project-1',
            created_at=1,
            updated_at=1,
        )
        insert_row(
            self.writer,
            'projects',
            id='project-1',
            brain=str(self.brain),
            name='Owner Project',
            instructions=' Preserve this owner rule.\r\n',
            created_at=1,
            updated_at=1,
        )

        self.workflow_writer = open_wal_writer(
            self.workflows, schema_literal('workflow_runs.py', '_SCHEMA')
        )
        self.addCleanup(self.workflow_writer.close)
        self.session_lock = threading.RLock()
        self.workflow_lock = threading.RLock()

    def collector(self, **changes):
        session_db = changes.pop('session_db', self.sessions)
        workflow_db = changes.pop('workflow_db', self.workflows)
        retained = {}
        if hasattr(S, 'ExistingSQLiteSource'):
            # Hand over the host's own connection only for the host's own files.
            if session_db == self.sessions:
                retained[self.sessions] = S.ExistingSQLiteSource(
                    self.sessions, self.writer, self.session_lock
                )
            if workflow_db == self.workflows:
                retained[self.workflows] = S.ExistingSQLiteSource(
                    self.workflows, self.workflow_writer, self.workflow_lock
                )
        if retained or 'existing_sources' in changes:
            changes.setdefault('existing_sources', retained)
        principal_type = changes.pop('principal_type', Principal)
        redactor = changes.pop('redactor', redact)
        return S.SQLiteContextProjection(
            session_db, workflow_db, principal_type=principal_type, redactor=redactor, **changes
        )

    def capture(self, **changes):
        projection = changes.pop('collector', None) or self.collector()
        principal = changes.pop('principal', self.principal)
        session_id = changes.pop('session_id', 'session-1')
        project_id = changes.pop('project_id', 'project-1')
        return projection(principal, session_id, project_id, **changes)

    def capture_only_sessions(self, database, source=None):
        """Capture against ``database`` alone, optionally with a handed-over source."""
        extra = {} if source is None else {'existing_sources': {database: source}}
        return self.capture(
            collector=self.collector(session_db=database, workflow_db=None, **extra)
        )

    def add_file(
        self, identifier='file-1', *, path='notes/price.md', pinned=0, added_at=1, session=False
    ):
        if session:
            table, owner_column, owner_id = 'session_files', 'session_id', 'session-1'
        else:
            table, owner_column, owner_id = 'project_files', 'project_id', 'project-1'
        insert_row(
            self.writer,
            table,
            id=identifier,
            **{owner_column: owner_id},
            path=path,
            name='Price',
            pinned=pinned,
            added_at=added_at,
        )

    def copy_sessions_db(self, name, journal_mode):
        """Back up the live sessions database into a closed copy in ``journal_mode``."""
        copy_path = self.root / name
        copy_connection = sqlite3.connect(copy_path)
        try:
            self.writer.backup(copy_connection)
            reported = copy_connection.execute('PRAGMA journal_mode=' + journal_mode).fetchone()
        finally:
            copy_connection.close()
        return copy_path, reported[0]

    def test_capture_keeps_whole_instructions_and_leaves_out_chat_history(self):
        long_rule = ' \r\n' + 'Owner rule. ' * 500 + 'TAIL\r\n '
        self.writer.execute('UPDATE projects SET instructions=?', (long_rule,))
        insert_row(
            self.writer,
            'messages',
            session_id='session-1',
            role='user',
            content='PRIVATE HISTORY Authorization: Bearer syntheticcredential0000',
            ts=1,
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
        expected_project = dict(
            id='project-1', brain=str(self.brain), name='Owner Project', instructions=long_rule
        )
        expected_file = dict(
            id='file-1', path='notes/price.md', name='Price', pinned=0, added_at=1.0
        )
        self.assertEqual(set(context), TOP_LEVEL_KEYS)
        self.assertEqual(context['version'], 1)
        self.assertEqual(set(context['session']), SESSION_KEYS)
        self.assertEqual(context['session']['pinned_model'], 'sonnet-pinned')
        self.assertEqual(context['project'], expected_project)
        self.assertEqual(context['project_files'], [expected_file])
        self.assertEqual(context['session_files'][0]['path'], 'notes/session.md')
        self.assertEqual(context['project_links'][0]['url'], 'https://example.org')
        self.assertIsNone(context['latest_workflow'])
        self.assertNotIn('PRIVATE HISTORY', str(context))

    def test_rows_still_only_in_the_wal_are_seen_through_the_host_connection(self):
        self.assertTrue(wal_sidecar(self.sessions).is_file())
        self.assertEqual(self.capture()['session']['id'], 'session-1')
        self.writer.execute("UPDATE projects SET instructions='WAL NEW RULE'")
        self.assertEqual(self.capture()['project']['instructions'], 'WAL NEW RULE')

    def test_wal_database_without_a_handed_over_source_is_refused_without_connecting(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), NO_SOURCE_CLASS)
        with forbid_new_connections():
            with self.assertRaisesRegex(ValueError, 'sql_context_lifetime_required'):
                self.capture(collector=self.collector(existing_sources={}))

    def test_delete_journal_copy_with_no_source_is_refused_without_connecting(self):
        copy_path, _mode = self.copy_sessions_db('unmatched-delete.db', 'DELETE')
        self.assertEqual(copy_path.read_bytes()[18:20], b'\x01\x01')
        files_before = names_in(self.root)
        with forbid_new_connections():
            with self.assertRaises(Exception) as caught:
                self.capture(
                    collector=self.collector(
                        session_db=copy_path, workflow_db=None, existing_sources={}
                    )
                )
        self.assertIsInstance(caught.exception, ValueError)
        self.assertIn('sql_context_lifetime_required', str(caught.exception))
        self.assertEqual(files_before, names_in(self.root))

    def test_leftover_rollback_journal_stops_the_capture_before_any_sql(self):
        hot_journal = self.root / 'sessions.db-journal'
        hot_journal.write_bytes(b'unresolved hot rollback journal')
        journal_bytes = hot_journal.read_bytes()
        traced_sql = []
        self.writer.set_trace_callback(traced_sql.append)
        with self.assertRaisesRegex(ValueError, 'sql_context_hot_journal'):
            self.capture()
        self.assertEqual(traced_sql, [])
        self.assertEqual(hot_journal.read_bytes(), journal_bytes)

    def test_host_connection_settings_survive_a_capture_untouched(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), NO_SOURCE_CLASS)

        def dict_rows(cursor, values):
            return {column[0]: value for column, value in zip(cursor.description, values)}

        self.writer.row_factory = dict_rows
        authorized_actions = []
        self.writer.set_authorizer(
            lambda *request: authorized_actions.append(request[0]) or sqlite3.SQLITE_OK
        )
        progress_ticks = []
        self.writer.set_progress_handler(lambda: progress_ticks.append(True) or 0, 1)
        query_only_before = self.writer.execute('PRAGMA query_only').fetchone()['query_only']
        with forbid_new_connections():
            context = self.capture()
        query_only_after = self.writer.execute('PRAGMA query_only').fetchone()['query_only']
        self.assertEqual(context['session']['id'], 'session-1')
        self.assertIs(self.writer.row_factory, dict_rows)
        self.assertEqual(query_only_after, query_only_before)
        self.assertFalse(self.writer.in_transaction)
        # The host can still write afterwards, and its own hooks still fire.
        self.writer.execute("UPDATE sessions SET title='host mutation still permitted'")
        self.assertIn(sqlite3.SQLITE_UPDATE, authorized_actions)
        self.assertTrue(progress_ticks)

    def test_host_close_waits_on_the_source_lock_until_the_capture_returns(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), NO_SOURCE_CLASS)
        host_connection = sqlite3.connect(
            self.sessions, isolation_level=None, check_same_thread=False
        )
        host_connection.execute('SELECT id FROM sessions').fetchall()
        self.addCleanup(host_connection.close)
        host_lock = threading.Lock()
        close_attempted = threading.Event()
        close_done = threading.Event()
        closer_threads = []

        def close_from_host():
            close_attempted.set()
            with host_lock:
                host_connection.close()
                close_done.set()

        def redact_while_holding(payload):
            # Runs inside the capture, so the lock must still be held here.
            closer = threading.Thread(target=close_from_host)
            closer_threads.append(closer)
            closer.start()
            self.assertTrue(close_attempted.wait(1))
            self.assertFalse(
                close_done.wait(0.05), 'Capture failed to retain the host close/mutation lock'
            )
            return redact(payload)

        source = S.ExistingSQLiteSource(self.sessions, host_connection, host_lock)
        context = self.capture(
            collector=self.collector(
                workflow_db=None,
                existing_sources={self.sessions: source},
                redactor=redact_while_holding,
            )
        )
        self.assertEqual(context['session']['id'], 'session-1')
        for closer in closer_threads:
            closer.join(2)
            self.assertFalse(closer.is_alive())
        self.assertTrue(close_done.is_set())

    def test_source_with_wrong_file_open_transaction_or_closed_connection_is_refused(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), NO_SOURCE_CLASS)

        def capture_with(source):
            return self.capture(
                collector=self.collector(workflow_db=None, existing_sources={self.sessions: source})
            )

        mismatched = S.ExistingSQLiteSource(self.sessions, self.workflow_writer, self.session_lock)
        with self.assertRaisesRegex(ValueError, 'sql_context_connection_mismatch'):
            capture_with(mismatched)

        self.writer.execute('BEGIN')
        try:
            with self.assertRaisesRegex(ValueError, 'sql_context_transaction_active'):
                self.capture()
            self.assertTrue(
                self.writer.in_transaction, 'Collector rolled back a transaction it did not own'
            )
        finally:
            self.writer.rollback()

        already_closed = sqlite3.connect(self.sessions, isolation_level=None)
        already_closed.close()
        closed_source = S.ExistingSQLiteSource(self.sessions, already_closed, self.session_lock)
        with self.assertRaises(ValueError):
            capture_with(closed_source)

    def test_one_file_serving_both_projections_opens_one_read_transaction(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), NO_SOURCE_CLASS)
        self.writer.executescript(schema_literal('workflow_runs.py', '_SCHEMA'))
        traced_sql = []
        self.writer.set_trace_callback(traced_sql.append)
        context = self.capture(collector=self.collector(workflow_db=self.sessions))
        self.assertEqual(context['session']['id'], 'session-1')
        self.assertEqual(traced_sql.count('BEGIN'), 1)
        self.assertEqual(traced_sql.count('ROLLBACK'), 1)

    def test_temp_table_on_the_host_connection_cannot_hide_the_main_table(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), NO_SOURCE_CLASS)
        self.writer.execute('CREATE TEMP TABLE sessions AS SELECT * FROM main.sessions')
        self.writer.execute("UPDATE temp.sessions SET model='TEMP POISON'")
        self.assertEqual(self.capture()['session']['model'], 'sonnet')

    def test_source_needs_a_real_sqlite_connection_and_a_real_lock(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), NO_SOURCE_CLASS)
        for connection, lock in ((object(), self.session_lock), (self.writer, object())):
            with self.subTest(connection=connection, lock=lock), self.assertRaises(ValueError):
                S.ExistingSQLiteSource(self.sessions, connection, lock)

    def test_copied_wal_without_its_shm_is_refused_and_nothing_new_appears(self):
        copy_path = self.root / 'missing-shm.db'
        copy_path.write_bytes(self.sessions.read_bytes())
        copy_wal = self.root / 'missing-shm.db-wal'
        copy_wal.write_bytes(wal_sidecar(self.sessions).read_bytes())
        self.assertFalse(shm_sidecar(copy_path).exists())
        files_before = names_in(self.root)
        bytes_before = {path: path.read_bytes() for path in (copy_path, copy_wal)}
        refused = False
        try:
            self.capture_only_sessions(copy_path)
        except ValueError:
            refused = True
        self.assertEqual(files_before, names_in(self.root))
        self.assertEqual(bytes_before, {path: path.read_bytes() for path in bytes_before})
        self.assertTrue(refused, 'Incomplete WAL sidecars must fail before SQLite opens')

    def test_closed_wal_database_with_no_sidecars_is_refused_and_nothing_new_appears(self):
        copy_path = self.root / 'closed-wal.db'
        copy_connection = sqlite3.connect(copy_path, isolation_level=None)
        try:
            self.writer.backup(copy_connection)
            mode = copy_connection.execute('PRAGMA journal_mode=WAL').fetchone()[0]
            self.assertEqual(mode, 'wal')
        finally:
            copy_connection.close()
        self.assertEqual(copy_path.read_bytes()[18:20], b'\x02\x02')
        self.assertFalse(wal_sidecar(copy_path).exists())
        self.assertFalse(shm_sidecar(copy_path).exists())
        files_before = names_in(self.root)
        bytes_before = copy_path.read_bytes()
        refused = False
        try:
            self.capture_only_sessions(copy_path)
        except ValueError:
            refused = True
        self.assertEqual(files_before, names_in(self.root))
        self.assertEqual(bytes_before, copy_path.read_bytes())
        self.assertTrue(refused, 'Persisted WAL mode needs both existing sidecars')

    def test_files_sort_by_pinned_then_added_at_then_rowid_and_repeat_identically(self):
        file_rows = (
            ('older-pinned', 'a.md', 1, 1),
            ('same-time-first', 'b.md', 0, 9),
            ('same-time-second', 'c.md', 0, 9),
        )
        for identifier, path, pinned, added_at in file_rows:
            self.add_file(identifier, path=path, pinned=pinned, added_at=added_at)
        listed = [row['id'] for row in self.capture()['project_files']]
        self.assertEqual(listed, ['older-pinned', 'same-time-second', 'same-time-first'])
        self.assertEqual(self.capture(), self.capture())

    def test_new_file_pin_change_rule_edit_and_model_pin_each_change_the_capture(self):
        self.add_file()
        first = self.capture()
        self.add_file('new', path='new.md', added_at=3)
        with_new_file = self.capture()
        self.assertNotEqual(first, with_new_file)
        self.writer.execute("UPDATE project_files SET pinned=1 WHERE id='file-1'")
        after_pin = self.capture()
        self.assertNotEqual(with_new_file, after_pin)
        self.assertEqual(after_pin['project_files'][0]['id'], 'file-1')
        self.writer.execute("UPDATE projects SET instructions='Changed owner rule'")
        self.assertNotEqual(after_pin, self.capture())
        before_model_pin = self.capture()
        self.writer.execute("UPDATE sessions SET pinned_model='other-model'")
        self.assertNotEqual(before_model_pin, self.capture())

    def test_new_messages_and_session_bookkeeping_leave_the_capture_equal(self):
        first = self.capture()
        insert_row(
            self.writer,
            'messages',
            session_id='session-1',
            role='assistant',
            content='PRIVATE',
            ts=2,
        )
        self.writer.execute(
            'UPDATE sessions SET '
            "title='New title',msg_count=99,updated_at=999,compact_summary='PRIVATE'"
        )
        self.assertEqual(first, self.capture())

    def test_unknown_session_wrong_project_or_foreign_project_brain_is_refused(self):
        bad_requests = (
            {'session_id': 'missing'},
            {'project_id': ''},
            {'project_id': 'another-project'},
        )
        for overrides in bad_requests:
            with (
                self.subTest(arguments=overrides),
                self.assertRaises((PermissionError, ValueError)),
            ):
                self.capture(**overrides)
        self.writer.execute('UPDATE projects SET brain=?', (str(self.other),))
        with self.assertRaises(PermissionError):
            self.capture()

    def test_only_a_genuine_owner_principal_on_its_resolved_brain_may_capture(self):
        lookalike = SimpleNamespace(kind='owner', id='owner-1', brain_id=str(self.brain))
        rejected_principals = (
            lookalike,
            Principal('agent', 'owner-1', str(self.brain)),
            Principal('owner', '', str(self.brain)),
            Principal('owner', 'owner-1', 'brain'),
            Principal('owner', 'owner-1', str(self.root / 'missing')),
            Principal('owner', 'owner-1', str(self.other)),
        )
        for principal in rejected_principals:
            with (
                self.subTest(principal=principal),
                self.assertRaises((PermissionError, ValueError)),
            ):
                self.capture(principal=principal)

    def test_old_brain_alias_needs_an_explicit_absolute_mapping_to_this_brain(self):
        for table in ('sessions', 'projects'):
            self.writer.execute(f"UPDATE {table} SET brain='brain'")
        with self.assertRaises(PermissionError):
            self.capture()
        mapped = self.collector(default_brain_aliases={'brain': self.brain.resolve()})
        self.assertEqual(self.capture(collector=mapped)['session']['brain'], 'brain')
        with self.assertRaises((PermissionError, ValueError)):
            self.capture(
                collector=self.collector(default_brain_aliases={'brain': self.other.resolve()})
            )
        with self.assertRaises(ValueError):
            self.collector(default_brain_aliases={'brain': Path('relative')})

    def test_session_without_project_must_be_requested_with_an_empty_project(self):
        self.writer.execute('UPDATE sessions SET project_id=NULL')
        context = self.capture(project_id='')
        self.assertIsNone(context['project'])
        self.assertEqual(context['project_files'], [])
        self.assertEqual(context['project_links'], [])
        with self.assertRaises((PermissionError, ValueError)):
            self.capture()

    def test_other_channels_archived_sessions_and_unknown_columns_are_refused(self):
        for channel in UNSUPPORTED_CHANNELS:
            self.writer.execute('UPDATE sessions SET channel=?', (channel,))
            with self.subTest(channel=channel), self.assertRaises(ValueError):
                self.capture()
        self.writer.execute("UPDATE sessions SET channel='web',archived=1")
        with self.assertRaises(ValueError):
            self.capture()
        self.writer.execute('UPDATE sessions SET archived=0')
        self.writer.execute('ALTER TABLE sessions ADD COLUMN pinned_folder TEXT')
        self.writer.execute("UPDATE sessions SET pinned_folder='elsewhere'")
        with self.assertRaises(ValueError):
            self.capture()

    def test_latest_workflow_is_this_brains_newest_run_with_rowid_breaking_ties(self):
        runs = (
            ('older', self.brain, 'Older', 1),
            ('first', self.brain, 'First', 9),
            ('second', self.brain, 'Second', 9),
            ('other', self.other, 'PRIVATE OTHER', 999),
        )
        for identifier, brain, name, started_at in runs:
            insert_row(
                self.workflow_writer,
                'workflow_runs',
                id=identifier,
                brain=str(brain),
                slug='flow',
                name=name,
                started_at=started_at,
                status='done',
                input='PRIVATE INPUT',
                output='PRIVATE OUTPUT',
            )
        context = self.capture()
        newest = dict(
            id='second', brain=str(self.brain), name='Second', started_at=9.0, status='done'
        )
        self.assertEqual(context['latest_workflow'], newest)
        self.assertNotIn('PRIVATE', str(context))
        without_workflows = self.capture(collector=self.collector(workflow_db=None))
        self.assertIsNone(without_workflows['latest_workflow'])

    def test_view_in_place_of_a_table_or_a_missing_table_is_an_error_not_empty(self):
        self.writer.execute('ALTER TABLE projects RENAME TO projects_actual')
        self.writer.execute('CREATE VIEW projects AS SELECT * FROM projects_actual')
        with self.assertRaises(ValueError):
            self.capture()
        self.writer.execute('DROP VIEW projects')
        self.writer.execute('ALTER TABLE projects_actual RENAME TO projects')
        self.writer.execute('DROP TABLE session_links')
        with self.assertRaises(ValueError):
            self.capture()
        # The projection must not have recreated the dropped table.
        recreated = self.writer.execute(
            "SELECT name FROM sqlite_master WHERE name='session_links'"
        ).fetchone()
        self.assertIsNone(recreated)
        self.workflow_writer.execute('DROP TABLE workflow_runs')
        with self.assertRaises(ValueError):
            self.capture()

    def test_absent_or_garbage_database_file_leaves_the_folder_exactly_as_it_was(self):
        absent = self.root / 'not-created.db'
        entries_before = set(self.root.iterdir())
        with self.assertRaises(ValueError):
            self.capture(collector=self.collector(session_db=absent))
        self.assertEqual(entries_before, set(self.root.iterdir()))
        garbage = self.root / 'corrupt.db'
        garbage.write_bytes(b'not an SQLite database')
        entries_before = set(self.root.iterdir())
        with self.assertRaises(ValueError):
            self.capture(collector=self.collector(session_db=garbage))
        self.assertEqual(garbage.read_bytes(), b'not an SQLite database')
        self.assertEqual(entries_before, set(self.root.iterdir()))

    def test_relative_database_path_or_one_through_a_link_is_refused(self):
        with self.assertRaises(ValueError):
            self.collector(session_db=Path('relative.db'))
        linked_root = self.root / 'linked'
        link_result = make_link(linked_root, self.root)
        if link_result is not None:
            self.assertEqual(link_result.returncode, 0)
        with self.assertRaises(ValueError):
            self.capture(collector=self.collector(session_db=linked_root / 'sessions.db'))

    def test_sidecar_that_is_a_dangling_link_is_refused_before_sqlite_opens(self):
        copy_path = self.root / 'clone.db'
        with sqlite3.connect(copy_path) as copy_connection:
            self.writer.backup(copy_connection)
            copy_connection.execute('PRAGMA journal_mode=DELETE')
        source_connection = sqlite3.connect(copy_path, isolation_level=None)
        self.addCleanup(source_connection.close)
        source_connection.execute('SELECT id FROM sessions').fetchall()
        link_result = make_link(self.root / 'clone.db-wal', self.root / 'absent-sidecar-target')
        if link_result is not None:
            self.assertEqual(link_result.returncode, 0)
        with self.assertRaisesRegex(ValueError, 'linked_sql_context_path'):
            source = S.ExistingSQLiteSource(copy_path, source_connection, threading.RLock())
            self.capture_only_sessions(copy_path, source)

    def test_bad_value_types_infinity_and_secrets_are_errors_not_output(self):
        self.add_file()
        bad_instructions = (
            sqlite3.Binary(b'binary'),
            'Authorization: Bearer syntheticcredential123456789',
        )
        for instructions in bad_instructions:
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

    def test_integer_session_key_does_not_pass_for_the_string_id(self):
        self.writer.execute('DROP TABLE sessions')
        self.writer.execute(
            'CREATE TABLE sessions(id INTEGER PRIMARY KEY,brain TEXT,channel TEXT,'
            'engine TEXT,model TEXT,project_id TEXT,pinned_provider TEXT,'
            'pinned_model TEXT,archived INTEGER)'
        )
        self.writer.execute(
            "INSERT INTO sessions VALUES(1,?,'web',NULL,NULL,NULL,NULL,NULL,0)", (str(self.brain),)
        )
        with self.assertRaises(ValueError):
            self.capture(session_id='1', project_id='')

    def test_permission_error_on_stat_is_reported_without_the_private_path(self):
        real_stat = S._checked_stat

        def deny_sessions(path, **kwargs):
            if path == self.sessions:
                raise PermissionError('PRIVATE SOURCE PATH')
            return real_stat(path, **kwargs)

        with patch.object(S, '_checked_stat', side_effect=deny_sessions):
            with self.assertRaises(Exception) as caught:
                self.capture()
        self.assertIsInstance(caught.exception, ValueError)
        self.assertNotIn('PRIVATE SOURCE PATH', str(caught.exception))

    def test_duplicate_file_entries_or_duplicate_session_rows_are_ambiguous(self):
        self.add_file()
        self.add_file('alias', path='notes/price.md')
        with self.assertRaises(ValueError):
            self.capture()
        self.writer.execute('DELETE FROM project_files')
        # Rebuild sessions as a keyless copy holding the same row twice.
        for statement in (
            'CREATE TABLE duplicate_sessions AS SELECT * FROM sessions',
            'INSERT INTO duplicate_sessions SELECT * FROM sessions',
            'DROP TABLE sessions',
            'ALTER TABLE duplicate_sessions RENAME TO sessions',
        ):
            self.writer.execute(statement)
        with self.assertRaises(ValueError):
            self.capture()

    def test_row_and_byte_limits_raise_instead_of_cutting_the_output(self):
        for number in range(3):
            self.add_file(f'file-{number}', path=f'notes/{number}.md')
        with patch.object(S, 'MAX_CONTEXT_ROWS', 2), self.assertRaises(ValueError):
            self.capture()
        self.writer.execute('UPDATE projects SET instructions=?', ('x' * 5000,))
        with patch.object(S, 'MAX_CONTEXT_BYTES', 1024), self.assertRaises(ValueError):
            self.capture()

    def test_redactor_that_edits_instructions_in_place_makes_the_capture_fail(self):
        def overwrite_instructions(payload):
            payload['project']['instructions'] = '[REDACTED]'
            return payload

        with self.assertRaisesRegex(ValueError, 'credential_bearing_sql_context'):
            self.capture(collector=self.collector(redactor=overwrite_instructions))

    def test_capture_reads_one_snapshot_while_another_writer_commits_midway(self):
        self.assertTrue(hasattr(S, 'ExistingSQLiteSource'), NO_SOURCE_CLASS)
        baseline = self.capture()
        host_writer = self.writer
        edited = False

        def commit_concurrent_edit():
            host_writer.execute('BEGIN IMMEDIATE')
            host_writer.execute("UPDATE projects SET instructions='new concurrent rule'")
            host_writer.execute(
                "INSERT INTO project_files VALUES('new','project-1','new.md','New',1,99)"
            )
            host_writer.execute('COMMIT')

        class EditAfterSessionLookup(sqlite3.Cursor):
            def execute(self, sql, *args, **kwargs):
                nonlocal edited
                outcome = super().execute(sql, *args, **kwargs)
                # Fire once, right after the projection has looked up the session row.
                if 'FROM main.sessions WHERE id' in sql and not edited:
                    commit_concurrent_edit()
                    edited = True
                return outcome

        class EditingConnection(sqlite3.Connection):
            def cursor(self, *args, **kwargs):
                return super().cursor(*args, **kwargs, factory=EditAfterSessionLookup)

        reader = sqlite3.connect(self.sessions, isolation_level=None, factory=EditingConnection)
        self.addCleanup(reader.close)
        reader.execute('SELECT id FROM sessions').fetchall()
        source = S.ExistingSQLiteSource(self.sessions, reader, threading.RLock())
        with forbid_new_connections():
            during_edit = self.capture(
                collector=self.collector(workflow_db=None, existing_sources={self.sessions: source})
            )
        self.assertTrue(edited)
        self.assertEqual(during_edit, baseline)
        later = self.capture()
        self.assertEqual(later['project']['instructions'], 'new concurrent rule')
        self.assertEqual(later['project_files'][0]['id'], 'new')

    def test_capturing_leaves_database_and_wal_bytes_and_folder_listing_unchanged(self):
        def digest(path):
            return hashlib.sha256(path.read_bytes()).hexdigest()

        tracked = [path for path in self.root.iterdir() if path.name.endswith(('.db', '-wal'))]
        digests_before = {path: digest(path) for path in tracked}
        files_before = names_in(self.root)
        with forbid_new_connections():
            self.capture()
        self.assertEqual(files_before, names_in(self.root))
        self.assertEqual(digests_before, {path: digest(path) for path in digests_before})

    def test_module_import_is_light_and_bad_dependencies_are_refused(self):
        child_script = CHILD_IMPORT_CHECK.format(server=repr(str(SERVER)))
        child = subprocess.run([sys.executable, '-c', child_script], capture_output=True)
        self.assertEqual(child.returncode, 0, child.stderr.decode('utf-8', errors='replace'))
        for bad_type in (None, Principal('owner', 'one', str(self.brain)), 1):
            with self.subTest(principal_type=bad_type), self.assertRaises(ValueError):
                self.collector(principal_type=bad_type)
        for bad_redactor in (None, 1):
            with self.subTest(redactor=bad_redactor), self.assertRaises(ValueError):
                self.collector(redactor=bad_redactor)

        async def coroutine_redactor(value):
            return value

        with self.assertRaises(ValueError):
            self.collector(redactor=coroutine_redactor)


if __name__ == '__main__':
    unittest.main()
