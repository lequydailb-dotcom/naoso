"""SQLite tables and guards for trial preparation and native role operations.

The rows kept here record history and who owns a role run. They never decide on
their own that a native role is ready or may be activated.
"""

import importlib
import re

TERMINAL = ('completed', 'failed', 'interrupted', 'cancelled', 'not_run')
STATUSES = ('pending', 'reserved', 'prepared', 'running', *TERMINAL)


def _quoted(words):
    return ','.join(f"'{word}'" for word in words)


_STATUS_LIST = _quoted(STATUSES)
_TERMINAL_LIST = _quoted(TERMINAL)

_EXPERIMENTS = 'improvement_experiments'
_CONTEXTS = 'improvement_trial_contexts'
_CANDIDATES = 'improvement_skill_candidates'
_OPERATIONS = 'improvement_operations'
_ATTEMPTS = 'improvement_operation_attempts'
_RESULTS = 'improvement_operation_results'
_CREATED = 'created_at REAL NOT NULL'
_UPDATED = 'updated_at REAL NOT NULL'
_ATTEMPT_KEY = 'operation_id,brain_id,attempt'


def _all(*terms):
    return ' AND '.join(terms)


def _any(*terms):
    return ' OR '.join(terms)


def _probe(source, *terms):
    """A correlated subquery body: (SELECT 1 FROM source WHERE a AND b ...)."""
    return f'(SELECT 1 FROM {source} WHERE {_all(*terms)})'


def _json_is(document, path, value):
    return f"json_extract({document},'$.{path}')={value}"


def _changed(*columns):
    return _any(*(f'NEW.{column} IS NOT OLD.{column}' for column in columns))


def _required(*columns, kind='TEXT'):
    return [f'{column} {kind} NOT NULL' for column in columns]


def _checked(column, rule, kind='INTEGER'):
    return f'{column} {kind} NOT NULL CHECK({rule})'


def _unique(*columns):
    return f'UNIQUE({",".join(columns)})'


def _key(*columns):
    return f'PRIMARY KEY({",".join(columns)})'


def _foreign(own, table, theirs):
    return f'FOREIGN KEY({own}) REFERENCES {table}({theirs})'


def _ref(column, table):
    """Foreign key scoped to the same brain, pointing at table(id,brain_id)."""
    return _foreign(f'{column},brain_id', table, 'id,brain_id')


def _table(name, *parts):
    return f'CREATE TABLE {name}({",".join(parts)})'


def _guard(name, event, table, error, condition=None):
    when = f' WHEN {condition}' if condition else ''
    return f"CREATE TRIGGER {name} BEFORE {event} ON {table}{when} BEGIN SELECT RAISE(ABORT,'{error}'); END"


# A first attempt may be retried only after a refunded capacity miss, or after a
# transient native error that left at least one on-time engine event behind.
_SECOND_TRY_ALLOWED = (
    '('
    + _any(
        '('
        + _all(
            "p.status='not_run'",
            "p.failure_reason='capacity_unavailable'",
            'p.engine_at IS NULL',
            'pc.engine_at IS NULL',
            "pc.status='refunded'",
        )
        + ')',
        '('
        + _all(
            "p.status='interrupted'",
            "p.failure_reason='native_transient_error'",
            'p.engine_at IS NOT NULL',
            'pc.engine_at=p.engine_at',
            "pc.status='interrupted'",
            'EXISTS '
            + _probe(
                'improvement_operation_observations ob',
                'ob.operation_id=p.operation_id',
                'ob.brain_id=p.brain_id',
                'ob.attempt=p.attempt',
                "ob.kind='engine_event'",
                'ob.late=0',
            ),
        )
        + ')',
    )
    + ')'
)

