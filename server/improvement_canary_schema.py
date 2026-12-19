"""Version 12: canary observation and conditional activation grants (M3), purely added on top of
version 11.

- improvement_canaries: one partial allocation per activation; the session's bucket picks the arm.
- improvement_canary_exposures: one row per (activation, session, message) in which a covered skill
  was read while the canary ran, for both arms, so the control group has the same eligibility.
- improvement_canary_verdicts: the owner's explicit verdicts on exposures; emoji reactions never
  end up here.
- improvement_auto_scopes: owner grants that let a qualified candidate open a canary by itself in
  one target and scope; revoking one stops new automatic canaries and leaves accepted ones as they
  are.

Statements are assembled from their clauses; the SQL they produce is fixed, because installed
databases are compared against it."""

_CANARIES = 'improvement_canaries'
_EXPOSURES = 'improvement_canary_exposures'
_VERDICTS = 'improvement_canary_verdicts'
_AUTO_SCOPES = 'improvement_auto_scopes'
_FROZEN = 'immutable_improvement_history'
_ALLOCATION = 'allocation_pct INTEGER NOT NULL CHECK(allocation_pct BETWEEN 1 AND 99)'
_GENERATION = 'generation INTEGER NOT NULL CHECK(generation>0)'
_MESSAGE_KEY = 'PRIMARY KEY(activation_id,session_id,message_id)'


def _create(table: str, *clauses: str) -> str:
    return f'CREATE TABLE {table}({",".join(clauses)})'


def _before(trigger: str, event: str, table: str, when: str, code: str) -> str:
    condition = f'WHEN {when} ' if when else ''
    return (
        f'CREATE TRIGGER {trigger} BEFORE {event} ON {table} '
        f"{condition}BEGIN SELECT RAISE(ABORT,'{code}'); END"
    )


def _any(*conditions: str) -> str:
    return ' OR '.join(conditions)


def _changed(*columns: str) -> str:
    """True when an UPDATE touches any of `columns` (NULL-safe comparison)."""
    return _any(*(f'NEW.{column} IS NOT OLD.{column}' for column in columns))


def _append_only(trigger_prefix: str, table: str) -> tuple:
    """Rows of `table` can be neither updated nor deleted once written."""
    return (
        _before(f'{trigger_prefix}_update', 'UPDATE', table, '', _FROZEN),
        _before(f'{trigger_prefix}_delete', 'DELETE', table, '', _FROZEN),
    )


