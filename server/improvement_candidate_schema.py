"""M2A skill proposals that never change, plus the owner's edit authority, revocable on its own.

A candidate is neither an asset revision nor a runnable bundle. Semantic evidence and the later
trial arms are deliberately kept out of these authoring records.

Statements are assembled from their clauses; the SQL they produce is fixed, because installed
databases are compared against it."""

_AUTHORITIES = 'improvement_candidate_authorities'
_GRANTS = 'improvement_candidate_authority_grants'
_CANDIDATES = 'improvement_skill_candidates'
_IMMUTABLE_AUTHORITY = 'immutable_candidate_authority'


def _create(table: str, *clauses: str) -> str:
    return f'CREATE TABLE {table}({",".join(clauses)})'


def _refers(columns: str, table: str) -> str:
    """A composite foreign key that also pins the brain."""
    return f'FOREIGN KEY({columns},brain_id) REFERENCES {table}(id,brain_id)'


def _all(*conditions: str) -> str:
    return ' AND '.join(conditions)


def _abort(code: str) -> str:
    return f"BEGIN SELECT RAISE(ABORT,'{code}'); END"


def _before(trigger: str, event: str, table: str, rest: str) -> str:
    return f'CREATE TRIGGER {trigger} BEFORE {event} ON {table} {rest}'


_CONTEXT_REF = _refers('context_id', 'improvement_trial_contexts')
_TARGET_REF = _refers('target_id', 'improvement_targets')
_BASE_REF = _refers('base_revision_id', 'improvement_revisions')
_BASE_GENERATION = 'base_generation INTEGER NOT NULL CHECK(base_generation>0)'

_REGION_SHAPE = _all(
    "kind='editable_region'",
    'start IS NOT NULL',
    'end IS NOT NULL',
    'start>=0',
    'end>=start',
    'after_hash IS NULL',
    'candidate_id IS NULL',
)
_DIFF_SHAPE = _all(
    "kind='exact_diff'",
    'start IS NULL',
    'end IS NULL',
    'after_hash IS NOT NULL',
    'candidate_id IS NOT NULL',
)

# The live skill revision a new row builds on: current revision of a live skill target, inside an
# active trial context whose pinned generations include it.
_LIVE_BASE_SOURCES = ' '.join(
    (
        'improvement_revisions r',
        'JOIN improvement_targets t ON t.id=r.target_id AND t.brain_id=r.brain_id',
        'JOIN improvement_trial_contexts c ON c.id=NEW.context_id AND c.brain_id=NEW.brain_id',
        'JOIN improvement_trial_context_grants g ON g.context_id=c.id AND g.brain_id=c.brain_id',
    )
)
_PINNED_GENERATION = (
    'EXISTS(SELECT 1 FROM json_each(c.target_generations_json) '
    'WHERE key=NEW.target_id AND value=NEW.base_generation)'
)


def _live_base_guard(trigger: str, table: str, extra: str, code: str) -> str:
    matches = _all(
        'r.id=NEW.base_revision_id',
        'r.brain_id=NEW.brain_id',
        'r.target_id=NEW.target_id',
        'r.content_hash=NEW.base_hash',
        "t.kind='skill'",
        "t.status='live'",
        "g.status='active'",
        't.current_revision_id=NEW.base_revision_id',
        't.generation=NEW.base_generation',
        extra,
        _PINNED_GENERATION,
    )
    found = f'(SELECT 1 FROM {_LIVE_BASE_SOURCES} WHERE {matches})'
    return _before(trigger, 'INSERT', table, f'WHEN NOT EXISTS {found} {_abort(code)}')


_AUTHORITY_TABLE = _create(
    _AUTHORITIES,
    'id TEXT PRIMARY KEY',
    'brain_id TEXT NOT NULL',
    'context_id TEXT NOT NULL',
    'target_id TEXT NOT NULL',
    'base_revision_id TEXT NOT NULL',
    'base_hash TEXT NOT NULL',
    _BASE_GENERATION,
    'context_generation INTEGER NOT NULL CHECK(context_generation>0)',
    "kind TEXT NOT NULL CHECK(kind IN ('editable_region','exact_diff'))",
    'start INTEGER',
    'end INTEGER',
    'before_hash TEXT NOT NULL',
    'after_hash TEXT',
    'candidate_id TEXT',
    'source_authority_hash TEXT NOT NULL',
    'actor TEXT NOT NULL',
    'created_at REAL NOT NULL',
    'UNIQUE(id,brain_id)',
    'CHECK(before_hash=base_hash)',
    f'CHECK(({_REGION_SHAPE}) OR ({_DIFF_SHAPE}))',
    _CONTEXT_REF,
    _TARGET_REF,
    _BASE_REF,
    _refers('candidate_id', _CANDIDATES),
)

# A grant starts active at generation 1; revoking moves it once to generation 2.
_GRANT_TABLE = _create(
    _GRANTS,
    'authority_id TEXT PRIMARY KEY',
    'brain_id TEXT NOT NULL',
    'generation INTEGER NOT NULL',
    "status TEXT NOT NULL CHECK(status IN ('active','revoked'))",
    'revoked_at REAL',
    "CHECK((status='active' AND generation=1 AND revoked_at IS NULL) OR "
    "(status='revoked' AND generation=2 AND revoked_at IS NOT NULL))",
    _refers('authority_id', _AUTHORITIES),
)