_PREPARATIONS_TABLE = _table(
    'improvement_preparations',
    'id TEXT PRIMARY KEY',
    *_required(
        'brain_id',
        'experiment_id',
        'context_id',
        'definition_hash',
        'schedule_hash',
        'schedule_blob_hash',
    ),
    _checked('cell_count', 'cell_count BETWEEN 1 AND 2000'),
    _CREATED,
    _unique('id', 'brain_id'),
    _unique('experiment_id', 'brain_id'),
    _ref('experiment_id', _EXPERIMENTS),
    _ref('context_id', _CONTEXTS),
)

_TRIAL_LINKS_TABLE = _table(
    'improvement_preparation_trial_links',
    *_required('preparation_id', 'brain_id', 'experiment_id'),
    _checked('cell_position', 'cell_position BETWEEN 0 AND 1999'),
    *_required('trial_id', 'request_hash', 'case_id'),
    _checked('repeat', 'repeat IN (1,2)'),
    _CREATED,
    _key('preparation_id', 'brain_id', 'cell_position'),
    _unique('trial_id', 'brain_id'),
    _ref('preparation_id', 'improvement_preparations'),
    _ref('experiment_id', _EXPERIMENTS),
    _ref('trial_id', 'improvement_trials'),
)

_PROPOSER_SHAPE = _all(
    "kind IN ('propose','repair')",
    "role='improver'",
    "purpose='improve_propose'",
    'candidate_id IS NULL',
)
_REVIEWER_SHAPE = _all(
    "kind='semantic'",
    "role='semantic_reviewer'",
    "purpose='improve_evaluate'",
    'candidate_id IS NOT NULL',
)

_OPERATIONS_TABLE = _table(
    _OPERATIONS,
    'id TEXT PRIMARY KEY',
    *_required('brain_id', 'experiment_id', 'context_id'),
    _checked('kind', "kind IN ('propose','repair','semantic')", kind='TEXT'),
    *_required('role', 'purpose'),
    'candidate_id TEXT',
    'parent_id TEXT',
    *_required('request_hash', 'request_json', 'input_hash', 'input_blob_hash'),
    _checked('status', f'status IN ({_STATUS_LIST})', kind='TEXT'),
    _checked('generation', 'generation>0'),
    _checked('attempt', 'attempt BETWEEN 0 AND 2'),
    _CREATED,
    _UPDATED,
    _unique('id', 'brain_id'),
    'CHECK(input_hash=input_blob_hash)',
    f'CHECK(({_PROPOSER_SHAPE}) OR ({_REVIEWER_SHAPE}))',
    "CHECK((kind='repair' AND parent_id IS NOT NULL) OR (kind!='repair' AND parent_id IS NULL))",
    _ref('experiment_id', _EXPERIMENTS),
    _ref('context_id', _CONTEXTS),
    _ref('candidate_id', _CANDIDATES),
    _ref('parent_id', _OPERATIONS),
)

# One proposer and one repair per experiment, one semantic review per candidate.
_SINGLETON_INDEXES = tuple(
    f'CREATE UNIQUE INDEX improvement_one_{label} ON {_OPERATIONS}({scope},brain_id) '
    f"WHERE kind='{kind}'"
    for label, scope, kind in (
        ('proposer', 'experiment_id', 'propose'),
        ('repair', 'experiment_id', 'repair'),
        ('semantic', 'candidate_id', 'semantic'),
    )
)

_ATTEMPTS_TABLE = _table(
    _ATTEMPTS,
    *_required('operation_id', 'brain_id'),
    _checked('attempt', 'attempt IN (1,2)'),
    _checked('status', f'status IN ({_STATUS_LIST})', kind='TEXT'),
    'call_id INTEGER NOT NULL UNIQUE',
    'lease_token TEXT',
    'lease_until REAL',
    'writer_hash TEXT',
    'engine_at REAL',
    'materialization_hash TEXT',
    'workspace_json TEXT',
    'result_json TEXT',
    'failure_reason TEXT',
    _CREATED,
    _UPDATED,
    _key('operation_id', 'brain_id', 'attempt'),
    _foreign('operation_id,brain_id', _OPERATIONS, 'id,brain_id'),
    _foreign('call_id', 'agent_calls', 'id'),
)