SCHEMA = (
    _create(
        _CANARIES,
        'activation_id TEXT PRIMARY KEY',
        'brain_id TEXT NOT NULL',
        _ALLOCATION,
        'salt TEXT NOT NULL',
        'started_at REAL NOT NULL',
        "state TEXT NOT NULL CHECK(state IN ('canary','promoted','ended'))",
        'reason TEXT NOT NULL',
        _GENERATION,
        'updated_at REAL NOT NULL',
        'UNIQUE(activation_id,brain_id)',
        'FOREIGN KEY(activation_id,brain_id) REFERENCES improvement_activations(id,brain_id)',
    ),
    _before(
        'improvement_canary_insert',
        'INSERT',
        _CANARIES,
        "NEW.state<>'canary' OR NEW.generation<>1",
        'canary_must_start_running',
    ),
    # A running canary moves once, to promoted or ended, keeping its allocation and identity.
    _before(
        'improvement_canary_update',
        'UPDATE',
        _CANARIES,
        _any(
            "OLD.state<>'canary'",
            "NEW.state NOT IN ('promoted','ended')",
            'NEW.generation<>OLD.generation+1',
            _changed('activation_id', 'brain_id', 'allocation_pct', 'salt', 'started_at'),
        ),
        'canary_transition_invalid',
    ),
    _before('improvement_canary_delete', 'DELETE', _CANARIES, '', _FROZEN),
    _create(
        _EXPOSURES,
        'activation_id TEXT NOT NULL',
        'brain_id TEXT NOT NULL',
        'session_id TEXT NOT NULL',
        'message_id INTEGER NOT NULL CHECK(message_id>0)',
        "arm TEXT NOT NULL CHECK(arm IN ('canary','control'))",
        'content_hash TEXT NOT NULL',
        'at REAL NOT NULL',
        _MESSAGE_KEY,
        f'FOREIGN KEY(activation_id,brain_id) REFERENCES {_CANARIES}(activation_id,brain_id)',
    ),
    *_append_only('improvement_canary_exposure', _EXPOSURES),
    _create(
        _VERDICTS,
        'activation_id TEXT NOT NULL',
        'brain_id TEXT NOT NULL',
        'session_id TEXT NOT NULL',
        'message_id INTEGER NOT NULL',
        "verdict TEXT NOT NULL CHECK(verdict IN ('pass','fail'))",
        'reason TEXT NOT NULL',
        'actor TEXT NOT NULL',
        'at REAL NOT NULL',
        _MESSAGE_KEY,
        'FOREIGN KEY(activation_id,session_id,message_id) REFERENCES '
        f'{_EXPOSURES}(activation_id,session_id,message_id)',
    ),
    *_append_only('improvement_canary_verdict', _VERDICTS),
    _create(
        _AUTO_SCOPES,
        'id TEXT PRIMARY KEY',
        'brain_id TEXT NOT NULL',
        'target_id TEXT NOT NULL',
        'scope_hash TEXT NOT NULL',
        'selector_json TEXT NOT NULL',
        "surface TEXT NOT NULL CHECK(surface='skill_body')",
        _ALLOCATION,
        "status TEXT NOT NULL CHECK(status IN ('active','revoked'))",
        _GENERATION,
        'granted_by TEXT NOT NULL',
        'granted_at REAL NOT NULL',
        'revoked_at REAL',
        'UNIQUE(id,brain_id)',
        "CHECK((status='active' AND generation=1 AND revoked_at IS NULL) OR "
        "(status='revoked' AND generation=2 AND revoked_at IS NOT NULL))",
        'FOREIGN KEY(target_id,brain_id) REFERENCES improvement_targets(id,brain_id)',
    ),
    f'CREATE UNIQUE INDEX improvement_auto_scope_live ON {_AUTO_SCOPES}'
    "(brain_id,target_id,scope_hash) WHERE status='active'",
    # Revoking is the one change a grant allows; everything it granted stays as it was.
    _before(
        'improvement_auto_scope_update',
        'UPDATE',
        _AUTO_SCOPES,
        _any(
            "OLD.status<>'active'",
            "NEW.status<>'revoked'",
            _changed(
                'id',
                'brain_id',
                'target_id',
                'scope_hash',
                'selector_json',
                'allocation_pct',
                'granted_by',
                'granted_at',
            ),
        ),
        'auto_scope_transition_invalid',
    ),
    _before('improvement_auto_scope_delete', 'DELETE', _AUTO_SCOPES, '', _FROZEN),
)


def _object_name(statement: str) -> str:
    """The table, trigger or index a CREATE statement makes (`CREATE UNIQUE INDEX` included)."""
    words = statement.split()[1:]
    if words[0] not in ('TABLE', 'TRIGGER', 'INDEX'):
        words = words[1:]
    return words[1].partition('(')[0]


_NAMES = tuple(map(_object_name, SCHEMA))
_EXPECTED = dict(zip(_NAMES, SCHEMA))


def _installed(connection) -> dict:
    marks = ','.join('?' for _ in _NAMES)
    query = f'SELECT name,sql FROM sqlite_master WHERE name IN ({marks})'
    return {name: sql for name, sql in connection.execute(query, _NAMES)}


def assert_absent(connection) -> None:
    from improvement_store import SchemaError

    if len(_installed(connection)) > 0:
        raise SchemaError('unexpected_canary_schema')


def assert_installed(connection) -> None:
    from improvement_store import SchemaError

    found = _installed(connection)
    if found != _EXPECTED:
        raise SchemaError('canary_schema_changed')


def migrate(connection) -> None:
    """Install version 12 inside the caller's open transaction on a version 11 database."""
    from improvement_store import SchemaError

    row = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    owned_eleven = connection.in_transaction and row and row[0] == 11
    if not owned_eleven:
        raise SchemaError('canary_migration_requires_owned_eleven_transaction')
    assert_absent(connection)
    for statement in SCHEMA:
        connection.execute(statement)
    assert_installed(connection)
    violation = connection.execute('PRAGMA foreign_key_check').fetchone()
    if violation:
        raise SchemaError('canary_migration_foreign_key_violation')
