"""Schema version 17 (M8): the refinement ledger and imported candidates, added on top of 16.

- improvement_refinements holds one row per refinement step of a failure family within a
  cycle.
- improvement_imports keeps the items of an untrusted package as untested candidates.

Both tables are append-only: triggers reject any UPDATE or DELETE."""

_APPEND_ONLY = ('improvement_refinements', 'improvement_imports')
_HISTORY_ABORT = "BEGIN SELECT RAISE(ABORT,'immutable_improvement_history'); END"


def _create(table: str, *clauses: str) -> tuple[str, str]:
    return table, f'CREATE TABLE {table}(' + ','.join(clauses) + ')'


def _lock(table: str, event: str) -> tuple[str, str]:
    trigger = f'{table}_{event.lower()}'
    return trigger, f'CREATE TRIGGER {trigger} BEFORE {event} ON {table} {_HISTORY_ABORT}'


_OBJECTS = (
    _create(
        'improvement_refinements',
        'id TEXT PRIMARY KEY',
        'brain_id TEXT NOT NULL',
        'family TEXT NOT NULL',
        'cycle TEXT NOT NULL',
        'step INTEGER NOT NULL CHECK(step>0)',
        'changed INTEGER NOT NULL CHECK(changed IN (0,1))',
        'evidence_ref TEXT NOT NULL',
        'owner_assigned INTEGER NOT NULL CHECK(owner_assigned IN (0,1))',
        'actor TEXT NOT NULL',
        'created_at REAL NOT NULL',
        'UNIQUE(id,brain_id)',
        'UNIQUE(brain_id,family,cycle,step)',
    ),
    _create(
        'improvement_imports',
        'id TEXT PRIMARY KEY',
        'brain_id TEXT NOT NULL',
        'package_hash TEXT NOT NULL',
        'position INTEGER NOT NULL',
        'item_json TEXT NOT NULL',
        'actor TEXT NOT NULL',
        'created_at REAL NOT NULL',
        'UNIQUE(id,brain_id)',
        'UNIQUE(brain_id,package_hash,position)',
    ),
    *(_lock(table, event) for table in _APPEND_ONLY for event in ('UPDATE', 'DELETE')),
)

SCHEMA = tuple(sql for _, sql in _OBJECTS)
_NAMES = tuple(name for name, _ in _OBJECTS)
_EXPECTED = dict(_OBJECTS)
_LOOKUP = 'SELECT name,sql FROM sqlite_master WHERE name IN ({})'.format(
    ','.join('?' * len(_NAMES))
)


def _present(db) -> dict:
    """Name to SQL of every object of this schema already present in the database."""
    return dict(db.execute(_LOOKUP, _NAMES).fetchall())


def _schema_error(code: str) -> Exception:
    from improvement_store import SchemaError

    return SchemaError(code)


def assert_absent(db) -> None:
    if _present(db):
        raise _schema_error('unexpected_library_schema')


def assert_installed(db) -> None:
    if _present(db) != _EXPECTED:
        raise _schema_error('library_schema_changed')


def migrate(db) -> None:
    """Add the version-17 objects inside the caller's transaction on a version-16 database."""
    row = db.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    at_sixteen = bool(row) and row[0] == 16
    if not (db.in_transaction and at_sixteen):
        raise _schema_error('library_migration_requires_owned_sixteen_transaction')
    assert_absent(db)
    for sql in SCHEMA:
        db.execute(sql)
    assert_installed(db)
    if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise _schema_error('library_migration_foreign_key_violation')