_OBSERVATIONS_TABLE = _table(
    'improvement_operation_observations',
    *_required('operation_id', 'brain_id'),
    'attempt INTEGER NOT NULL',
    _checked('sequence', 'sequence>0'),
    *_required('kind', 'payload_hash', 'blob_hashes_json'),
    _checked('late', 'late IN (0,1)'),
    _CREATED,
    _key('operation_id', 'brain_id', 'attempt', 'sequence'),
    _foreign(_ATTEMPT_KEY, _ATTEMPTS, _ATTEMPT_KEY),
)

_RESULTS_TABLE = _table(
    _RESULTS,
    'id TEXT PRIMARY KEY',
    *_required('operation_id', 'brain_id'),
    'attempt INTEGER NOT NULL',
    *_required('result_hash', 'blob_hash'),
    _CREATED,
    _unique('id', 'brain_id'),
    _unique('operation_id', 'attempt', 'result_hash'),
    _foreign(_ATTEMPT_KEY, _ATTEMPTS, _ATTEMPT_KEY),
)

_PUBLICATIONS_TABLE = _table(
    'improvement_proposal_publications',
    *_required('experiment_id', 'brain_id', 'operation_id', 'result_id', 'batch_hash'),
    _CREATED,
    _key('experiment_id', 'brain_id'),
    _ref('experiment_id', _EXPERIMENTS),
    _ref('operation_id', _OPERATIONS),
    _ref('result_id', _RESULTS),
)

_GENERATED_TABLE = _table(
    'improvement_generated_candidates',
    *_required('experiment_id', 'brain_id'),
    _checked('ordinal', 'ordinal IN (1,2)'),
    *_required('candidate_id', 'operation_id', 'result_id'),
    _CREATED,
    _key('experiment_id', 'brain_id', 'ordinal'),
    _unique('candidate_id', 'brain_id'),
    _foreign(
        'experiment_id,brain_id', 'improvement_proposal_publications', 'experiment_id,brain_id'
    ),
    _ref('candidate_id', _CANDIDATES),
    _ref('operation_id', _OPERATIONS),
    _ref('result_id', _RESULTS),
)

_RECEIPTS_TABLE = _table(
    'improvement_semantic_receipts',
    'id TEXT PRIMARY KEY',
    *_required(
        'brain_id',
        'experiment_id',
        'candidate_id',
        'operation_id',
        'result_id',
        'binding_hash',
        'binding_blob_hash',
        'assessment_hash',
        'blob_hash',
    ),
    _CREATED,
    _unique('id', 'brain_id'),
    _unique('operation_id', 'result_id', 'candidate_id'),
    _ref('experiment_id', _EXPERIMENTS),
    _ref('candidate_id', _CANDIDATES),
    _ref('operation_id', _OPERATIONS),
    _ref('result_id', _RESULTS),
)

_PREPARATION_GUARD = _guard(
    'improvement_preparation_scope',
    'INSERT',
    'improvement_preparations',
    'preparation_scope_mismatch',
    'NOT EXISTS '
    + _probe(
        f'{_EXPERIMENTS} e',
        'e.id=NEW.experiment_id',
        'e.brain_id=NEW.brain_id',
        'e.context_id=NEW.context_id',
        'e.definition_hash=NEW.definition_hash',
        "e.phase='proposed'",
    ),
)

# Every linked baseline trial must carry a request that names this exact
# preparation cell; each pair is (json path inside the request, expected value).
_TRIAL_REQUEST_PINS = (
    ('version', '3'),
    ('variant', "'baseline'"),
    ('case_id', 'NEW.case_id'),
    ('repeat', 'NEW.repeat'),
    ('pins.experiment_id', 'NEW.experiment_id'),
    ('preparation.preparation_id', 'p.id'),
    ('preparation.context_id', 'p.context_id'),
    ('preparation.definition_hash', 'p.definition_hash'),
    ('preparation.schedule_hash', 'p.schedule_hash'),
    ('preparation.cell_position', 'NEW.cell_position'),
)

