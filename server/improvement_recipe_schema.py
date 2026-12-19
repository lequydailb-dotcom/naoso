"""Schema 9: immutable recipe archive rows plus their revocable availability state.

A recipe row only pins relations by id and hash. It grants no plaintext access, no source
authority and no grade. Physically erasing blobs, or enforcing a shorter freshness window for
sources, is the host's job.

The SQL produced here is compared text-for-text with what an installed database holds, so any
change to the generated statements is a schema change, not a refactor.
"""

from __future__ import annotations

from improvement_compose_schema import _immutable, _name

_NUMBER_TYPES = "typeof({col}) IN ('real','integer')"
_MAX_SAFE_INT = '9007199254740992'
_RECIPE_GLOB = (
    "(lower(name) GLOB 'improvement_recipe*' OR lower(tbl_name) GLOB 'improvement_recipe*')"
)


def _required_text(col):
    return f"{col} TEXT NOT NULL CHECK(typeof({col})='text' AND length({col})>0)"


def _optional_text(col):
    return f"{col} TEXT CHECK({col} IS NULL OR (typeof({col})='text' AND length({col})>0))"


def _sha256_hex(col):
    rule = (
        f"typeof({col})='text' AND length({col})=64 AND instr({col},char(0))=0 "
        f"AND {col} NOT GLOB '*[^0-9a-f]*'"
    )
    return f'{col} TEXT NOT NULL CHECK({rule})'


def _choice(col, *allowed):
    options = ','.join(f"'{value}'" for value in allowed)
    return f'{col} TEXT NOT NULL CHECK({col} IN ({options}))'


def _integer(col, rule):
    return f"{col} INTEGER NOT NULL CHECK(typeof({col})='integer' AND {rule})"


def _moment(col, rule):
    return f'{col} REAL NOT NULL CHECK({_NUMBER_TYPES.format(col=col)} AND {rule})'


def _stamp(col):
    """A wall-clock time in seconds: never negative, below the float-safe integer limit."""
    return _moment(col, f'{col}>=0 AND {col}<{_MAX_SAFE_INT}')


def _pair_ref(cols, table, target='id,brain_id'):
    return f'FOREIGN KEY({cols}) REFERENCES {table}({target})'


def _table(name, *parts):
    return f'CREATE TABLE {name}(' + ','.join(parts) + ')'


def _trigger(name, event, failure, *condition):
    """BEFORE trigger that aborts with `failure`; with `condition` pieces it fires only WHEN they hold."""
    head = f'CREATE TRIGGER {name} {event} '
    if condition:
        head += 'WHEN ' + ' '.join(condition) + ' '
    return head + f"BEGIN SELECT RAISE(ABORT,'{failure}'); END"


_RECIPE_LINKS = ('brain_id', 'experiment_id', 'context_id', 'target_id', 'base_revision_id')
_RECIPE_HASHES = (
    'manifest_hash',
    'manifest_blob_hash',
    'source_basis_hash',
    'scope_hash',
    'engine_config_hash',
    'owner_rule_hash',
    'target_protected_hash',
    'source_authority_hash',
)
_VERDICTS = ('helped', 'hurt', 'no_observed_effect', 'confounded', 'untested')
_STATUSES = ('active', 'revoked', 'expired', 'superseded', 'erased')

_RECIPES = _table(
    'improvement_recipes',
    _required_text('id') + ' PRIMARY KEY',
    *map(_required_text, _RECIPE_LINKS + ('candidate_id',)),
    _optional_text('comparison_report_id'),
    *map(_sha256_hex, _RECIPE_HASHES),
    _choice('language', 'vi', 'en'),
    _choice('verdict', *_VERDICTS),
    _moment('checked_at', 'checked_at>=0 AND checked_at<=created_at'),
    _moment('expires_at', 'expires_at>created_at AND expires_at<=created_at+2592000'),
    _required_text('actor'),
    _stamp('created_at'),
    'UNIQUE(id,brain_id)',
    'UNIQUE(brain_id,manifest_hash)',
    'CHECK(manifest_hash=manifest_blob_hash)',
    _pair_ref('experiment_id,brain_id', 'improvement_experiments'),
    _pair_ref('context_id,brain_id', 'improvement_trial_contexts'),
    _pair_ref('target_id,brain_id', 'improvement_targets'),
    _pair_ref('base_revision_id,brain_id', 'improvement_revisions'),
    _pair_ref('candidate_id,brain_id', 'improvement_skill_candidates'),
    _pair_ref('comparison_report_id,brain_id', 'improvement_comparison_reports'),
)

