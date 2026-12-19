"""Frozen inputs and qualification bookkeeping, kept in the shared improvement database (M1).

Statements are composed from their clauses; the produced SQL text is fixed because installed
databases are compared against it."""

_BRAIN = 'brain_id TEXT NOT NULL'
_MANIFEST_UNIQUE = ('UNIQUE(brain_id,manifest_hash)', 'UNIQUE(id,brain_id)')
_CASE_KEY = 'case_set_id TEXT NOT NULL,case_id TEXT NOT NULL,brain_id TEXT NOT NULL'
_CASE_REF = 'FOREIGN KEY(case_set_id,case_id,brain_id) REFERENCES improvement_cases(case_set_id,id,brain_id)'
_CASE_SET_REF = 'FOREIGN KEY(case_set_id,brain_id) REFERENCES improvement_case_sets(id,brain_id)'
_PIN_ABORT = "BEGIN SELECT RAISE(ABORT,'immutable_qualification_pin'); END"

# A reservation may only move from reserved to consumed, stamping consumed_at and nothing else.
_PIN_CHANGED = ' OR '.join(
    (
        "OLD.status!='reserved'",
        "NEW.status!='consumed'",
        'NEW.id!=OLD.id',
        'NEW.brain_id!=OLD.brain_id',
        'NEW.case_set_id!=OLD.case_set_id',
        'NEW.pins_hash!=OLD.pins_hash',
        'NEW.pins_json!=OLD.pins_json',
        'NEW.created_at!=OLD.created_at',
        'NEW.consumed_at IS NULL',
    )
)


def _create(table: str, *clauses: str) -> str:
    return 'CREATE TABLE ' + table + '(' + ','.join(clauses) + ')'


def _guard(trigger: str, event: str, condition: str = '') -> str:
    when = f'WHEN {condition} ' if condition else ''
    return (
        f'CREATE TRIGGER {trigger} BEFORE {event} ON improvement_qualification {when}{_PIN_ABORT}'
    )


SCHEMA: tuple[str, ...] = (
    _create(
        'improvement_contracts',
        'id TEXT PRIMARY KEY',
        _BRAIN,
        'manifest_hash TEXT NOT NULL',
        'contract_json TEXT NOT NULL',
        'created_at REAL NOT NULL',
        *_MANIFEST_UNIQUE,
    ),
    _create(
        'improvement_snapshots',
        'id TEXT PRIMARY KEY',
        _BRAIN,
        'manifest_hash TEXT NOT NULL',
        'manifest_json TEXT NOT NULL',
        'source_hash TEXT NOT NULL',
        'fixture_hash TEXT NOT NULL',
        "status TEXT NOT NULL CHECK(status IN ('sufficient','insufficient_source'))",
        'created_at REAL NOT NULL',
        *_MANIFEST_UNIQUE,
    ),
    _create(
        'improvement_case_sets',
        'id TEXT PRIMARY KEY',
        _BRAIN,
        'manifest_hash TEXT NOT NULL',
        'manifest_json TEXT NOT NULL',
        'created_at REAL NOT NULL',
        *_MANIFEST_UNIQUE,
    ),
    _create(
        'improvement_cases',
        'case_set_id TEXT NOT NULL',
        'id TEXT NOT NULL',
        _BRAIN,
        "split TEXT NOT NULL CHECK(split IN ('tuning','qualification','regression'))",
        'case_json TEXT NOT NULL',
        'PRIMARY KEY(case_set_id,id)',
        'UNIQUE(case_set_id,id,brain_id)',
        _CASE_SET_REF,
    ),
    _create(
        'improvement_case_sources',
        _CASE_KEY,
        'snapshot_id TEXT NOT NULL',
        'PRIMARY KEY(case_set_id,case_id,snapshot_id)',
        _CASE_REF,
        'FOREIGN KEY(snapshot_id,brain_id) REFERENCES improvement_snapshots(id,brain_id)',
    ),
    _create(
        'improvement_case_families',
        _CASE_KEY,
        'fingerprint TEXT NOT NULL',
        'split TEXT NOT NULL',
        'PRIMARY KEY(case_set_id,case_id,fingerprint)',
        _CASE_REF,
    ),
    'CREATE INDEX improvement_family_lookup ON improvement_case_families(brain_id,fingerprint,split)',
    _create(
        'improvement_qualification',
        'id TEXT PRIMARY KEY',
        _BRAIN,
        'case_set_id TEXT NOT NULL',
        'pins_hash TEXT NOT NULL',
        'pins_json TEXT NOT NULL',
        "status TEXT NOT NULL CHECK(status IN ('reserved','consumed'))",
        'created_at REAL NOT NULL',
        'consumed_at REAL',
        'UNIQUE(brain_id,case_set_id)',
        'UNIQUE(id,brain_id)',
        _CASE_SET_REF,
    ),
    _create(
        'improvement_qualification_claims',
        _BRAIN,
        'fingerprint TEXT NOT NULL',
        'reservation_id TEXT NOT NULL',
        'PRIMARY KEY(brain_id,fingerprint)',
        'FOREIGN KEY(reservation_id,brain_id) REFERENCES improvement_qualification(id,brain_id)',
    ),
    _create(
        'improvement_case_exposures',
        _BRAIN,
        'fingerprint TEXT NOT NULL',
        'case_set_id TEXT NOT NULL',
        'created_at REAL NOT NULL',
        'PRIMARY KEY(brain_id,fingerprint)',
        _CASE_SET_REF,
    ),
    _guard('improvement_qualification_update', 'UPDATE', _PIN_CHANGED),
    _guard('improvement_qualification_delete', 'DELETE'),
)

# Written once, never changed afterwards.
IMMUTABLE = (
    'improvement_contracts',
    'improvement_snapshots',
    'improvement_case_sets',
    'improvement_cases',
    'improvement_case_sources',
    'improvement_case_families',
    'improvement_qualification_claims',
    'improvement_case_exposures',
)
