"""Tables of the shared DB that record who owns an experiment and how its comparisons descend.

The SQL is assembled from small pieces so each column and rule reads on its own line; the text
it produces is exactly the statements the store has always created."""

# Phases in which an experiment still counts as running; a brain holds at most one of these.
LIVE_PHASES = (
    'proposed',
    'preparing',
    'proposing',
    'probing',
    'comparing',
    'qualifying',
    'awaiting_apply',
    'blocked',
    'stopping',
)
TERMINAL_PHASES = ('completed', 'rejected', 'inconclusive', 'cancelled', 'stale')


def _quoted(values) -> str:
    return ','.join(f"'{value}'" for value in values)


_LIVE = _quoted(LIVE_PHASES)
_TERMINAL = _quoted(TERMINAL_PHASES)


def _table(name: str, *parts: str) -> str:
    """CREATE TABLE with its columns and constraints joined by bare commas."""
    return f'CREATE TABLE {name}(' + ','.join(parts) + ')'


def _refs(columns: str, table: str, target: str, deferred: bool = False) -> str:
    clause = f'FOREIGN KEY({columns}) REFERENCES {table}({target})'
    return clause + ' DEFERRABLE INITIALLY DEFERRED' if deferred else clause


def _guard(name: str, event: str, condition: str | None, message: str) -> str:
    """A trigger that aborts with `message` when `condition` holds (always, without one)."""
    head = f'CREATE TRIGGER {name} BEFORE {event} '
    when = f'WHEN {condition} ' if condition else ''
    return head + when + f"BEGIN SELECT RAISE(ABORT,'{message}'); END"


def _missing(*clauses: str) -> str:
    """NOT EXISTS over a subquery written as space-separated clauses."""
    return 'NOT EXISTS (' + ' '.join(clauses) + ')'


def _any_of(*conditions: str) -> str:
    return ' OR '.join(conditions)


_BY_EXPERIMENT = 'improvement_experiments', 'id,brain_id'
_EVENT_KEY = 'improvement_events', 'brain_id,event_key'
_ARM_ORDINAL = 'improvement_experiment_arms', 'experiment_id,brain_id,ordinal'

_STOP_FIELDS_EMPTY = 'stop_kind IS NULL AND stop_event_key IS NULL AND stop_reason IS NULL'
_STOP_FIELDS_SET = (
    f'stop_kind IS NOT NULL AND stop_kind IN ({_TERMINAL}) '
    'AND stop_event_key IS NOT NULL AND stop_reason IS NOT NULL'
)

_EXPERIMENTS = _table(
    'improvement_experiments',
    'id TEXT NOT NULL',
    'brain_id TEXT NOT NULL',
    'context_id TEXT NOT NULL',
    'target_id TEXT NOT NULL',
    'definition_hash TEXT NOT NULL',
    'definition_json TEXT NOT NULL',
    f'phase TEXT NOT NULL CHECK(phase IN ({_LIVE},{_TERMINAL}))',
    'generation INTEGER NOT NULL CHECK(generation>0)',
    "verdict TEXT CHECK(verdict IS NULL OR verdict IN ('eligible','rejected','inconclusive'))",
    'resume_from TEXT',
    'blocker_json TEXT',
    'blocker_hash TEXT',
    'stop_kind TEXT',
    'stop_event_key TEXT',
    'stop_reason TEXT',
    'created_at REAL NOT NULL',
    'updated_at REAL NOT NULL',
    'PRIMARY KEY(id,brain_id)',
    "CHECK(phase!='blocked' OR "
    '(resume_from IS NOT NULL AND blocker_json IS NOT NULL AND blocker_hash IS NOT NULL))',
    f"CHECK((phase IN ({_LIVE}) AND phase!='stopping' AND {_STOP_FIELDS_EMPTY}) "
    f"OR (phase IN ('stopping',{_TERMINAL}) AND {_STOP_FIELDS_SET}))",
    _refs('context_id,brain_id', 'improvement_trial_contexts', 'id,brain_id'),
    _refs('target_id,brain_id', 'improvement_targets', 'id,brain_id'),
    _refs('brain_id,stop_event_key', *_EVENT_KEY, deferred=True),
)