_TRIAL_LINK_GUARD = _guard(
    'improvement_preparation_trial_scope',
    'INSERT',
    'improvement_preparation_trial_links',
    'preparation_trial_scope_mismatch',
    'NOT EXISTS '
    + _probe(
        'improvement_preparations p JOIN improvement_trials t ON '
        + _all('t.id=NEW.trial_id', 't.brain_id=p.brain_id')
        + f' JOIN {_EXPERIMENTS} e ON '
        + _all('e.id=p.experiment_id', 'e.brain_id=p.brain_id'),
        'p.id=NEW.preparation_id',
        'p.brain_id=NEW.brain_id',
        'p.experiment_id=NEW.experiment_id',
        "e.phase='preparing'",
        'NEW.cell_position<p.cell_count',
        't.request_hash=NEW.request_hash',
        *(_json_is('t.request_json', path, value) for path, value in _TRIAL_REQUEST_PINS),
    ),
)

_ARM_FENCE_GUARD = _guard(
    'improvement_preparation_arm_fence',
    'INSERT',
    'improvement_experiment_arms',
    'preparation_incomplete',
    'EXISTS '
    + _probe(
        f'{_EXPERIMENTS} e JOIN improvement_preparations p ON '
        + _all('p.experiment_id=e.id', 'p.brain_id=e.brain_id'),
        'e.id=NEW.experiment_id',
        'e.brain_id=NEW.brain_id',
        "e.phase='preparing'",
    ),
)

_PHASE_FITS_KIND = (
    "((NEW.kind IN ('propose','repair') AND e.phase='proposing') OR "
    "(NEW.kind='semantic' AND e.phase IN ('proposing','probing','comparing')))"
)

_OPERATION_GUARD = _guard(
    'improvement_operation_scope',
    'INSERT',
    _OPERATIONS,
    'operation_scope_mismatch',
    _any(
        "NEW.status!='pending'",
        'NEW.generation!=1',
        'NEW.attempt!=0',
        'NOT EXISTS '
        + _probe(
            f'{_EXPERIMENTS} e',
            'e.id=NEW.experiment_id',
            'e.brain_id=NEW.brain_id',
            'e.context_id=NEW.context_id',
            "e.definition_hash=json_extract(NEW.request_json,'$.definition_hash')",
            _PHASE_FITS_KIND,
        ),
        "(NEW.kind='repair' AND NOT EXISTS"
        + _probe(
            f'{_OPERATIONS} p',
            'p.id=NEW.parent_id',
            'p.brain_id=NEW.brain_id',
            'p.experiment_id=NEW.experiment_id',
            "p.kind='propose'",
        )
        + ')',
        "(NEW.kind='semantic' AND NOT EXISTS"
        + _probe(
            f'{_CANDIDATES} c',
            'c.id=NEW.candidate_id',
            'c.brain_id=NEW.brain_id',
            'c.experiment_id=NEW.experiment_id',
            'c.context_id=NEW.context_id',
        )
        + ')',
    ),
)

# A finished operation stays finished, except that a not_run or interrupted one may
# start its second attempt or be cancelled by a recorded owner cancel event.
_OWNER_CANCEL_EVENT = 'EXISTS ' + _probe(
    'improvement_events ev',
    'ev.brain_id=OLD.brain_id',
    "ev.operation='operation_owner_cancel'",
    _json_is('ev.result_json', 'operation_id', 'OLD.id'),
    _json_is('ev.result_json', 'status', "'cancelled'"),
    _json_is('ev.result_json', 'generation', 'NEW.generation'),
)
_TERMINAL_ESCAPE = (
    f'(OLD.status IN ({_TERMINAL_LIST}) AND NOT ('
    + _all(
        "OLD.status IN ('not_run','interrupted')",
        '(('
        + _all('OLD.attempt=1', "NEW.status='reserved'", 'NEW.attempt=2')
        + ') OR ('
        + _all("NEW.status='cancelled'", 'NEW.attempt=OLD.attempt', _OWNER_CANCEL_EVENT)
        + '))',
    )
    + '))'
)

