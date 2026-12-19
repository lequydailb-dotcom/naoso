"""Semantic SQL inputs, read only, for one specifically authorized ordinary web session.

What this component certifies is not a complete prompt. Coding-folder bindings sit in coding.json
and adaptive routing in settings or runtime state, both outside these SQL databases, so the host
that composes the prompt must observe and refuse unsupported variants there itself. The principal
type and the credential redactor are trusted dependencies the host MUST pass in, which keeps an
import of this module from importing config, creating runtime folders or migrating databases.

"Read only" covers the logical data of the database and its WAL: no application or schema write
happens. SQLite's own reader coordination may still touch an SHM file that already exists. A
WAL-mode database whose sidecars are missing, or a rollback journal that is not empty, is refused
before anything is read. Every source needs the host's concrete, already initialized native
connection together with the lock it uses for every mutation and close; this module never opens
a source SQLite connection of its own.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import sqlite3
from inspect import isasyncgenfunction, iscoroutinefunction
from math import isfinite
from pathlib import Path
from stat import S_ISDIR, S_ISLNK, S_ISREG
from threading import Lock, RLock

MAX_CONTEXT_ROWS = 1000
MAX_CONTEXT_BYTES = 1024 * 1024
_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$')
_SESSION_FIELDS = (
    'id',
    'brain',
    'channel',
    'engine',
    'model',
    'project_id',
    'pinned_provider',
    'pinned_model',
    'archived',
)
_PROJECT_FIELDS = ('id', 'brain', 'name', 'instructions')
_WORKFLOW_FIELDS = ('id', 'brain', 'name', 'started_at', 'status')
# Columns a table may have beyond the ones read. Anything else means a schema this module was
# never reviewed against, and capture refuses it.
_SESSION_COLUMNS = {
    *_SESSION_FIELDS,
    'title',
    'cli_session_id',
    'codex_thread_id',
    'created_at',
    'updated_at',
    'msg_count',
    'parent_session_id',
    'compact_summary',
    'compact_count',
    'last_input_tokens',
    'thread_rotated_msg',
    'pinned',
    'gemini_session_id',
    'grok_session_id',
    'web_thread_id',
}
_PROJECT_COLUMNS = {*_PROJECT_FIELDS, 'icon', 'pinned', 'created_at', 'updated_at'}
_WORKFLOW_COLUMNS = {
    *_WORKFLOW_FIELDS,
    'slug',
    'session_id',
    'source',
    'input',
    'finished_at',
    'steps_json',
    'output',
    'error',
    'task_id',
}
_LINK_FIELDS = ('id', 'url', 'label', 'pinned', 'added_at')
_FILE_FIELDS = ('id', 'path', 'name', 'pinned', 'added_at')
# Inventory table -> (parent column, whether its rows are links rather than files).
_INVENTORIES = (
    ('project_files', 'project_id', False),
    ('project_links', 'project_id', True),
    ('session_files', 'session_id', False),
    ('session_links', 'session_id', True),
)
_KNOWN_TABLES = ('sessions', 'projects', 'workflow_runs', *(row[0] for row in _INVENTORIES))
_LOCK_TYPES = tuple(type(factory()) for factory in (Lock, RLock))
_WORKFLOW_STATUSES = {'running', 'done', 'error', 'waiting'}

_DATABASE_LIST = 'PRAGMA database_list'
_MASTER_ROW = 'SELECT name,type,sql FROM main.sqlite_master WHERE name=? COLLATE NOCASE LIMIT 2'
_SESSION_ROW = 'SELECT %s FROM main.sessions WHERE id=? LIMIT 2' % ','.join(_SESSION_FIELDS)
_PROJECT_ROW = 'SELECT %s FROM main.projects WHERE id=? LIMIT 2' % ','.join(_PROJECT_FIELDS)
_LATEST_WORKFLOW = (
    'SELECT %s FROM main.workflow_runs WHERE brain=? ORDER BY started_at DESC,rowid DESC LIMIT 1'
    % ','.join(_WORKFLOW_FIELDS)
)
_WORKFLOW_BY_ID = 'SELECT id FROM main.workflow_runs WHERE id=? LIMIT 2'


def _inventory_fields(links: bool) -> tuple:
    return _LINK_FIELDS if links else _FILE_FIELDS


def _table_info(table: str) -> str:
    return 'PRAGMA main.table_xinfo("%s")' % table


def _inventory_query(table: str, parent: str, links: bool) -> str:
    return (
        'SELECT %s FROM main.%s WHERE %s=? ' % (','.join(_inventory_fields(links)), table, parent)
        + 'ORDER BY pinned DESC, added_at DESC, rowid DESC LIMIT ?'
    )


# The only statements the read facade lets through, each one a literal of this module.
_READ_STATEMENTS = frozenset(
    {
        _DATABASE_LIST,
        _MASTER_ROW,
        _SESSION_ROW,
        _PROJECT_ROW,
        _LATEST_WORKFLOW,
        _WORKFLOW_BY_ID,
        *map(_table_info, _KNOWN_TABLES),
        *(_inventory_query(*row) for row in _INVENTORIES),
    }
)


class _ScopeError(PermissionError):
    """An authenticated scope mismatch, as opposed to a filesystem access error."""


def _insufficient(reason: str):
    raise ValueError('insufficient_source: ' + reason)


@dataclasses.dataclass(frozen=True)
class ExistingSQLiteSource:
    """A source the host owns: its real, already initialized connection and its lock.

    The lock has to be the one every mutation and close goes through. A connection a request
    opens on demand gives no guarantee about the lifetime of an existing source.
    """

    path: Path  # the database file, absolute
    connection: sqlite3.Connection  # the host's live connection to that file
    lock: object  # threading lock held around every mutation and close

    def __post_init__(self) -> None:
        _path(self.path)
        usable = isinstance(self.connection, sqlite3.Connection)
        if not (usable and isinstance(self.lock, _LOCK_TYPES)):
            raise ValueError('invalid_existing_sqlite_source')


class _FetchedRows:
    """Rows already fetched, handed out through the two cursor reads callers use."""

    def __init__(self, rows) -> None:
        self._rows = rows
        self._position = 0

    def fetchall(self) -> list:
        return self.fetchmany(len(self._rows))

    def fetchmany(self, count) -> list:
        start = self._position
        batch = self._rows[start : start + count]
        self._position = start + len(batch)
        return batch


class _SelectOnly:
    """Runs only this module's literal SELECT and schema statements; no native write API."""

    def __init__(self, db) -> None:
        self._db = db

    def execute(self, statement, parameters=()) -> _FetchedRows:
        if statement not in _READ_STATEMENTS:
            raise ValueError('unsupported_sql_context_query')
        cur = self._db.cursor()
        try:
            cur.row_factory = sqlite3.Row
            cur.execute(statement, parameters)
            return _FetchedRows(cur.fetchall())
        finally:
            cur.close()