_ONE_LIVE = (
    'CREATE UNIQUE INDEX improvement_one_live_experiment ON improvement_experiments(brain_id) '
    f'WHERE phase IN ({_LIVE})'
)

_ARMS = _table(
    'improvement_experiment_arms',
    'experiment_id TEXT NOT NULL',
    'brain_id TEXT NOT NULL',
    'ordinal INTEGER NOT NULL CHECK(ordinal IN (1,2))',
    'candidate_id TEXT NOT NULL',
    'authority_id TEXT NOT NULL',
    'authority_generation INTEGER NOT NULL CHECK(authority_generation=1)',
    'envelope_hash TEXT NOT NULL',
    'envelope_json TEXT NOT NULL',
    'created_at REAL NOT NULL',
    'PRIMARY KEY(experiment_id,brain_id,ordinal)',
    'UNIQUE(brain_id,candidate_id)',
    _refs('experiment_id,brain_id', *_BY_EXPERIMENT),
    _refs('candidate_id,brain_id', 'improvement_skill_candidates', 'id,brain_id'),
    _refs('authority_id,brain_id', 'improvement_candidate_authorities', 'id,brain_id'),
)

_COMPARISONS = _table(
    'improvement_comparisons',
    'id TEXT PRIMARY KEY',
    'brain_id TEXT NOT NULL',
    'experiment_id TEXT NOT NULL',
    'ordinal INTEGER NOT NULL',
    "kind TEXT NOT NULL CHECK(kind IN ('tuning','final'))",
    'definition_hash TEXT NOT NULL',
    'arm_hash TEXT NOT NULL',
    'matrix_hash TEXT NOT NULL',
    'matrix_blob_hash TEXT NOT NULL',
    'cell_count INTEGER NOT NULL CHECK(cell_count BETWEEN 2 AND 4000)',
    'created_at REAL NOT NULL',
    'UNIQUE(id,brain_id)',
    'UNIQUE(experiment_id,brain_id,ordinal,kind)',
    _refs('experiment_id,brain_id', *_BY_EXPERIMENT),
    _refs('experiment_id,brain_id,ordinal', *_ARM_ORDINAL),
)

_ONE_FINAL = (
    'CREATE UNIQUE INDEX improvement_one_final_comparison '
    "ON improvement_comparisons(experiment_id,brain_id) WHERE kind='final'"
)

_TRIAL_LINKS = _table(
    'improvement_experiment_trial_links',
    'comparison_id TEXT NOT NULL',
    'brain_id TEXT NOT NULL',
    'experiment_id TEXT NOT NULL',
    'cell_position INTEGER NOT NULL CHECK(cell_position BETWEEN 0 AND 3999)',
    'trial_id TEXT NOT NULL',
    'request_hash TEXT NOT NULL',
    'pair_id TEXT NOT NULL',
    'case_id TEXT NOT NULL',
    'repeat INTEGER NOT NULL CHECK(repeat IN (1,2))',
    "variant TEXT NOT NULL CHECK(variant IN ('baseline','candidate'))",
    'created_at REAL NOT NULL',
    'PRIMARY KEY(comparison_id,brain_id,cell_position)',
    'UNIQUE(trial_id,brain_id)',
    _refs('comparison_id,brain_id', 'improvement_comparisons', 'id,brain_id'),
    _refs('experiment_id,brain_id', *_BY_EXPERIMENT),
    _refs('trial_id,brain_id', 'improvement_trials', 'id,brain_id'),
)

_SELECTIONS = _table(
    'improvement_experiment_selections',
    'experiment_id TEXT NOT NULL',
    'brain_id TEXT NOT NULL',
    "choice TEXT NOT NULL CHECK(choice IN ('keep_base','candidate'))",
    'ordinal INTEGER',
    'definition_hash TEXT NOT NULL',
    'evidence_json TEXT NOT NULL',
    'event_key TEXT NOT NULL',
    'created_at REAL NOT NULL',
    'PRIMARY KEY(experiment_id,brain_id)',
    "CHECK((choice='keep_base' AND ordinal IS NULL) OR "
    "(choice='candidate' AND ordinal IS NOT NULL AND ordinal IN (1,2)))",
    _refs('experiment_id,brain_id', *_BY_EXPERIMENT),
    _refs('experiment_id,brain_id,ordinal', *_ARM_ORDINAL),
    _refs('brain_id,event_key', *_EVENT_KEY, deferred=True),
)