_CANDIDATE_TABLE = _create(
    _CANDIDATES,
    'id TEXT PRIMARY KEY',
    'brain_id TEXT NOT NULL',
    'context_id TEXT NOT NULL',
    'experiment_id TEXT NOT NULL',
    'target_id TEXT NOT NULL',
    'base_revision_id TEXT NOT NULL',
    'base_hash TEXT NOT NULL',
    _BASE_GENERATION,
    'ordinal INTEGER NOT NULL CHECK(ordinal IN (1,2))',
    'content_hash TEXT NOT NULL',
    'byte_size INTEGER NOT NULL CHECK(byte_size BETWEEN 0 AND 1048576)',
    'patch_hash TEXT NOT NULL',
    'provenance_hash TEXT NOT NULL',
    'authority_id TEXT',
    'authority_generation INTEGER',
    "semantic_status TEXT NOT NULL CHECK(semantic_status='unreviewed')",
    'owner_event_key TEXT NOT NULL',
    'created_at REAL NOT NULL',
    'UNIQUE(id,brain_id)',
    'UNIQUE(brain_id,experiment_id,ordinal)',
    'CHECK((authority_id IS NULL AND authority_generation IS NULL) OR '
    '(authority_id IS NOT NULL AND authority_generation=1))',
    _CONTEXT_REF,
    _TARGET_REF,
    _BASE_REF,
    _refers('authority_id', _AUTHORITIES),
    'FOREIGN KEY(brain_id,owner_event_key) REFERENCES improvement_events(brain_id,event_key) '
    'DEFERRABLE INITIALLY DEFERRED',
)

_REGION_AUTHORITY_MATCH = _all(
    'a.id=NEW.authority_id',
    'a.brain_id=NEW.brain_id',
    'a.context_id=NEW.context_id',
    'a.target_id=NEW.target_id',
    'a.base_revision_id=NEW.base_revision_id',
    'a.base_hash=NEW.base_hash',
    'a.base_generation=NEW.base_generation',
    "a.kind='editable_region'",
    "g.status='active'",
    'g.generation=NEW.authority_generation',
)
_DIFF_CANDIDATE_MATCH = _all(
    's.id=NEW.candidate_id',
    's.brain_id=NEW.brain_id',
    's.context_id=NEW.context_id',
    's.target_id=NEW.target_id',
    's.base_revision_id=NEW.base_revision_id',
    's.base_hash=NEW.before_hash',
    's.base_generation=NEW.base_generation',
    's.content_hash=NEW.after_hash',
)
# The only allowed update is the single active -> revoked step, stamped, on the same row.
_GRANT_CHANGED = ' OR '.join(
    (
        "OLD.status!='active'",
        "NEW.status!='revoked'",
        'NEW.generation!=OLD.generation+1',
        'NEW.authority_id!=OLD.authority_id',
        'NEW.brain_id!=OLD.brain_id',
        'NEW.revoked_at IS NULL',
    )
)

SCHEMA = (
    _AUTHORITY_TABLE,
    _GRANT_TABLE,
    _CANDIDATE_TABLE,
    f'CREATE INDEX improvement_candidates_context ON {_CANDIDATES}(brain_id,context_id,ordinal)',
    f'CREATE INDEX improvement_authorities_candidate ON {_AUTHORITIES}(brain_id,candidate_id)',
    _live_base_guard(
        'improvement_candidate_base',
        _CANDIDATES,
        'c.experiment_id=NEW.experiment_id',
        'candidate_base_mismatch',
    ),
    _before(
        'improvement_candidate_region',
        'INSERT',
        _CANDIDATES,
        f'WHEN NEW.authority_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {_AUTHORITIES} a '
        f'JOIN {_GRANTS} g ON g.authority_id=a.id AND g.brain_id=a.brain_id '
        f'WHERE {_REGION_AUTHORITY_MATCH}) {_abort("candidate_authority_mismatch")}',
    ),
    _live_base_guard(
        'improvement_candidate_authority_base',
        _AUTHORITIES,
        'g.generation=NEW.context_generation',
        'candidate_authority_base_mismatch',
    ),
    _before(
        'improvement_candidate_authority_diff',
        'INSERT',
        _AUTHORITIES,
        f"WHEN NEW.kind='exact_diff' AND NOT EXISTS(SELECT 1 FROM {_CANDIDATES} s "
        f'WHERE {_DIFF_CANDIDATE_MATCH}) {_abort("candidate_authority_diff_mismatch")}',
    ),
    _before(
        'improvement_candidate_grant_update',
        'UPDATE',
        _GRANTS,
        f'WHEN {_GRANT_CHANGED} {_abort(_IMMUTABLE_AUTHORITY)}',
    ),
    _before('improvement_candidate_grant_delete', 'DELETE', _GRANTS, _abort(_IMMUTABLE_AUTHORITY)),
)

IMMUTABLE = (_AUTHORITIES, _CANDIDATES)