def _has_control(value: str, multiline: bool) -> bool:
    allowed = '\r\n\t' if multiline else ''
    return any(ord(char) < 32 and char not in allowed for char in value) or '\x7f' in value


def _accept(value, acceptable, error: str):
    """`value` itself when it is `acceptable`, else ValueError(`error`)."""
    if not acceptable:
        raise ValueError(error)
    return value


def _text(value, maximum=8192, *, empty=False, multiline=False, nullable=False) -> str | None:
    if nullable and value is None:
        return None
    # Checked in this order on purpose: encoding a string with a lone surrogate raises, and that
    # must only be reached once the value is known to be a non-blank string.
    valid = (
        isinstance(value, str)
        and (empty or value.strip())
        and len(value.encode('utf-8')) <= maximum
        and not _has_control(value, multiline)
    )
    return _accept(value, valid, 'insufficient_source: invalid_sql_context_text')


def _identifier(value) -> str:
    well_formed = isinstance(value, str) and _ID.fullmatch(value)
    return _accept(value, well_formed, 'invalid_sql_context_identifier')


def _number(value) -> float:
    usable = type(value) in (int, float) and isfinite(value) and value >= 0
    return _accept(value, usable, 'insufficient_source: invalid_sql_context_number')


def _boolean_integer(value) -> int:
    usable = type(value) is int and value in (0, 1)
    return _accept(value, usable, 'insufficient_source: invalid_sql_context_flag')


def _path(value) -> Path:
    usable = isinstance(value, Path) and value.is_absolute() and '..' not in value.parts
    return _accept(value, usable, 'invalid_sql_context_path')


def _is_link(info) -> bool:
    # A symlink, or a Windows reparse point (FILE_ATTRIBUTE_REPARSE_POINT).
    return S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _checked_stat(path, *, optional=False) -> os.stat_result | None:
    """lstat of `path` after checking every ancestor from the root down: no links, only folders.

    With `optional`, a missing leaf (and only the leaf) gives None instead of an error.
    """
    info = None
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            if optional and component == path:
                return None
            raise
        if _is_link(info):
            _insufficient('linked_sql_context_path')
        if component != path and not S_ISDIR(info.st_mode):
            _insufficient('invalid_sql_context_parent')
    return info