_TRIAL_REFS = _table(
    'improvement_recipe_trial_refs',
    _required_text('recipe_id'),
    _required_text('brain_id'),
    _integer('position', 'position BETWEEN 0 AND 3999'),
    _required_text('trial_id'),
    _integer('attempt', 'attempt IN (1,2)'),
    _required_text('result_id'),
    _sha256_hex('result_hash'),
    _sha256_hex('trace_hash'),
    _integer('trace_count', 'trace_count>0'),
    'PRIMARY KEY(recipe_id,brain_id,position)',
    'UNIQUE(recipe_id,brain_id,trial_id,attempt)',
    _pair_ref('recipe_id,brain_id', 'improvement_recipes'),
    _pair_ref('trial_id,brain_id', 'improvement_trials'),
    _pair_ref('trial_id,attempt', 'improvement_trial_attempts', 'trial_id,attempt'),
    _pair_ref('result_id', 'improvement_trial_results', 'id'),
)

_STATES = _table(
    'improvement_recipe_states',
    _required_text('recipe_id') + ' PRIMARY KEY',
    _required_text('brain_id'),
    _choice('status', *_STATUSES),
    _integer('generation', 'generation>0'),
    'reason TEXT',
    'successor_id TEXT',
    _stamp('changed_at'),
    _pair_ref('recipe_id,brain_id', 'improvement_recipes'),
    _pair_ref('successor_id,brain_id', 'improvement_recipes'),
)

_INDEXES = (
    'CREATE INDEX improvement_recipe_catalogue ON improvement_recipes'
    '(brain_id,scope_hash,target_id,engine_config_hash,language,expires_at,id)',
    'CREATE INDEX improvement_recipe_sources ON improvement_recipe_trial_refs'
    '(brain_id,trial_id,attempt)',
)

# A recipe must match one experiment chain exactly: context, candidate, base revision and target,
# plus (when given) a comparison report of that same experiment and candidate ordinal.
_SCOPE_TRIGGER = _trigger(
    'improvement_recipe_scope',
    'BEFORE INSERT ON improvement_recipes',
    'recipe_scope_mismatch',
    'EXISTS(SELECT 1 FROM improvement_recipes WHERE id=NEW.id',
    'OR (brain_id=NEW.brain_id AND manifest_hash=NEW.manifest_hash))',
    'OR NOT EXISTS (SELECT 1 FROM improvement_experiments e',
    'JOIN improvement_trial_contexts x ON x.id=e.context_id AND x.brain_id=e.brain_id',
    'JOIN improvement_skill_candidates c ON c.experiment_id=e.id AND c.brain_id=e.brain_id',
    'JOIN improvement_revisions b ON b.id=c.base_revision_id AND b.brain_id=c.brain_id',
    'JOIN improvement_targets t ON t.id=b.target_id AND t.brain_id=b.brain_id',
    'WHERE e.id=NEW.experiment_id AND e.brain_id=NEW.brain_id',
    'AND e.context_id=NEW.context_id AND e.target_id=NEW.target_id',
    'AND x.experiment_id=e.id AND x.scope_hash=NEW.scope_hash',
    'AND x.engine_config_hash=NEW.engine_config_hash',
    'AND c.id=NEW.candidate_id AND c.context_id=NEW.context_id',
    'AND c.target_id=NEW.target_id AND c.base_revision_id=NEW.base_revision_id',
    'AND b.target_id=NEW.target_id AND t.protected_hash=NEW.target_protected_hash',
    'AND (NEW.comparison_report_id IS NULL OR EXISTS (SELECT 1',
    'FROM improvement_comparison_reports r',
    'JOIN improvement_comparisons p ON p.id=r.comparison_id AND p.brain_id=r.brain_id',
    'WHERE r.id=NEW.comparison_report_id AND r.brain_id=e.brain_id',
    'AND r.experiment_id=e.id AND p.experiment_id=e.id AND p.ordinal=c.ordinal)))',
)