_SAME_ATTEMPT = 'NEW.attempt=OLD.attempt'
_FIRST_RESERVE = (
    '('
    + _all(
        "OLD.status='pending'",
        "NEW.status='reserved'",
        'NEW.attempt=1',
        'EXISTS '
        + _probe(
            f'{_ATTEMPTS} a',
            'a.operation_id=OLD.id',
            'a.brain_id=OLD.brain_id',
            'a.attempt=1',
        ),
    )
    + ')'
)
_SECOND_RESERVE = (
    '('
    + _all(
        "OLD.status IN ('not_run','interrupted')",
        'OLD.attempt=1',
        "NEW.status='reserved'",
        'NEW.attempt=2',
        'EXISTS '
        + _probe(
            f'{_ATTEMPTS} a JOIN {_ATTEMPTS} p ON '
            + _all('p.operation_id=a.operation_id', 'p.brain_id=a.brain_id', 'p.attempt=1')
            + ' JOIN agent_calls pc ON pc.id=p.call_id JOIN agent_calls nc ON nc.id=a.call_id',
            'a.operation_id=OLD.id',
            'a.brain_id=OLD.brain_id',
            'a.attempt=2',
            "a.status='reserved'",
            'p.status=OLD.status',
            "nc.status='reserved'",
            'nc.engine_at IS NULL',
            _SECOND_TRY_ALLOWED,
        ),
    )
    + ')'
)
_COMPLETION = (
    '('
    + _all(
        "NEW.status='completed'",
        "OLD.status='running'",
        _SAME_ATTEMPT,
        'EXISTS '
        + _probe(
            f'{_ATTEMPTS} a JOIN agent_calls c ON c.id=a.call_id',
            'a.operation_id=OLD.id',
            'a.brain_id=OLD.brain_id',
            'a.attempt=OLD.attempt',
            "a.status='completed'",
            'a.engine_at IS NOT NULL',
            'c.engine_at=a.engine_at',
            "c.status='ok'",
        ),
    )
    + ')'
)
_ALLOWED_MOVES = (
    'NOT ('
    + _any(
        f'(NEW.status=OLD.status AND {_SAME_ATTEMPT})',
        _FIRST_RESERVE,
        _SECOND_RESERVE,
        f"(OLD.status='reserved' AND NEW.status='prepared' AND {_SAME_ATTEMPT})",
        f"(OLD.status='prepared' AND NEW.status='running' AND {_SAME_ATTEMPT})",
        f"(NEW.status IN ('cancelled','not_run','interrupted','failed') AND {_SAME_ATTEMPT})",
        _COMPLETION,
    )
    + ')'
)

_OPERATION_UPDATE_GUARD = _guard(
    'improvement_operation_update',
    'UPDATE',
    _OPERATIONS,
    'immutable_operation_identity_or_state',
    _any(
        _changed(
            'id',
            'brain_id',
            'experiment_id',
            'context_id',
            'kind',
            'role',
            'purpose',
            'candidate_id',
            'parent_id',
            'request_hash',
            'request_json',
            'input_hash',
            'input_blob_hash',
            'created_at',
        ),
        'NEW.generation!=OLD.generation+1',
        _TERMINAL_ESCAPE,
        _ALLOWED_MOVES,
    ),
)