def _canonical_root(path) -> Path:
    checked = _path(path)
    try:
        info = _checked_stat(checked)
        canonical = checked.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError('invalid_sql_context_brain') from None
    if checked != canonical or not S_ISDIR(info.st_mode):
        raise ValueError('invalid_sql_context_brain')
    return canonical


def _sidecars(path) -> dict:
    """lstat of the -wal, -shm and -journal files next to `path`, None for those absent."""
    found = {}
    for suffix in ('-wal', '-shm', '-journal'):
        info = _checked_stat(path.with_name(path.name + suffix), optional=True)
        if info is not None and not S_ISREG(info.st_mode):
            _insufficient('nonregular_sql_context_sidecar')
        found[suffix] = info
    return found


def _read_header(path, expected) -> bytes:
    """The first 100 bytes, read through a descriptor proven to be the same file as `expected`."""
    flags = os.O_RDONLY
    for optional_flag in ('O_BINARY', 'O_NOFOLLOW', 'O_NONBLOCK'):
        flags |= getattr(os, optional_flag, 0)
    with os.fdopen(os.open(path, flags), 'rb') as handle:
        opened = os.fstat(handle.fileno())
        same = (opened.st_dev, opened.st_ino) == (expected.st_dev, expected.st_ino)
        if not (S_ISREG(opened.st_mode) and same):
            _insufficient('sql_context_database_replaced')
        return handle.read(100)


def _database_identity(path) -> tuple:
    info = _checked_stat(path)
    if not S_ISREG(info.st_mode):
        _insufficient('nonregular_sql_context_database')
    # SQLite may read live WAL sidecars, so a linked or reparse sidecar is never followed.
    sidecars = _sidecars(path)
    journal = sidecars['-journal']
    if journal is not None and journal.st_size > 0:
        _insufficient('sql_context_hot_journal')
    # Even mode=ro can create reader sidecars. The persistent header keeps saying WAL after the
    # last writer closed and removed both sidecars, so looking only for a non-empty -wal file
    # would miss a perfectly ordinary closed database.
    header = _read_header(path, info)
    after = _checked_stat(path)
    if (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino):
        _insufficient('sql_context_database_replaced')
    versions = header[18:20]
    if len(header) != 100 or header[:16] != b'SQLite format 3\x00':
        _insufficient('unsupported_sql_context_header')
    if versions not in (b'\x01\x01', b'\x02\x02'):
        _insufficient('unsupported_sql_context_header')
    wal = versions == b'\x02\x02' or any(sidecars[key] is not None for key in ('-wal', '-shm'))
    if wal and (sidecars['-wal'] is None or sidecars['-shm'] is None):
        _insufficient('sql_context_wal_sidecars_required')
    # Content and mtime are left out on purpose: live WAL commits and checkpoints do not replace
    # the database, and unrelated message inserts carry no semantic change.
    return info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', None), wal


def _main_file_matches(facade, expected: Path) -> bool:
    attached = facade.execute(_DATABASE_LIST).fetchall()
    main = [row['file'] for row in attached if row['name'] == 'main']
    if len(main) != 1:
        return False
    name = main[0]
    return isinstance(name, str) and bool(name) and Path(name) == expected


# Failures that only mean the source could not be read right now.
_UNAVAILABLE = (sqlite3.Error, OSError, UnicodeError, RuntimeError)


@contextlib.contextmanager
def _existing_reader(source):
    """A select-only reader inside one read transaction on the host's own connection.

    The database must be the very file the source names, before and after the body runs. Read
    errors, including those raised by the body, become `sql_context_unavailable`; a scope error
    passes through untouched, and the transaction is always rolled back.
    """
    db = source.connection
    in_read = False
    try:
        before = _database_identity(source.path)
        if db.in_transaction:
            raise ValueError('sql_context_transaction_active')
        reader = _SelectOnly(db)
        if not _main_file_matches(reader, source.path):
            raise ValueError('sql_context_connection_mismatch')
        db.execute('BEGIN')
        in_read = True
        yield reader
        if before != _database_identity(source.path):
            _insufficient('sql_context_database_replaced')
    except _ScopeError:
        raise
    except _UNAVAILABLE:
        raise ValueError('insufficient_source: sql_context_unavailable') from None
    finally:
        if in_read:
            try:
                db.rollback()
            except sqlite3.Error:
                raise ValueError('insufficient_source: sql_context_rollback_unavailable') from None