# Each trial reference: unique position and attempt, recipe not yet sealed by a state row, and the
# result hash proven against a trial reached through a preparation or a comparison of the recipe's
# experiment. improvement_recipe_view_schema rewrites the tail of this statement, keep it stable.
_TRIAL_TRIGGER = _trigger(
    'improvement_recipe_trial_scope',
    'BEFORE INSERT ON improvement_recipe_trial_refs',
    'recipe_trial_scope_mismatch',
    'EXISTS(SELECT 1 FROM improvement_recipe_trial_refs',
    'WHERE recipe_id=NEW.recipe_id AND brain_id=NEW.brain_id',
    'AND (position=NEW.position OR (trial_id=NEW.trial_id AND attempt=NEW.attempt)))',
    'OR EXISTS(SELECT 1 FROM improvement_recipe_states WHERE recipe_id=NEW.recipe_id)',
    'OR NOT EXISTS (SELECT 1 FROM improvement_recipes p',
    'JOIN improvement_trial_results r ON r.id=NEW.result_id',
    'JOIN improvement_trials t ON t.id=r.trial_id AND t.brain_id=r.brain_id',
    'JOIN improvement_trial_attempts a ON a.trial_id=t.id',
    'AND a.brain_id=t.brain_id AND a.attempt=r.attempt',
    'WHERE p.id=NEW.recipe_id AND p.brain_id=NEW.brain_id',
    'AND r.brain_id=p.brain_id AND r.trial_id=NEW.trial_id AND r.attempt=NEW.attempt',
    'AND r.result_hash=NEW.result_hash AND r.blob_hash=NEW.result_hash',
    'AND (EXISTS(SELECT 1 FROM improvement_preparation_trial_links l',
    'JOIN improvement_preparations h ON h.id=l.preparation_id AND h.brain_id=l.brain_id',
    'WHERE l.trial_id=t.id AND l.brain_id=p.brain_id AND l.experiment_id=p.experiment_id',
    'AND h.experiment_id=p.experiment_id AND h.context_id=p.context_id)',
    'OR EXISTS(SELECT 1 FROM improvement_experiment_trial_links l',
    'JOIN improvement_experiments e ON e.id=l.experiment_id AND e.brain_id=l.brain_id',
    'JOIN improvement_comparisons c ON c.id=l.comparison_id AND c.brain_id=l.brain_id',
    'WHERE l.trial_id=t.id AND l.brain_id=p.brain_id AND l.experiment_id=p.experiment_id',
    'AND e.context_id=p.context_id AND c.experiment_id=p.experiment_id)))',
)

# The first state row is always generation 1, active, stamped with the recipe's creation time.
_STATE_INSERT_TRIGGER = _trigger(
    'improvement_recipe_states_insert',
    'BEFORE INSERT ON improvement_recipe_states',
    'invalid_recipe_initial_state',
    'EXISTS(SELECT 1 FROM improvement_recipe_states WHERE recipe_id=NEW.recipe_id)',
    'OR NOT EXISTS (SELECT 1 FROM improvement_recipes p',
    'WHERE p.id=NEW.recipe_id AND p.brain_id=NEW.brain_id',
    "AND NEW.status='active' AND NEW.generation=1 AND NEW.reason IS NULL",
    'AND NEW.successor_id IS NULL AND NEW.changed_at=p.created_at)',
)