_REPORTS = _table(
    'improvement_comparison_reports',
    'id TEXT PRIMARY KEY',
    'brain_id TEXT NOT NULL',
    'experiment_id TEXT NOT NULL',
    'comparison_id TEXT NOT NULL',
    'report_hash TEXT NOT NULL',
    'blob_hash TEXT NOT NULL',
    'policy_hash TEXT NOT NULL',
    'created_at REAL NOT NULL',
    'UNIQUE(id,brain_id)',
    'UNIQUE(comparison_id,report_hash)',
    _refs('experiment_id,brain_id', *_BY_EXPERIMENT),
    _refs('comparison_id,brain_id', 'improvement_comparisons', 'id,brain_id'),
)

# An experiment starts inside an active trial context whose pinned generation matches the live
# skill target.
_CONTEXT_GUARD = _guard(
    'improvement_experiment_context',
    'INSERT ON improvement_experiments',
    _missing(
        'SELECT 1 FROM improvement_trial_contexts c',
        'JOIN improvement_trial_context_grants g ON g.context_id=c.id AND g.brain_id=c.brain_id',
        'JOIN improvement_targets t ON t.id=NEW.target_id AND t.brain_id=c.brain_id',
        'WHERE c.id=NEW.context_id AND c.brain_id=NEW.brain_id AND c.experiment_id=NEW.id',
        "AND g.status='active' AND t.kind='skill' AND t.status='live'",
        'AND EXISTS(SELECT 1 FROM json_each(c.target_generations_json)',
        'WHERE key=t.id AND value=t.generation)',
    ),
    'experiment_context_mismatch',
)

_INITIAL_GUARD = _guard(
    'improvement_experiment_initial',
    'INSERT ON improvement_experiments',
    _any_of(
        "NEW.phase!='proposed'",
        'NEW.generation!=1',
        'NEW.verdict IS NOT NULL',
        'NEW.resume_from IS NOT NULL',
        'NEW.blocker_json IS NOT NULL',
        'NEW.blocker_hash IS NOT NULL',
    ),
    'invalid_experiment_initial_state',
)

# Identity and definition never change, each update bumps the generation by one, a terminal phase
# is reached only from 'stopping', and a stopping experiment keeps its stop fields.
_UPDATE_GUARD = _guard(
    'improvement_experiment_update',
    'UPDATE ON improvement_experiments',
    _any_of(
        f'OLD.phase IN ({_TERMINAL})',
        'NEW.id!=OLD.id',
        'NEW.brain_id!=OLD.brain_id',
        'NEW.context_id!=OLD.context_id',
        'NEW.target_id!=OLD.target_id',
        'NEW.definition_hash!=OLD.definition_hash',
        'NEW.definition_json!=OLD.definition_json',
        'NEW.created_at!=OLD.created_at',
        'NEW.generation!=OLD.generation+1',
        f"(NEW.phase IN ({_TERMINAL}) AND OLD.phase!='stopping')",
        "(OLD.phase='stopping' AND ("
        + _any_of(
            "NEW.phase NOT IN ('stopping',OLD.stop_kind)",
            'NEW.stop_kind IS NOT OLD.stop_kind',
            'NEW.stop_event_key IS NOT OLD.stop_event_key',
            'NEW.stop_reason IS NOT OLD.stop_reason',
        )
        + '))',
    ),
    'immutable_experiment_definition_or_state',
)

_DELETE_GUARD = _guard(
    'improvement_experiment_delete',
    'DELETE ON improvement_experiments',
    None,
    'immutable_experiment_history',
)