_ATTEMPT_GUARD = _guard(
    'improvement_operation_attempt_scope',
    'INSERT',
    _ATTEMPTS,
    'operation_call_scope_mismatch',
    _any(
        "NEW.status!='reserved'",
        'NEW.engine_at IS NOT NULL',
        'NOT EXISTS '
        + _probe(
            f'{_OPERATIONS} o JOIN agent_calls c ON c.id=NEW.call_id',
            'o.id=NEW.operation_id',
            'o.brain_id=NEW.brain_id',
            'NEW.attempt=o.attempt+1',
            '(('
            + _all("o.status='pending'", 'o.attempt=0', 'NEW.attempt=1')
            + ') OR ('
            + _all(
                "o.status IN ('not_run','interrupted')",
                'o.attempt=1',
                'NEW.attempt=2',
                'EXISTS '
                + _probe(
                    f'{_ATTEMPTS} p JOIN agent_calls pc ON pc.id=p.call_id',
                    'p.operation_id=o.id',
                    'p.brain_id=o.brain_id',
                    'p.attempt=1',
                    'p.status=o.status',
                    _SECOND_TRY_ALLOWED,
                ),
            )
            + '))',
            'c.brain_id=o.brain_id',
            'c.purpose=o.purpose',
            "c.context_ref='improvement:'||o.experiment_id",
            "c.mirror_ref='improvement_operation:'||o.id",
            "c.reason_ref='improvement_operation:'||o.id||':attempt:'||NEW.attempt",
            'c.attempt=NEW.attempt',
            "c.status='reserved'",
            'c.engine_at IS NULL',
        ),
    ),
)

_ATTEMPT_UPDATE_GUARD = _guard(
    'improvement_operation_attempt_update',
    'UPDATE',
    _ATTEMPTS,
    'immutable_operation_attempt_identity',
    _any(
        _changed('operation_id', 'brain_id', 'attempt', 'call_id', 'created_at'),
        f'OLD.status IN ({_TERMINAL_LIST})',
        '(OLD.engine_at IS NOT NULL AND NEW.engine_at IS NOT OLD.engine_at)',
        '(NEW.engine_at IS NOT NULL AND NOT EXISTS '
        + _probe(
            'agent_calls c',
            'c.id=OLD.call_id',
            'c.engine_at=NEW.engine_at',
            "c.status IN ('running','ok','error','interrupted')",
        )
        + ')',
    ),
)

_RESULT_JOIN = f'{_OPERATIONS} o JOIN {_RESULTS} r ON r.operation_id=o.id AND r.brain_id=o.brain_id'
_OWN_OPERATION = (
    'o.id=NEW.operation_id',
    'o.brain_id=NEW.brain_id',
    'o.experiment_id=NEW.experiment_id',
)

_PUBLICATION_GUARD = _guard(
    'improvement_proposal_publication_scope',
    'INSERT',
    'improvement_proposal_publications',
    'proposal_publication_scope_mismatch',
    'NOT EXISTS '
    + _probe(
        _RESULT_JOIN,
        *_OWN_OPERATION,
        "o.kind IN ('propose','repair')",
        "o.status='completed'",
        'r.id=NEW.result_id',
        'r.attempt=o.attempt',
    ),
)

_GENERATED_GUARD = _guard(
    'improvement_generated_candidate_scope',
    'INSERT',
    'improvement_generated_candidates',
    'generated_candidate_scope_mismatch',
    'NOT EXISTS '
    + _probe(
        f'improvement_proposal_publications p JOIN {_CANDIDATES} c ON '
        + _all('c.experiment_id=p.experiment_id', 'c.brain_id=p.brain_id'),
        'p.experiment_id=NEW.experiment_id',
        'p.brain_id=NEW.brain_id',
        'p.operation_id=NEW.operation_id',
        'p.result_id=NEW.result_id',
        'c.id=NEW.candidate_id',
        'c.ordinal=NEW.ordinal',
    ),
)

_RECEIPT_GUARD = _guard(
    'improvement_semantic_receipt_scope',
    'INSERT',
    'improvement_semantic_receipts',
    'semantic_receipt_scope_mismatch',
    'NOT EXISTS '
    + _probe(
        _RESULT_JOIN,
        *_OWN_OPERATION,
        "o.kind='semantic'",
        "o.status='completed'",
        'o.candidate_id=NEW.candidate_id',
        'r.id=NEW.result_id',
        'r.attempt=o.attempt',
    ),
)