# Allowed moves, one generation at a time and never back in time: active -> revoked by the owner,
# active -> expired after expires_at, active -> superseded by an active recipe of the same target,
# scope, engine, language and owner rule, and any non-erased state -> erased.
_STATE_UPDATE_TRIGGER = _trigger(
    'improvement_recipe_states_update',
    'BEFORE UPDATE ON improvement_recipe_states',
    'immutable_recipe_availability',
    'NOT EXISTS (SELECT 1 FROM improvement_recipes p',
    'WHERE p.id=OLD.recipe_id AND p.brain_id=OLD.brain_id',
    'AND NEW.recipe_id IS OLD.recipe_id AND NEW.brain_id IS OLD.brain_id',
    'AND NEW.generation=OLD.generation+1 AND NEW.changed_at>=OLD.changed_at',
    "AND ((OLD.status='active' AND ((NEW.status='revoked' AND NEW.reason='owner_revoked'",
    'AND NEW.successor_id IS NULL)',
    "OR (NEW.status='expired' AND NEW.reason='retention_expired'",
    'AND NEW.changed_at>=p.expires_at AND NEW.successor_id IS NULL)',
    "OR (NEW.status='superseded' AND NEW.reason='superseded' AND NEW.successor_id!=p.id",
    'AND EXISTS (SELECT 1 FROM improvement_recipes s',
    'JOIN improvement_recipe_states g ON g.recipe_id=s.id AND g.brain_id=s.brain_id',
    'WHERE s.id=NEW.successor_id AND s.brain_id=p.brain_id',
    "AND g.status='active' AND s.target_id=p.target_id AND s.scope_hash=p.scope_hash",
    'AND s.engine_config_hash=p.engine_config_hash AND s.language=p.language',
    'AND s.owner_rule_hash=p.owner_rule_hash))))',
    "OR (OLD.status IN ('active','revoked','expired','superseded') AND NEW.status='erased'",
    "AND NEW.reason IN ('source_erased','owner_erased') AND NEW.successor_id IS NULL)))",
)

_STATE_DELETE_TRIGGER = _trigger(
    'improvement_recipe_states_delete',
    'BEFORE DELETE ON improvement_recipe_states',
    'immutable_recipe_availability',
)

SCHEMA = (
    _RECIPES,
    _TRIAL_REFS,
    _STATES,
    *_INDEXES,
    _SCOPE_TRIGGER,
    _TRIAL_TRIGGER,
    _STATE_INSERT_TRIGGER,
    _STATE_UPDATE_TRIGGER,
    _STATE_DELETE_TRIGGER,
)

IMMUTABLE = ('improvement_recipes', 'improvement_recipe_trial_refs')


def statements() -> tuple[str, ...]:
    return SCHEMA + _immutable(IMMUTABLE)


def _recipe_objects(connection, with_sql_only=False):
    query = 'SELECT name FROM sqlite_master WHERE '
    if with_sql_only:
        query += 'sql IS NOT NULL AND '
    return connection.execute(query + _RECIPE_GLOB)


def _assert_absent(connection):
    from improvement_store import SchemaError

    if _recipe_objects(connection).fetchone():
        raise SchemaError('recipe_schema_collision')


def _assert_expected(connection, expected) -> None:
    from improvement_compose_schema import _assert_statements
    from improvement_store import ConflictError

    try:
        _assert_statements(connection, expected, error=ConflictError)
    except ConflictError as exc:
        raise ConflictError('recipe_schema_changed') from exc
    known = {_name(sql) for sql in expected}
    for row in _recipe_objects(connection, with_sql_only=True):
        if row['name'] not in known:
            raise ConflictError('recipe_schema_changed')


def assert_installed(connection) -> None:
    _assert_expected(connection, statements())


def migrate(connection) -> None:
    from improvement_compose_schema import assert_installed as assert_compose
    from improvement_store import SchemaError

    if not connection.in_transaction:
        raise SchemaError('recipe_migration_requires_owned_transaction')
    assert_compose(connection)
    _assert_absent(connection)
    for sql in statements():
        connection.execute(sql)
    assert_installed(connection)
    if connection.execute('PRAGMA foreign_key_check').fetchone():
        raise SchemaError('recipe_migration_foreign_key_violation')
