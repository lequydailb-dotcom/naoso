"""Tables that make trial runs durable, stored in the shared improvement database (M1).

Every statement is assembled from its column and constraint clauses; the resulting SQL text
must never change, because installed databases are checked against it."""

_TRIAL_ATTEMPT_KEY = 'trial_id TEXT NOT NULL,brain_id TEXT NOT NULL,attempt INTEGER NOT NULL'
_TRIAL_REF = 'FOREIGN KEY(trial_id,brain_id) REFERENCES improvement_trials(id,brain_id)'
_ATTEMPT_REF = (
    'FOREIGN KEY(trial_id,attempt) REFERENCES improvement_trial_attempts(trial_id,attempt)'
)
_CREATED = 'created_at REAL NOT NULL'
_STAMPS = 'created_at REAL NOT NULL,updated_at REAL NOT NULL'


def _create(table: str, *clauses: str) -> str:
    return 'CREATE TABLE ' + table + '(' + ','.join(clauses) + ')'


SCHEMA: tuple[str, ...] = (
    _create(
        'improvement_trials',
        'id TEXT PRIMARY KEY',
        'brain_id TEXT NOT NULL',
        'logical_key TEXT NOT NULL',
        'request_hash TEXT NOT NULL',
        'request_json TEXT NOT NULL',
        'status TEXT NOT NULL',
        'generation INTEGER NOT NULL',
        'attempt INTEGER NOT NULL',
        _STAMPS,
        'UNIQUE(brain_id,logical_key)',
        'UNIQUE(id,brain_id)',
    ),
    _create(
        'improvement_trial_attempts',
        _TRIAL_ATTEMPT_KEY,
        'status TEXT NOT NULL',
        'call_id INTEGER NOT NULL UNIQUE',
        'lease_token TEXT',
        'lease_until REAL',
        'writer_hash TEXT',
        'engine_at REAL',
        'materialization_hash TEXT',
        'workspace_json TEXT',
        'result_json TEXT',
        'failure_reason TEXT',
        _STAMPS,
        'PRIMARY KEY(trial_id,attempt)',
        _TRIAL_REF,
        'FOREIGN KEY(call_id) REFERENCES agent_calls(id)',
    ),
    _create(
        'improvement_trial_observations',
        _TRIAL_ATTEMPT_KEY,
        'sequence INTEGER NOT NULL',
        'kind TEXT NOT NULL',
        'payload_hash TEXT NOT NULL',
        'blob_hashes_json TEXT NOT NULL',
        'late INTEGER NOT NULL',
        _CREATED,
        'PRIMARY KEY(trial_id,attempt,sequence)',
        _TRIAL_REF,
        _ATTEMPT_REF,
    ),
    _create(
        'improvement_trial_results',
        'id TEXT PRIMARY KEY',
        _TRIAL_ATTEMPT_KEY,
        'result_hash TEXT NOT NULL',
        'blob_hash TEXT NOT NULL',
        _CREATED,
        'UNIQUE(trial_id,attempt,result_hash)',
        _TRIAL_REF,
        _ATTEMPT_REF,
    ),
    _create(
        'improvement_trial_owner_decisions',
        'id INTEGER PRIMARY KEY AUTOINCREMENT',
        _TRIAL_ATTEMPT_KEY,
        'criterion_id TEXT NOT NULL',
        'output_hash TEXT NOT NULL',
        'contract_hash TEXT NOT NULL',
        "verdict TEXT NOT NULL CHECK(verdict IN ('pass','fail','unknown'))",
        'actor TEXT NOT NULL',
        _CREATED,
        _TRIAL_REF,
        _ATTEMPT_REF,
    ),
    _create(
        'improvement_trial_artifacts',
        _TRIAL_ATTEMPT_KEY,
        'path TEXT NOT NULL',
        'content_hash TEXT NOT NULL',
        'byte_size INTEGER NOT NULL',
        _CREATED,
        'PRIMARY KEY(trial_id,attempt)',
        _TRIAL_REF,
        _ATTEMPT_REF,
    ),
    _create(
        'improvement_trial_receipts',
        _TRIAL_ATTEMPT_KEY,
        'content_hash TEXT NOT NULL',
        _CREATED,
        'PRIMARY KEY(trial_id,attempt)',
        _TRIAL_REF,
        _ATTEMPT_REF,
    ),
    _create(
        'improvement_trial_contexts',
        'id TEXT PRIMARY KEY',
        'brain_id TEXT NOT NULL',
        'experiment_id TEXT NOT NULL',
        'request_hash TEXT NOT NULL',
        'context_hash TEXT NOT NULL',
        'binding_hash TEXT NOT NULL',
        'blob_hashes_json TEXT NOT NULL',
        'scope_hash TEXT NOT NULL',
        'grant_hash TEXT NOT NULL',
        'engine_config_hash TEXT NOT NULL',
        'policy_version INTEGER NOT NULL',
        'target_generations_json TEXT NOT NULL',
        _CREATED,
        'UNIQUE(brain_id,experiment_id)',
        'UNIQUE(id,brain_id)',
    ),
    _create(
        'improvement_trial_context_grants',
        'context_id TEXT PRIMARY KEY',
        'brain_id TEXT NOT NULL',
        'generation INTEGER NOT NULL',
        "status TEXT NOT NULL CHECK(status IN ('active','revoked'))",
        'revoked_at REAL',
        'FOREIGN KEY(context_id,brain_id) REFERENCES improvement_trial_contexts(id,brain_id)',
    ),
)

# Append-only tables: rows are written once and never updated or deleted.
IMMUTABLE = (
    'improvement_trial_observations',
    'improvement_trial_artifacts',
    'improvement_trial_receipts',
    'improvement_trial_owner_decisions',
    'improvement_trial_results',
    'improvement_trial_contexts',
)