def _schema(db, table, required, allowed):
    found = db.execute(_MASTER_ROW, (table,)).fetchall()
    if len(found) != 1:
        _insufficient('unsupported_sql_context_schema')
    definition = found[0]
    sql = definition['sql']
    plain_table = definition['name'] == table and definition['type'] == 'table'
    if not (plain_table and isinstance(sql, str)) or re.match(r'\s*CREATE\s+VIRTUAL\b', sql, re.I):
        _insufficient('unsupported_sql_context_schema')
    columns = db.execute(_table_info(table)).fetchall()
    names = {column['name'] for column in columns}
    hidden = any(column['hidden'] != 0 for column in columns)
    if hidden or not set(required) <= names or not names <= set(allowed):
        _insufficient('unsupported_sql_context_schema')


def _one(db, sql, parameters):
    found = db.execute(sql, parameters).fetchmany(2)
    if len(found) == 1:
        return dict(found[0])
    _insufficient('missing_or_ambiguous_sql_context')


def _inventory_columns(parent: str, links: bool) -> set:
    return {*_inventory_fields(links), parent}


def _is_sync_callable(candidate) -> bool:
    if not callable(candidate):
        return False
    asynchronous = (
        iscoroutinefunction(candidate)
        or isasyncgenfunction(candidate)
        or iscoroutinefunction(getattr(candidate, '__call__', None))
    )
    return not asynchronous


def _lock_order(path) -> tuple:
    # Case-folded first, so the order is the same whatever case a path was spelled in.
    return str(path).casefold(), str(path)