# An arm must be a candidate of this experiment, under an active authority over the same base.
_ARM_GUARD = _guard(
    'improvement_experiment_arm_scope',
    'INSERT ON improvement_experiment_arms',
    _missing(
        'SELECT 1 FROM improvement_experiments e',
        'JOIN improvement_skill_candidates c ON c.id=NEW.candidate_id AND c.brain_id=e.brain_id',
        'JOIN improvement_candidate_authorities a ON a.id=NEW.authority_id AND a.brain_id=e.brain_id',
        'JOIN improvement_candidate_authority_grants g ON g.authority_id=a.id AND g.brain_id=a.brain_id',
        'WHERE e.id=NEW.experiment_id AND e.brain_id=NEW.brain_id',
        'AND c.experiment_id=e.id AND c.context_id=e.context_id AND c.target_id=e.target_id',
        'AND c.ordinal=NEW.ordinal AND a.context_id=e.context_id AND a.target_id=e.target_id',
        'AND a.base_revision_id=c.base_revision_id AND a.base_hash=c.base_hash',
        "AND a.base_generation=c.base_generation AND g.status='active'",
        'AND g.generation=NEW.authority_generation',
        "AND ((a.kind='editable_region' AND a.id=c.authority_id)",
        "OR (a.kind='exact_diff' AND a.candidate_id=c.id AND a.after_hash=c.content_hash))",
    ),
    'experiment_arm_scope_mismatch',
)

_COMPARISON_GUARD = _guard(
    'improvement_comparison_scope',
    'INSERT ON improvement_comparisons',
    _missing(
        'SELECT 1 FROM improvement_experiments e',
        'JOIN improvement_experiment_arms a ON a.experiment_id=e.id AND a.brain_id=e.brain_id',
        'WHERE e.id=NEW.experiment_id AND e.brain_id=NEW.brain_id',
        'AND e.definition_hash=NEW.definition_hash',
        'AND a.ordinal=NEW.ordinal AND a.envelope_hash=NEW.arm_hash',
    ),
    'comparison_scope_mismatch',
)

_TRIAL_GUARD = _guard(
    'improvement_experiment_trial_scope',
    'INSERT ON improvement_experiment_trial_links',
    _missing(
        'SELECT 1 FROM improvement_comparisons c',
        'JOIN improvement_trials t ON t.id=NEW.trial_id AND t.brain_id=c.brain_id',
        'WHERE c.id=NEW.comparison_id AND c.brain_id=NEW.brain_id',
        'AND c.experiment_id=NEW.experiment_id',
        'AND NEW.cell_position<c.cell_count AND t.request_hash=NEW.request_hash',
        "AND json_extract(t.request_json,'$.pins.experiment_id')=NEW.experiment_id",
    ),
    'experiment_trial_scope_mismatch',
)

_SELECTION_GUARD = _guard(
    'improvement_experiment_selection_scope',
    'INSERT ON improvement_experiment_selections',
    _missing(
        'SELECT 1 FROM improvement_experiments e',
        'WHERE e.id=NEW.experiment_id AND e.brain_id=NEW.brain_id',
        'AND e.definition_hash=NEW.definition_hash',
    ),
    'experiment_selection_scope_mismatch',
)

_REPORT_GUARD = _guard(
    'improvement_comparison_report_scope',
    'INSERT ON improvement_comparison_reports',
    _missing(
        'SELECT 1 FROM improvement_comparisons c',
        'WHERE c.id=NEW.comparison_id AND c.brain_id=NEW.brain_id',
        'AND c.experiment_id=NEW.experiment_id',
    ),
    'comparison_report_scope_mismatch',
)

SCHEMA = (
    _EXPERIMENTS,
    _ONE_LIVE,
    _ARMS,
    _COMPARISONS,
    _ONE_FINAL,
    _TRIAL_LINKS,
    _SELECTIONS,
    _REPORTS,
    _CONTEXT_GUARD,
    _INITIAL_GUARD,
    _UPDATE_GUARD,
    _DELETE_GUARD,
    _ARM_GUARD,
    _COMPARISON_GUARD,
    _TRIAL_GUARD,
    _SELECTION_GUARD,
    _REPORT_GUARD,
)

# Tables whose rows are written once and never updated or deleted.
IMMUTABLE = (
    'improvement_experiment_arms',
    'improvement_comparisons',
    'improvement_experiment_trial_links',
    'improvement_experiment_selections',
    'improvement_comparison_reports',
)