SCHEMA = (
    _PREPARATIONS_TABLE,
    _TRIAL_LINKS_TABLE,
    _OPERATIONS_TABLE,
    *_SINGLETON_INDEXES,
    f'CREATE INDEX improvement_operations_experiment ON {_OPERATIONS}(brain_id,experiment_id,id)',
    _ATTEMPTS_TABLE,
    _OBSERVATIONS_TABLE,
    _RESULTS_TABLE,
    _PUBLICATIONS_TABLE,
    _GENERATED_TABLE,
    _RECEIPTS_TABLE,
    _PREPARATION_GUARD,
    _TRIAL_LINK_GUARD,
    _ARM_FENCE_GUARD,
    _OPERATION_GUARD,
    _OPERATION_UPDATE_GUARD,
    _guard('improvement_operation_delete', 'DELETE', _OPERATIONS, 'immutable_operation_history'),
    _ATTEMPT_GUARD,
    _ATTEMPT_UPDATE_GUARD,
    _guard(
        'improvement_operation_attempt_delete',
        'DELETE',
        _ATTEMPTS,
        'immutable_operation_attempt_history',
    ),
    _PUBLICATION_GUARD,
    _GENERATED_GUARD,
    _RECEIPT_GUARD,
)

IMMUTABLE = (
    'improvement_preparations',
    'improvement_preparation_trial_links',
    'improvement_operation_observations',
    _RESULTS,
    'improvement_proposal_publications',
    'improvement_generated_candidates',
    'improvement_semantic_receipts',
)

# Schema versions 10 and up layer these checks on top of the recipe view check,
# each from the version that introduced it.
_LATER_LAYERS = (
    (11, 'improvement_activation_schema'),
    (12, 'improvement_canary_schema'),
    (13, 'improvement_routing_schema'),
    (14, 'improvement_agent_schema'),
    (15, 'improvement_bundle_schema'),
    (16, 'improvement_team_schema'),
    (17, 'improvement_library_schema'),
)
_OBJECT_NAME = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|INDEX|TRIGGER) ([a-z_][a-z_0-9]*)')


def _squash(sql):
    return ' '.join(sql.split()).rstrip(';')


def _expected_statements():
    frozen = [
        _guard(
            f'{table}_{event.lower()}',
            event,
            table,
            'immutable_improvement_history',
        )
        for table in IMMUTABLE
        for event in ('UPDATE', 'DELETE')
    ]
    return [*SCHEMA, *frozen]


def _check_composed(connection, version, conflict):
    from improvement_compose_schema import assert_roles_installed

    try:
        assert_roles_installed(connection)
        if version == 9:
            importlib.import_module('improvement_recipe_schema').assert_installed(connection)
        elif version in range(10, 18):
            importlib.import_module('improvement_recipe_view_schema').assert_installed(connection)
            for since, module in _LATER_LAYERS:
                if version >= since:
                    importlib.import_module(module).assert_installed(connection)
    except conflict as exc:
        raise conflict('operation_schema_changed') from exc


def assert_installed(connection):
    """Refuse to start role work when the DB guards differ from what this code expects.

    Older drafts that shared a schema number can still be read, but their guards
    no longer give authority over roles. The check never rewrites history, never
    blocks cancel, policy-off or settlement, and never caches a passing result.
    """
    from improvement_store import ConflictError, SchemaError, SCHEMA_VERSION

    row = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    if not row or row[0] not in (*range(1, 17), SCHEMA_VERSION):
        raise SchemaError('unsupported_improvement_schema')
    version = row[0]
    if version in range(8, 18):
        _check_composed(connection, version, ConflictError)
        return
    stored = {
        entry['name']: _squash(entry['sql'] or '')
        for entry in connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE name LIKE 'improvement_%'"
        )
    }
    for statement in _expected_statements():
        if stored.get(_OBJECT_NAME.match(statement)[1]) != _squash(statement):
            raise ConflictError('operation_schema_changed')