class SQLiteContextProjection:
    """A callable the host creates; no database, dependency or alias rule comes from a client."""

    def __init__(
        self,
        session_db: Path,
        workflow_db: Path | None = None,
        *,
        default_brain_aliases=None,
        existing_sources=None,
        principal_type,
        redactor,
    ):
        if not (isinstance(principal_type, type) and _is_sync_callable(redactor)):
            raise ValueError('host_sql_context_dependencies_required')
        self.session_db = _path(session_db)
        self.workflow_db = None if workflow_db is None else _path(workflow_db)
        self.principal_type = principal_type
        self.redactor = redactor
        given = {} if existing_sources is None else existing_sources
        if not isinstance(given, dict):
            raise ValueError('invalid_existing_sqlite_sources')
        for location, source in given.items():
            _path(location)
            ours = location in (self.session_db, self.workflow_db)
            if not ours or type(source) is not ExistingSQLiteSource or source.path != location:
                raise ValueError('invalid_existing_sqlite_sources')
        self.existing_sources = dict(given)
        aliases = {} if default_brain_aliases is None else default_brain_aliases
        if not isinstance(aliases, dict) or not set(aliases) <= {'brain'}:
            raise ValueError('invalid_sql_context_brain_aliases')
        self.aliases = {name: _canonical_root(target) for name, target in aliases.items()}

    def _principal(self, principal) -> Path:
        brain_id = getattr(principal, 'brain_id', None)
        owner_id = getattr(principal, 'id', None)
        is_owner = (
            type(principal) is self.principal_type
            and getattr(principal, 'kind', None) == 'owner'
            and isinstance(owner_id, str)
            and principal.id.strip()
        )
        if not is_owner or not isinstance(brain_id, str):
            raise PermissionError('owner_required')
        brain_root = _canonical_root(Path(brain_id))
        if principal.brain_id != str(brain_root):
            raise PermissionError('canonical_brain_required')
        return brain_root

    def _ownership(self, owner_text, brain_root):
        _text(owner_text)
        if owner_text == str(brain_root):
            return
        alias = self.aliases.get(owner_text)
        if alias is None or _canonical_root(alias) != brain_root:
            raise _ScopeError('sql_context_cross_brain')

    @staticmethod
    def _assets(sessions, table, parent, identifier, *, links=False):
        columns = _inventory_columns(parent, links)
        _schema(sessions, table, columns, columns)
        query = _inventory_query(table, parent, links)
        found = sessions.execute(query, (identifier, MAX_CONTEXT_ROWS + 1)).fetchall()
        if len(found) > MAX_CONTEXT_ROWS:
            _insufficient('sql_context_inventory_too_large')
        ref_field, label_field = ('url', 'label') if links else ('path', 'name')
        inventory, seen_ids, seen_refs = [], set(), set()
        for row in found:
            entry = dict(row)
            _identifier(entry['id'])
            ref = _text(entry[ref_field])
            _text(entry[label_field], 4000, empty=True, nullable=links)
            _boolean_integer(entry['pinned'])
            _number(entry['added_at'])
            # File paths compare without case; link URLs compare exactly.
            ref_key = ref if links else ref.casefold()
            if entry['id'] in seen_ids or ref_key in seen_refs:
                _insufficient('duplicate_sql_context_membership')
            seen_ids.add(entry['id'])
            seen_refs.add(ref_key)
            inventory.append(entry)
        return inventory

    def _open_readers(self, stack: contextlib.ExitStack) -> dict:
        """Hold every source lock (each once, in a stable order), then open one reader per path."""
        paths = list(dict.fromkeys(p for p in (self.session_db, self.workflow_db) if p is not None))
        if not all(path in self.existing_sources for path in paths):
            raise ValueError('sql_context_lifetime_required')
        held = set()
        for path in sorted(paths, key=_lock_order):
            lock = self.existing_sources[path].lock
            if id(lock) in held:
                continue
            stack.enter_context(lock)
            held.add(id(lock))
        return {
            path: stack.enter_context(_existing_reader(self.existing_sources[path]))
            for path in paths
        }

    def _session(self, sessions, session_id, project_id, brain_root):
        session = _one(sessions, _SESSION_ROW, (session_id,))
        _identifier(session['id'])
        self._ownership(session['brain'], brain_root)
        if session['channel'] != 'web' or _boolean_integer(session['archived']) != 0:
            raise ValueError('unsupported_trial_surface')
        for name in ('engine', 'model', 'pinned_provider', 'pinned_model'):
            _text(session[name], 512, empty=True, nullable=True)
        stored_project = session['project_id']
        if stored_project not in (None, ''):
            _identifier(stored_project)
        if (stored_project or '') != project_id:
            raise _ScopeError('sql_context_project_mismatch')
        return session

    def _project(self, sessions, project_id, brain_root):
        project = _one(sessions, _PROJECT_ROW, (project_id,))
        _identifier(project['id'])
        self._ownership(project['brain'], brain_root)
        _text(project['name'], 4000)
        _text(project['instructions'], MAX_CONTEXT_BYTES, empty=True, multiline=True, nullable=True)
        return project

    def _latest_workflow(self, runs, brain_root):
        found = runs.execute(_LATEST_WORKFLOW, (str(brain_root),)).fetchall()
        if not found:
            return None
        latest = dict(found[0])
        _identifier(latest['id'])
        self._ownership(latest['brain'], brain_root)
        _text(latest['name'], 4000, empty=True)
        _number(latest['started_at'])
        if latest['status'] not in _WORKFLOW_STATUSES:
            _insufficient('unsupported_workflow_status')
        _one(runs, _WORKFLOW_BY_ID, (latest['id'],))
        return latest

    def capture(self, principal, session_id, project_id='') -> dict:
        brain_root = self._principal(principal)
        _identifier(session_id)
        if project_id != '':
            _identifier(project_id)
        with contextlib.ExitStack() as stack:
            readers = self._open_readers(stack)
            sessions = readers[self.session_db]
            runs = None if self.workflow_db is None else readers[self.workflow_db]
            _schema(sessions, 'sessions', _SESSION_FIELDS, _SESSION_COLUMNS)
            _schema(sessions, 'projects', _PROJECT_FIELDS, _PROJECT_COLUMNS)
            # An empty inventory still has to be seen, never inferred from a table missing in an
            # old or damaged database.
            for table, parent, links in _INVENTORIES:
                columns = _inventory_columns(parent, links)
                _schema(sessions, table, columns, columns)
            if runs is not None:
                _schema(runs, 'workflow_runs', _WORKFLOW_FIELDS, _WORKFLOW_COLUMNS)
            session = self._session(sessions, session_id, project_id, brain_root)
            project, project_files, project_links = None, [], []
            if project_id:
                project = self._project(sessions, project_id, brain_root)
                project_files = self._assets(sessions, 'project_files', 'project_id', project_id)
                project_links = self._assets(
                    sessions, 'project_links', 'project_id', project_id, links=True
                )
            session_files = self._assets(sessions, 'session_files', 'session_id', session_id)
            session_links = self._assets(
                sessions, 'session_links', 'session_id', session_id, links=True
            )
            latest = None if runs is None else self._latest_workflow(runs, brain_root)
            captured = dict(
                version=1,
                session=session,
                project=project,
                project_files=project_files,
                project_links=project_links,
                session_files=session_files,
                session_links=session_links,
                latest_workflow=latest,
            )
            encoded = json.dumps(
                captured, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
            ).encode('utf-8')
            if len(encoded) > MAX_CONTEXT_BYTES:
                _insufficient('sql_context_too_large')
            # The host redactor must refuse a capture whose meaning it would change. It gets an
            # independent JSON copy, so an in-place implementation can neither alter both sides
            # of the comparison nor rewrite the captured owner rules.
            if self.redactor(json.loads(encoded)) != captured:
                _insufficient('credential_bearing_sql_context')
            return captured

    __call__ = capture
