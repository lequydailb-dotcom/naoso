"""Per-turn trace store behind the adaptive context runtime.

Each chat turn gets a stable task id and step id. Around them this module keeps a small SQLite
ledger (``runtime.db``) of metadata only: payload sizes, real token usage, quota reservations,
capability leases, read/write invocations, evidence references and encrypted orchestrator
checkpoints.

Privacy rule: no raw prompt, message, tool argument, tool result or secret is ever written. Event
payloads pass an allowlist, sources are stored as hashes, and the only task text kept (objective
and task state) arrives already encrypted ("enc:" ciphertext). Every public method is best-effort:
a broken store degrades to a neutral answer instead of breaking the chat turn."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import inspect
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
import uuid
import dataclasses
from pathlib import Path
from typing import Any, Callable

import config
import quota_scheduler  # shared tokens-per-minute ledger fed by every model caller
import sqlite_tune


RUNTIME_VERSION = 'adaptive-v7'
RESOLVER_POLICY_VERSION = 'deterministic-shadow-v1'
COMPILER_POLICY_VERSION = 'adaptive-compiler-shadow-v1'
REGISTRY_REVISION = 'legacy-live'
MODEL_PROFILE_REVISION = 'settings-live'

# Paths whose task state is checkpointed (encrypted, append-only). The read-only orchestrator and
# the workflow graph share the same tables.
CHECKPOINTED_PATHS = frozenset({'orchestrator', 'workflow'})

_ACTIVE_TRACE: contextvars.ContextVar[TurnTrace | None]
_ACTIVE_TRACE = contextvars.ContextVar('naota_context_runtime_trace', default=None)


@dataclasses.dataclass
class TurnTrace:
    task_id: str
    step_id: str
    session_id: str
    channel: str
    had_error: bool = False
    expected_version: int = 1
    registry_revision: str = 'registry-unavailable'
    model_profile_revision: str = 'models-unavailable'
    execution_path: str = 'unassigned'
    canary_bucket: int | None = None
    canary_policy_version: str = ''


@dataclasses.dataclass(frozen=True)
class QuotaAdmission:
    allowed: bool
    reservation_id: str
    reason: str
    requested_tokens: int
    used_tokens: int
    limit_tokens: int
    remaining_tokens: int


def current_trace() -> TurnTrace | None:
    """Trace bound to the running context, if any."""
    return _ACTIVE_TRACE.get(None)


def bind_trace(trace: TurnTrace | None):
    """Bind ``trace`` to the current context; hand the token to ``reset_trace`` later."""
    token = _ACTIVE_TRACE.set(trace)
    return token


def reset_trace(token):
    _ACTIVE_TRACE.reset(token)


def event_fields(trace: TurnTrace | None) -> dict:
    return {'task_id': trace.task_id, 'step_id': trace.step_id} if trace else {}


def _compact_json(value: Any, *, sort: bool = False) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=sort, separators=(',', ':'))


def _json_size(value: object) -> int:
    try:
        return len(_compact_json(value))
    except Exception:
        return len(str(value or ''))


def _content_chars(content: object) -> int:
    """Character count of a message body; dicts are measured as JSON and never kept."""
    if isinstance(content, list):
        return sum(map(_content_chars, content))
    if isinstance(content, dict):
        return _json_size(content)  # measured in memory only
    return len(content) if isinstance(content, str) else len(str(content or ''))


# (bucket, header that opens that block inside a system prompt)
_SYSTEM_MARKERS: tuple = (
    ('memory_index_chars', '# === BỘ NHỚ DÀI HẠN'),
    ('agentic_contract_chars', '# === LỚP AGENTIC'),
    ('capability_summary_chars', '# === NĂNG LỰC NAOTA'),
    ('skill_router_chars', '# === SKILL KHẢ DỤNG'),
    ('usage_hint_chars', '# === MỨC DÙNG HÔM NAY'),
    ('channel_contract_chars', '# === KÊNH HỘI THOẠI HIỆN TẠI'),
    ('provider_identity_chars', '[Sự thật hệ thống'),
)
_SYSTEM_PARTS = ['core_contract_chars', *(name for name, _text in _SYSTEM_MARKERS)]
_SYSTEM_PARTS.append('unclassified_system_chars')


def _system_attribution(content: object, primary: bool) -> dict[str, int]:
    """Split one system message into its marked blocks and return only their lengths."""
    sizes = dict.fromkeys(_SYSTEM_PARTS, 0)
    if isinstance(content, str):
        found = sorted(
            (content.find(text), name) for name, text in _SYSTEM_MARKERS if text in content
        )
        edges = [offset for offset, _name in found] + [len(content)]
        # Text before the first marker belongs to the core contract, but only in the first
        # system message; any later system message counts it as unclassified.
        sizes['core_contract_chars' if primary else 'unclassified_system_chars'] += edges[0]
        for (offset, name), stop in zip(found, edges[1:]):
            sizes[name] += stop - offset
        return sizes
    sizes['unclassified_system_chars'] = _content_chars(content)
    return sizes


_ROLE_BUCKET = {
    'system': 'system_chars',
    'user': 'user_chars',
    'assistant': 'assistant_chars',
    'tool': 'tool_result_chars',
}
_ROLE_TOTALS = ('system_chars', 'user_chars', 'assistant_chars', 'tool_result_chars', 'other_chars')


def _is_user_message(item: Any) -> bool:
    return isinstance(item, dict) and str(item.get('role') or '') == 'user'


def payload_attribution(messages, tools=None, chars_per_token: float = 3.0) -> dict[str, Any]:
    """Size metadata for an outgoing request. Never returns any of the content itself.

    The token figure is a plain chars/ratio estimate, meant for observation; real provider usage
    is reconciled later and is what calibration relies on."""
    items = list(messages or [])
    by_role = dict.fromkeys(_ROLE_TOTALS, 0)
    by_block = dict.fromkeys(_SYSTEM_PARTS, 0)
    user_spots = [index for index, item in enumerate(items) if _is_user_message(item)]
    newest_user = user_spots[-1] if user_spots else -1
    earlier_user = latest_user = 0
    system_messages = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            by_role['other_chars'] += _content_chars(item)
            continue
        role = str(item.get('role') or 'other')
        size = _content_chars(item.get('content'))
        by_role[_ROLE_BUCKET.get(role, 'other_chars')] += size
        if role == 'system':
            split = _system_attribution(item.get('content'), primary=system_messages == 0)
            system_messages += 1
            for part, part_size in split.items():
                by_block[part] += part_size
        elif role == 'user' and index == newest_user:
            latest_user += size
        elif role == 'user':
            earlier_user += size
    schema_chars = _json_size(tools) if tools else 0
    wire = _json_size(messages or []) + schema_chars
    per_token = max(1.0, float(chars_per_token or 3.0))
    summary = {**by_role, **by_block}
    summary['history_user_chars'] = earlier_user
    summary['current_user_chars'] = latest_user
    summary['message_count'] = len(items)
    summary['tool_count'] = len(tools or [])
    summary['tool_schema_chars'] = schema_chars
    summary['wire_chars'] = wire
    summary['estimated_input_tokens'] = int(math.ceil(wire / per_token)) if wire else 0
    summary['estimate_method'] = 'chars_ratio_observe_v1'
    summary['chars_per_token'] = per_token
    return summary


# ---------------------------------------------------------------------------- storage layout

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runtime_tasks (id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL, brain TEXT NOT NULL, channel TEXT NOT NULL,
    status TEXT NOT NULL, version INTEGER NOT NULL, runtime_version TEXT NOT NULL,
    resolver_policy_version TEXT NOT NULL, compiler_policy_version TEXT NOT NULL,
    registry_revision TEXT NOT NULL, model_profile_revision TEXT NOT NULL,
    budget_json TEXT NOT NULL DEFAULT '{}', deadline_at REAL,
    execution_path TEXT NOT NULL DEFAULT 'unassigned', canary_bucket INTEGER,
    canary_policy_version TEXT NOT NULL DEFAULT '', actor_hash TEXT NOT NULL DEFAULT '',
    objective_encrypted TEXT NOT NULL DEFAULT '', active_state_encrypted TEXT NOT NULL DEFAULT '',
    orchestration_status TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
    updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runtime_steps (id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
    attempt INTEGER NOT NULL, status TEXT NOT NULL, provider TEXT, model TEXT,
    estimated_input_tokens INTEGER, actual_input_tokens INTEGER, actual_output_tokens INTEGER,
    started_at REAL NOT NULL, completed_at REAL, error_code TEXT, parent_step_id TEXT,
    step_kind TEXT NOT NULL DEFAULT 'turn', objective_hash TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (task_id) REFERENCES runtime_tasks (id));
CREATE TABLE IF NOT EXISTS runtime_events (seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL, step_id TEXT,
    event_type TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_runtime_events_task ON runtime_events (task_id, seq);
CREATE TABLE IF NOT EXISTS runtime_evidence_refs (id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL, step_id TEXT NOT NULL,
    source_type TEXT NOT NULL, source_ref_hash TEXT NOT NULL, trust TEXT NOT NULL,
    created_at REAL NOT NULL, FOREIGN KEY (task_id) REFERENCES runtime_tasks (id));
CREATE TABLE IF NOT EXISTS quota_reservations (id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL, step_id TEXT NOT NULL, provider TEXT NOT NULL,
    model TEXT NOT NULL, input_reserved INTEGER NOT NULL, output_reserved INTEGER NOT NULL,
    status TEXT NOT NULL, expires_at REAL NOT NULL, created_at REAL NOT NULL,
    actual_input_tokens INTEGER NOT NULL DEFAULT 0, actual_output_tokens INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_quota_reservations_model ON quota_reservations
    (provider, model, created_at);
CREATE TABLE IF NOT EXISTS runtime_capability_leases (id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL, step_id TEXT NOT NULL,
    capability_id TEXT NOT NULL, capability_revision TEXT NOT NULL, schema_hash TEXT NOT NULL,
    actor_hash TEXT NOT NULL, allowed_effect TEXT NOT NULL, resource_scope_json TEXT NOT NULL,
    status TEXT NOT NULL, expires_at REAL NOT NULL, created_at REAL NOT NULL, invoked_at REAL,
    FOREIGN KEY (task_id) REFERENCES runtime_tasks (id));
CREATE INDEX IF NOT EXISTS idx_runtime_leases_task ON runtime_capability_leases
    (task_id, step_id, status);
CREATE TABLE IF NOT EXISTS runtime_invocations (id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL, step_id TEXT NOT NULL, lease_id TEXT NOT NULL,
    capability_id TEXT NOT NULL, capability_revision TEXT NOT NULL, args_hash TEXT NOT NULL,
    status TEXT NOT NULL, result_evidence_id TEXT, error_code TEXT, created_at REAL NOT NULL,
    updated_at REAL NOT NULL, FOREIGN KEY (task_id) REFERENCES runtime_tasks (id),
    FOREIGN KEY (lease_id) REFERENCES runtime_capability_leases (id));
CREATE INDEX IF NOT EXISTS idx_runtime_invocations_task ON runtime_invocations
    (task_id, step_id, status);
CREATE TABLE IF NOT EXISTS runtime_evidence (id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL, step_id TEXT NOT NULL,
    source_type TEXT NOT NULL, source_ref_hash TEXT NOT NULL, content_type TEXT NOT NULL,
    artifact_path TEXT NOT NULL, excerpt_encrypted TEXT NOT NULL, content_hash TEXT NOT NULL,
    trust TEXT NOT NULL, metadata_json TEXT NOT NULL, created_at REAL NOT NULL,
    expires_at REAL, FOREIGN KEY (task_id) REFERENCES runtime_tasks (id));
CREATE INDEX IF NOT EXISTS idx_runtime_evidence_task ON runtime_evidence
    (task_id, step_id, created_at);
CREATE TABLE IF NOT EXISTS runtime_checkpoints (id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL, sequence INTEGER NOT NULL,
    orchestration_status TEXT NOT NULL, state_encrypted TEXT NOT NULL,
    state_hash TEXT NOT NULL, runtime_version TEXT NOT NULL, registry_revision TEXT NOT NULL,
    created_at REAL NOT NULL, UNIQUE (task_id, sequence),
    FOREIGN KEY (task_id) REFERENCES runtime_tasks (id));
CREATE INDEX IF NOT EXISTS idx_runtime_checkpoints_task ON runtime_checkpoints
    (task_id, sequence DESC);
CREATE TABLE IF NOT EXISTS runtime_resource_locks (lock_key TEXT PRIMARY KEY,
    task_id TEXT NOT NULL, invocation_id TEXT NOT NULL,
    capability_id TEXT NOT NULL, acquired_at REAL NOT NULL, expires_at REAL NOT NULL);"""

# Columns that older databases lack, added in place as "table column type-and-default". The write
# ledger columns of runtime_invocations exist only through this list, also on a fresh database.
_ADDED_COLUMNS = [
    "runtime_tasks budget_json TEXT NOT NULL DEFAULT '{}'",
    'runtime_tasks deadline_at REAL',
    "runtime_tasks execution_path TEXT NOT NULL DEFAULT 'unassigned'",
    'runtime_tasks canary_bucket INTEGER',
    "runtime_tasks canary_policy_version TEXT NOT NULL DEFAULT ''",
    "runtime_tasks actor_hash TEXT NOT NULL DEFAULT ''",
    "runtime_tasks objective_encrypted TEXT NOT NULL DEFAULT ''",
    "runtime_tasks active_state_encrypted TEXT NOT NULL DEFAULT ''",
    "runtime_tasks orchestration_status TEXT NOT NULL DEFAULT ''",
    'runtime_steps parent_step_id TEXT',
    "runtime_steps step_kind TEXT NOT NULL DEFAULT 'turn'",
    "runtime_steps objective_hash TEXT NOT NULL DEFAULT ''",
    'quota_reservations actual_input_tokens INTEGER NOT NULL DEFAULT 0',
    'quota_reservations actual_output_tokens INTEGER NOT NULL DEFAULT 0',
    'runtime_invocations idempotency_key TEXT',
    "runtime_invocations effect TEXT NOT NULL DEFAULT 'read'",
    "runtime_invocations provider_request_id TEXT NOT NULL DEFAULT ''",
    "runtime_invocations resource_lock_key TEXT NOT NULL DEFAULT ''",
    "runtime_invocations confirmation_code TEXT NOT NULL DEFAULT ''",
    "runtime_invocations actor_hash TEXT NOT NULL DEFAULT ''",
    "runtime_invocations session_id TEXT NOT NULL DEFAULT ''",
    'runtime_invocations expires_at REAL',
]

# Built once the columns above exist. The unique idempotency key is the database-level guard
# against running one write twice; it does not depend on process memory.
_LATE_INDEXES = [
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_runtime_invocations_idempotency ON runtime_invocations'
    ' (idempotency_key) WHERE idempotency_key IS NOT NULL',
    'CREATE INDEX IF NOT EXISTS idx_runtime_invocations_pending ON runtime_invocations'
    ' (session_id, status, effect)',
]

# Tables keyed by task_id, cleared before runtime_tasks itself when old tasks expire.
_TASK_CHILD_TABLES = [
    'quota_reservations',
    'runtime_invocations',
    'runtime_capability_leases',
    'runtime_evidence',
    'runtime_evidence_refs',
    'runtime_events',
    'runtime_checkpoints',
    'runtime_steps',
]

# Event payload keys that could carry content; they are dropped whatever their value.
_REDACTED_KEYS = frozenset(
    'content prompt messages message user_message objective query response text body tools args'
    ' result secret source_ref path api_key access_token refresh_token'.split()
)

# Execution paths a layer may pin; anything else is recorded as 'legacy'. 'sources' is the
# selective-memory path and 'bot' a dedicated customer bot turn (already the lightest prompt);
# without their own names both would be reported as the full, most expensive path.
_PINNABLE_PATHS = {'fast', 'readonly', 'orchestrator', 'write', 'workflow', 'sources', 'bot'}

# Final states each kind of record accepts; anything else is stored as the failure fallback.
_STEP_END_STATES = frozenset(['COMPLETED', 'FAILED', 'TIMEOUT', 'SKIPPED', 'CANCELLED'])
_READ_END_STATES = frozenset(['SUCCEEDED', 'FAILED_VALIDATION', 'FAILED_FINAL', 'TIMEOUT'])
_WRITE_END_STATES = frozenset(['SUCCEEDED', 'FAILED_VALIDATION', 'FAILED_FINAL', 'UNKNOWN'])
_TASK_END_STATES = frozenset(['COMPLETED', 'COMPLETED_WITH_ERROR', 'FAILED', 'CANCELLED'])

_SCALARS = (str, int, float, bool)

# Columns set when an orchestrated task first stores its encrypted state.
_INIT_ASSIGNMENTS = 'actor_hash = ?, objective_encrypted = ?, active_state_encrypted = ?,'
_INIT_ASSIGNMENTS += ' orchestration_status = ?, budget_json = ?, deadline_at = ?'

# ---------------------------------------------------------------------------- SQL statements

_SQL_EXPIRE_RESERVATIONS = """UPDATE quota_reservations SET status = 'EXPIRED'
    WHERE expires_at <= ? AND status IN ('OBSERVED', 'ADMITTED')"""
_SQL_STALE_TASKS = 'SELECT id FROM runtime_tasks WHERE created_at < ?'
_SQL_SET_ROUTE = 'UPDATE runtime_steps SET provider = ?, model = ? WHERE id = ?'
_SQL_UNPIN = """UPDATE runtime_tasks SET execution_path = 'unassigned', canary_bucket = NULL,
    canary_policy_version = '', updated_at = ? WHERE id = ? AND execution_path = ?"""
_SQL_PIN_STATE = """SELECT execution_path, canary_bucket, canary_policy_version
    FROM runtime_tasks WHERE id = ?"""
_SQL_PIN = """UPDATE runtime_tasks SET execution_path = ?, canary_bucket = ?,
    canary_policy_version = ?, updated_at = ? WHERE id = ? AND execution_path = ?"""
_SQL_COUNT_INVOCATIONS = 'SELECT COUNT(*) FROM runtime_invocations WHERE task_id = ?'
_SQL_REBASE = """UPDATE runtime_tasks SET registry_revision = ?, updated_at = ?
    WHERE id = ? AND status = 'RUNNING' AND execution_path = 'unassigned'"""
_SQL_BUMP_ORCHESTRATED = """UPDATE runtime_tasks SET {assignments},
    version = version + 1, updated_at = ? WHERE id = ? AND version = ?
    AND status = 'RUNNING' AND execution_path IN ('orchestrator', 'workflow')"""
_SQL_NEXT_CHECKPOINT = """SELECT COALESCE(MAX(sequence), 0) + 1
    FROM runtime_checkpoints WHERE task_id = ?"""
_SQL_ORCHESTRATED_TASK = """SELECT * FROM runtime_tasks
    WHERE id = ? AND execution_path IN ('orchestrator', 'workflow')"""
_SQL_LATEST_CHECKPOINT = """SELECT * FROM runtime_checkpoints
    WHERE task_id = ? ORDER BY sequence DESC LIMIT 1"""
_SQL_FIRST_STEP = 'SELECT id FROM runtime_steps WHERE task_id = ? ORDER BY ordinal, id LIMIT 1'
_SQL_NEXT_ORDINAL = 'SELECT COALESCE(MAX(ordinal), 0) + 1 FROM runtime_steps WHERE task_id = ?'
_SQL_CLOSE_CHILD = """UPDATE runtime_steps SET status = ?, completed_at = ?, error_code = ?
    WHERE id = ? AND task_id = ? AND status = 'RUNNING'"""
_SQL_SUCCESSFUL_READ = """SELECT e.*, i.id AS invocation_id{extra}
    FROM runtime_invocations i JOIN runtime_evidence e ON e.id = i.result_evidence_id
    WHERE {filters} AND i.status = 'SUCCEEDED'
    AND (e.expires_at IS NULL OR e.expires_at > ?)
    ORDER BY i.updated_at DESC LIMIT 1"""
_SQL_TASK_USAGE = """SELECT COALESCE(SUM(actual_input_tokens), 0),
    COALESCE(SUM(actual_output_tokens), 0), COUNT(*) FROM quota_reservations
    WHERE task_id = ? AND status IN ('CONSUMED', 'RECONCILED')"""
_SQL_IN_FLIGHT = """SELECT COALESCE(SUM(input_reserved + output_reserved), 0)
    FROM quota_reservations WHERE provider = ? AND model = ? AND created_at >= ?
    AND status IN ('ADMITTED', 'OBSERVED')"""
_SQL_STEP_ESTIMATE = """UPDATE runtime_steps SET provider = ?, model = ?,
    estimated_input_tokens = COALESCE(estimated_input_tokens, 0) + ? WHERE id = ?"""
_SQL_STEP_USAGE = """UPDATE runtime_steps
    SET actual_input_tokens = COALESCE(actual_input_tokens, 0) + ?,
    actual_output_tokens = COALESCE(actual_output_tokens, 0) + ? WHERE id = ?"""
_SQL_CONSUME = """UPDATE quota_reservations SET status = 'CONSUMED',
    actual_input_tokens = ?, actual_output_tokens = ?
    WHERE id = ? AND task_id = ? AND status IN ('ADMITTED', 'EXPIRED')"""
_SQL_RELEASE = """UPDATE quota_reservations SET status = 'RELEASED'
    WHERE id = ? AND task_id = ? AND status = 'ADMITTED'"""
_SQL_LEASE = 'SELECT * FROM runtime_capability_leases WHERE id = ?'
_SQL_REVOKE_LEASE = """UPDATE runtime_capability_leases SET status = 'REVOKED'
    WHERE id = ? AND task_id = ? AND status = 'ACTIVE'"""
_SQL_SPEND_LEASE = """UPDATE runtime_capability_leases SET status = 'INVOKING', invoked_at = ?
    WHERE id = ? AND task_id = ? AND step_id = ? AND capability_id = ?
    AND capability_revision = ? AND schema_hash = ? AND actor_hash = ?
    AND allowed_effect IN ('none', 'read') AND status = 'ACTIVE' AND expires_at > ?"""
_SQL_LEASE_STATUS = 'UPDATE runtime_capability_leases SET status = ? WHERE id = ? AND task_id = ?'
_SQL_FINISH_READ = """UPDATE runtime_invocations SET status = ?, result_evidence_id = ?,
    error_code = ?, updated_at = ? WHERE id = ? AND task_id = ? AND status = 'RUNNING'"""
_SQL_BY_IDEMPOTENCY = """SELECT id, status, result_evidence_id, error_code
    FROM runtime_invocations WHERE idempotency_key = ?"""
_SQL_PURGE_LOCKS = 'DELETE FROM runtime_resource_locks WHERE expires_at <= ?'
_SQL_LOCK_HOLDER = 'SELECT invocation_id FROM runtime_resource_locks WHERE lock_key = ?'
_SQL_PENDING_WRITE = """SELECT * FROM runtime_invocations
    WHERE session_id = ? AND effect = 'write' AND status = 'PREPARED'
    AND confirmation_code = ? AND expires_at > ? ORDER BY created_at DESC LIMIT 1"""
_SQL_START_WRITE = """UPDATE runtime_invocations SET status = 'RUNNING', updated_at = ?
    WHERE id = ? AND effect = 'write' AND status = 'PREPARED'
    AND actor_hash = ? AND expires_at > ?"""
_SQL_FINISH_WRITE = """UPDATE runtime_invocations SET status = ?, result_evidence_id = ?,
    error_code = ?, provider_request_id = ?, updated_at = ?
    WHERE id = ? AND effect = 'write' AND status IN ('RUNNING', 'PREPARED')"""
_SQL_RESOLVE_WRITE = """UPDATE runtime_invocations SET status = ?, error_code = ?,
    updated_at = ?, result_evidence_id = COALESCE(NULLIF(?, ''), result_evidence_id)
    WHERE id = ? AND effect = 'write' AND status = 'UNKNOWN'"""
_SQL_DROP_LOCKS = 'DELETE FROM runtime_resource_locks WHERE invocation_id = ?'
_SQL_STRANDED_WRITES = """SELECT id, task_id, capability_id, resource_lock_key
    FROM runtime_invocations WHERE effect = 'write' AND status = 'RUNNING'
    AND updated_at < ?"""
_SQL_MARK_UNKNOWN = """UPDATE runtime_invocations SET status = 'UNKNOWN',
    error_code = 'process_restart', updated_at = ? WHERE id = ?"""
_SQL_EXPIRED_PREPARED = """SELECT id FROM runtime_invocations
    WHERE effect = 'write' AND status = 'PREPARED' AND expires_at <= ?"""
_SQL_MARK_EXPIRED = """UPDATE runtime_invocations SET status = 'FAILED_FINAL',
    error_code = 'confirmation_expired', updated_at = ? WHERE id = ?"""
_SQL_INVOCATION = 'SELECT * FROM runtime_invocations WHERE id = ?'
_SQL_EVIDENCE = 'SELECT * FROM runtime_evidence WHERE id = ?'
_SQL_EVIDENCE_EXPIRY = 'SELECT id, artifact_path, expires_at FROM runtime_evidence'
_SQL_CALIBRATION_SAMPLES = """SELECT estimated_input_tokens AS est,
    actual_input_tokens AS actual FROM runtime_steps
    WHERE provider = ? AND estimated_input_tokens > 0 AND actual_input_tokens > 0
    ORDER BY started_at DESC LIMIT ?"""
_SQL_OBSERVED_ESTIMATE = """UPDATE runtime_steps
    SET provider = COALESCE(NULLIF(?, ''), provider), model = COALESCE(NULLIF(?, ''), model),
    estimated_input_tokens = COALESCE(estimated_input_tokens, 0) + ? WHERE id = ?"""
_SQL_RECONCILE = """UPDATE quota_reservations SET status = 'RECONCILED',
    actual_input_tokens = ?, actual_output_tokens = ? WHERE id = (
    SELECT id FROM quota_reservations WHERE task_id = ? AND step_id = ?
    AND status IN ('OBSERVED', 'EXPIRED') ORDER BY created_at, id LIMIT 1)"""
_SQL_ESTIMATE_PAIRS = """SELECT estimated_input_tokens, actual_input_tokens FROM runtime_steps
    WHERE provider = ? AND model = ? AND estimated_input_tokens > 0
    AND actual_input_tokens > 0 ORDER BY started_at DESC LIMIT ?"""
_SQL_FINISH_TASK = """UPDATE runtime_tasks SET status = ?, version = version + 1,
    updated_at = ? WHERE id = ? AND version = ?"""
_SQL_FINISH_STEP = """UPDATE runtime_steps SET status = ?, completed_at = ?, error_code = ?
    WHERE id = ?"""
_SQL_RECENT_TASKS = """SELECT id, channel, status, execution_path, canary_bucket,
    canary_policy_version, registry_revision, created_at, updated_at FROM runtime_tasks
    WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?"""
_SQL_USAGE_BY_TASK = """SELECT task_id, provider, model,
    SUM(COALESCE(estimated_input_tokens, 0)) est, SUM(COALESCE(actual_input_tokens, 0)) ain,
    SUM(COALESCE(actual_output_tokens, 0)) aout
    FROM runtime_steps WHERE task_id IN ({slots}) GROUP BY task_id"""
_SQL_TASK_EVENTS = """SELECT task_id, event_type, payload_json FROM runtime_events
    WHERE task_id IN ({slots}) ORDER BY seq"""
_SQL_TASK = 'SELECT * FROM runtime_tasks WHERE id = ?'
_SQL_EVENTS = """SELECT event_type, payload_json, created_at FROM runtime_events
    WHERE task_id = ? ORDER BY seq"""


def _placeholders(count: int) -> str:
    return ','.join('?' * count)


def _insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    sql = f'INSERT INTO {table}({",".join(row)}) VALUES({_placeholders(len(row))})'
    conn.execute(sql, [*row.values()])


def _clip(value: Any, limit: int, empty: str = '') -> str:
    return str(value or empty)[:limit]


def _token_count(value: Any) -> int:
    return max(0, int(value or 0))


def _tally(counter: dict, key) -> None:
    counter[key] = counter.get(key, 0) + 1


def _number_or(convert: Callable[[], Any], fallback):
    try:
        value = convert()
    except (OverflowError, TypeError, ValueError):
        value = fallback
    return value


# ---------------------------------------------------------------------------- report payloads


def _picked(report: dict, spec: list, extra: dict | None = None) -> dict:
    """Build an event payload from a report following a (key, how, default) field table.

    how: 'or' -> value or default, 'get' -> value with default when missing, 'flag' -> bool of
    that, 'list' -> items joined by commas, 'list20' -> first 20 items joined, 'const' -> the
    default itself, 'extra' -> taken from ``extra``."""
    picked = {}
    for key, how, default in spec:
        if how == 'or':
            picked[key] = report.get(key) or default
        elif how == 'get':
            picked[key] = report.get(key, default)
        elif how == 'flag':
            picked[key] = bool(report.get(key, default))
        elif how in ('list', 'list20'):
            items = report.get(key) or []
            picked[key] = ','.join(str(item) for item in (items[:20] if how == 'list20' else items))
        elif how == 'const':
            picked[key] = default
        else:
            picked[key] = (extra or {})[key]
    return picked


_RESOLVER_FIELDS = [
    ('policy_version', 'get', None),
    ('registry_revision', 'get', None),
    ('pinned_registry_revision', 'extra', None),
    ('revision_mismatch', 'extra', None),
    ('query_hash', 'get', None),
    ('query_term_count', 'get', 0),
    ('candidate_count', 'get', 0),
    ('selection_reason', 'or', ''),
    ('selected_count', 'get', 0),
    ('selected_ids', 'extra', None),
    ('filtered_counts', 'extra', None),
    ('miss_class', 'or', ''),
    ('cutoff', 'get', 0),
    ('cutoff_reason', 'or', ''),
    ('top_score_gap', 'get', 0),
    ('embedding_candidate_count', 'get', 0),
    ('embedding_lexical_overlap', 'get', 0),
    ('latency_ms', 'get', 0),
]

_COMPILER_FIELDS = [
    ('status', 'or', 'unknown'),
    ('path', 'or', 'unknown'),
    ('policy_version', 'or', COMPILER_POLICY_VERSION),
    ('core_contract_version', 'or', ''),
    ('tokenizer_revision', 'or', ''),
    ('tokenizer_method', 'or', ''),
    ('renderer_revision', 'or', ''),
    ('tokenizer_confidence', 'get', 0),
    ('capsule_hash', 'or', ''),
    ('estimated_input_tokens', 'get', 0),
    ('system_tokens', 'get', 0),
    ('user_tokens', 'get', 0),
    ('tool_tokens', 'get', 0),
    ('max_input_tokens', 'get', 0),
    ('reserved_output_tokens', 'get', 0),
    ('budget_source', 'or', ''),
    ('hard_context_known', 'flag', False),
    ('budget_utilization', 'get', 0),
    ('candidate_count', 'get', 0),
    ('selected_count', 'get', 0),
    ('excluded_count', 'get', 0),
    ('selected_ids', 'list20', None),
    ('excluded_counts', 'extra', None),
    ('source_count', 'get', 0),
    ('source_map_hash', 'or', ''),
    ('preflight_decision', 'or', ''),
    ('preflight_reasons', 'list', None),
    ('quota_known', 'flag', False),
    ('observe_only', 'const', True),
    ('legacy_memory_owner', 'flag', True),
    ('legacy_history_owner', 'flag', True),
    ('calibration_samples', 'get', 0),
    ('median_abs_pct_error', 'get', 0),
    ('latency_ms', 'get', 0),
]

_QUALITY_FIELDS = [
    ('status', 'or', 'unknown'),
    ('reason_codes', 'list', None),
    ('confidence', 'get', 0),
    ('response_chars', 'get', 0),
]


def _requires_trace(fallback=None, *required: str):
    """Answer ``fallback`` at once when the trace argument, or any parameter named in
    ``required``, is empty: without them the method has nothing to record."""

    def decorate(method):
        signature = inspect.signature(method)
        needed = ('trace', *required)

        @functools.wraps(method)
        def guarded(*args, **kwargs):
            given = signature.bind(*args, **kwargs).arguments
            if all(given.get(name) for name in needed):
                return method(*args, **kwargs)
            return fallback

        return guarded

    return decorate


class ObserveRuntime:
    """SQLite-backed trace store. Public methods never raise into the chat turn."""

    def __init__(
        self,
        state_dir: Path | str | None = None,
        settings_reader: Callable[[], dict] | None = None,
    ):
        self.state_dir = Path(state_dir) if state_dir else Path(config.STATE_DIR)
        self.path = self.state_dir / 'runtime.db'
        self._settings_reader = settings_reader if settings_reader else config.read_settings
        self._lock: threading.RLock = threading.RLock()
        self._db: sqlite3.Connection | None
        self._db = None  # opened lazily by _conn()
        self._cleaned: bool = False  # retention sweep already done in this process

    # ------------------------------------------------------------------ settings and storage

    def _runtime_settings(self) -> dict:
        # settings.json may be hand-edited into nonsense; a section that cannot be read turns
        # the runtime off rather than risk the chat socket.
        try:
            section = (self._settings_reader() or {}).get('context_runtime', {}) or {}
        except Exception:
            return {'mode': 'off'}
        return section if isinstance(section, dict) else {'mode': 'off'}

    def _policy(self) -> dict[str, Any]:
        section = self._runtime_settings()
        raw_days, raw_ratio = section.get('retention_days'), section.get('estimate_chars_per_token')
        days = _number_or(lambda: max(1, int(raw_days or 14)), 14)
        ratio = _number_or(lambda: max(1.0, float(raw_ratio or 3.0)), 3.0)
        policy = {'mode': str(section.get('mode') or 'observe').lower(), 'retention_days': days}
        # Content storage stays off no matter what the settings file claims.
        policy['store_content'] = False
        policy['export_enabled'] = bool(section.get('export_enabled', False))
        policy['chars_per_token'] = ratio
        return policy

    def enabled(self) -> bool:
        mode = self._policy()['mode']
        return mode in {'observe', 'shadow', 'canary', 'on'}

    def _conn(self):
        """The shared connection, opened (and swept once) on first use."""
        with self._lock:
            if self._db is None:
                self._db = self._open_store()
                self._cleanup_once()
            conn = self._db
        return conn

    def _open_store(self) -> sqlite3.Connection:
        Path(self.state_dir).mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        sqlite_tune.normal_if_wal(conn)  # skip the fsync on every commit, see sqlite_tune.py
        conn.execute('PRAGMA foreign_keys=ON')
        conn.executescript(_SCHEMA)
        known: dict[str, set] = {}
        for spec in _ADDED_COLUMNS:
            table, column, kind = spec.split(' ', 2)
            if table not in known:
                known[table] = {info[1] for info in conn.execute(f'PRAGMA table_info({table})')}
            if column not in known[table]:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')
        for statement in _LATE_INDEXES:
            conn.execute(statement)
        conn.commit()
        return conn

    def _cleanup_once(self):
        """Drop tasks older than the retention window, once per process."""
        conn = self._db
        if conn is None or self._cleaned:
            return
        self._cleaned = True
        oldest_kept = time.time() - 86400 * self._policy()['retention_days']
        with contextlib.suppress(Exception):
            stale = [row[0] for row in conn.execute(_SQL_STALE_TASKS, (oldest_kept,))]
            if stale:
                slots = _placeholders(len(stale))
                for table in [*_TASK_CHILD_TABLES, 'runtime_tasks']:
                    key = 'id' if table == 'runtime_tasks' else 'task_id'
                    conn.execute(f'DELETE FROM {table} WHERE {key} IN ({slots})', stale)
                conn.commit()

    def _guarded_tx(self, work, fallback=None, on_error=None):
        """Run ``work(conn)`` under the lock in one transaction. Any failure answers
        ``fallback``, or whatever ``on_error(exc)`` gives back when that is set."""
        try:
            with self._lock:
                conn = self._conn()
                with conn:
                    return work(conn)
        except Exception as exc:
            return on_error(exc) if on_error else fallback

    def _guarded_read(self, work, fallback=None, on_error=None):
        """Like ``_guarded_tx`` for queries that need no transaction."""
        try:
            with self._lock:
                return work(self._conn())
        except Exception as exc:
            return on_error(exc) if on_error else fallback

    def _fetch_dict(self, sql: str, params) -> dict | None:
        def query(conn):
            found = conn.execute(sql, params).fetchone()
            return dict(found) if found else None

        return self._guarded_read(query)

    @staticmethod
    def _safe_event_payload(data: dict | None) -> str:
        """Keep scalar metadata only; there is no route for raw content into an event."""
        kept = {}
        for key, value in (data or {}).items():
            if str(key).casefold() in _REDACTED_KEYS:
                continue
            name = str(key)[:80]
            if value is None or isinstance(value, _SCALARS):
                kept[name] = value[:2000] if isinstance(value, str) else value
            elif isinstance(value, (list, tuple)) and all(isinstance(v, _SCALARS) for v in value):
                # Lists of codes or ids are folded into one comma string; they used to be
                # dropped silently, which emptied reason_codes on quality events.
                kept[name] = ','.join(map(str, value))[:2000]
        return _compact_json(kept)

    def _log_event(self, conn, trace: TurnTrace, kind: str, data: dict | None = None) -> None:
        event = {'task_id': trace.task_id, 'step_id': trace.step_id, 'event_type': kind}
        event['payload_json'] = self._safe_event_payload(data)
        event['created_at'] = time.time()
        _insert(conn, 'runtime_events', event)

    @staticmethod
    def _expire_reservations(conn, now: float | None = None) -> None:
        conn.execute(_SQL_EXPIRE_RESERVATIONS, [float(now or time.time())])

    # ------------------------------------------------------------------ turn lifecycle

    @staticmethod
    def _live_revisions(brain: str) -> list:
        """Registry and model revisions to pin; the static labels when the registry fails."""
        revisions = [REGISTRY_REVISION, MODEL_PROFILE_REVISION]
        with contextlib.suppress(Exception):
            import capability_registry

            live = capability_registry.get_registry()
            revisions[0] = live.revision(brain)
            revisions[1] = live.model_revision()
        return revisions

    def start_turn(
        self,
        session_id: str,
        brain: str,
        channel: str,
        token_budget: dict[str, Any] | None = None,
        deadline_seconds: float | None = None,
    ) -> TurnTrace | None:
        if self.enabled() is False:
            return None
        registry_rev, model_rev = self._live_revisions(brain)
        fresh = TurnTrace(
            task_id=f'rt_{uuid.uuid4().hex}',
            step_id=f'rs_{uuid.uuid4().hex}',
            session_id=str(session_id or ''),
            channel=str(channel or 'unknown'),
            registry_revision=registry_rev,
            model_profile_revision=model_rev,
        )
        trace = fresh
        started = time.time()
        budget = token_budget
        if not isinstance(budget, dict):
            budget = {
                'mode': 'observe',
                'enforced': False,
                'input_tokens': None,
                'output_tokens': None,
            }
        deadline_at = None
        if deadline_seconds and deadline_seconds > 0:
            deadline_at = started + float(deadline_seconds)
        task = {
            'id': trace.task_id,
            'session_id': trace.session_id,
            'brain': str(brain or ''),
            'channel': trace.channel,
            'status': 'RUNNING',
            'version': 1,
            'runtime_version': RUNTIME_VERSION,
            'resolver_policy_version': RESOLVER_POLICY_VERSION,
            'compiler_policy_version': COMPILER_POLICY_VERSION,
            'registry_revision': trace.registry_revision,
            'model_profile_revision': trace.model_profile_revision,
            'budget_json': _compact_json(budget),
            'deadline_at': deadline_at,
            'execution_path': trace.execution_path,
            'canary_bucket': trace.canary_bucket,
            'canary_policy_version': trace.canary_policy_version,
            'created_at': started,
            'updated_at': started,
        }
        first_step = {'id': trace.step_id, 'task_id': trace.task_id, 'ordinal': 1, 'attempt': 1}
        first_step.update(status='RUNNING', started_at=started)

        def open_task(conn):
            self._expire_reservations(conn, started)
            _insert(conn, 'runtime_tasks', task)
            _insert(conn, 'runtime_steps', first_step)
            self._log_event(conn, trace, 'task.started', {'channel': trace.channel})
            return fresh

        return self._guarded_tx(open_task)

    @_requires_trace()
    def set_route(self, trace: TurnTrace | None, provider: str, model: str) -> None:
        shown = {'provider': provider or '?', 'model': model or '?'}

        def store(conn):
            conn.execute(_SQL_SET_ROUTE, [str(provider or '?'), str(model or '?'), trace.step_id])
            self._log_event(conn, trace, 'route.observed', shown)

        self._guarded_tx(store)

    @_requires_trace(False, 'path')
    def nha_ghim_duong(self, trace: TurnTrace | None, path: str) -> bool:
        """Give a pinned path back when the layer that pinned it could not serve the turn.

        A subscription shortcut may pin 'fast' and then fail (expired CLI token, provider
        refusal), so the turn falls back to the full engine. Keeping the pin would label that
        full run as the cheap path and inflate the savings report. Only the exact ``path`` the
        caller pinned is released, so one layer cannot undo another's pin. True if released."""
        note = {'execution_path': 'unassigned', 'reason': f'nha_ghim:{str(path)[:40]}'}

        def release(conn):
            released = conn.execute(_SQL_UNPIN, [time.time(), trace.task_id, str(path)]).rowcount
            if released:
                trace.execution_path = 'unassigned'
                trace.canary_bucket = None
                trace.canary_policy_version = ''
                self._log_event(conn, trace, 'canary.decision', note)
            return bool(released)

        return self._guarded_tx(release, False)

    @_requires_trace('legacy')
    def pin_execution_path(
        self,
        trace: TurnTrace | None,
        path: str,
        bucket: int | None,
        policy_version: str,
        reason: str = '',
    ) -> str:
        """Pin the execution path of a task and return the path that holds.

        A turn passes several layers (write, read-only, shortcut, selective sources). A layer
        that declines records 'legacy', which only means "nobody took it yet". So a real path
        may replace 'legacy' once, provided a different layer (different policy version) asks;
        the same layer re-pinning means its allocation changed mid-turn, and that is refused.
        A real path is never replaced, and 'legacy' never overwrites a real path."""
        wanted = path if path in _PINNABLE_PATHS else 'legacy'
        owner = _clip(policy_version, 120)

        def pin(conn):
            state = conn.execute(_SQL_PIN_STATE, [trace.task_id]).fetchone()
            held = str(state['execution_path'] or 'unassigned') if state else 'unassigned'
            previous_owner = str((state['canary_policy_version'] if state else '') or '')
            upgrade = held == 'legacy' and wanted != 'legacy' and previous_owner != owner
            if held == 'unassigned' or upgrade:
                conn.execute(_SQL_PIN, [wanted, bucket, owner, time.time(), trace.task_id, held])
                held = wanted
                decision = {'execution_path': held, 'bucket': bucket, 'policy_version': owner}
                decision['reason'] = _clip(reason, 120)
                if upgrade:
                    # Marks a turn lifted from legacy, as opposed to one pinned at once.
                    decision['nang_cap_tu'] = 'legacy'
                self._log_event(conn, trace, 'canary.decision', decision)
                state = conn.execute(_SQL_PIN_STATE, [trace.task_id]).fetchone()
            kept = state or {'canary_bucket': bucket, 'canary_policy_version': owner}
            trace.execution_path = held
            trace.canary_bucket = kept['canary_bucket']
            trace.canary_policy_version = _clip(kept['canary_policy_version'], 120)
            return held

        def fall_back(_exc):
            trace.execution_path = 'legacy'
            return 'legacy'

        return self._guarded_tx(pin, on_error=fall_back)

    @_requires_trace(False, 'revision')
    def rebase_registry_revision(
        self, trace: TurnTrace | None, revision: str, reason: str = 'source_changed'
    ) -> bool:
        """Move an unpinned task to a newer registry revision, before any tool has run."""
        new_revision = str(revision)[:120]

        def rebase(conn):
            untouched = not conn.execute(_SQL_COUNT_INVOCATIONS, [trace.task_id]).fetchone()[0]
            params = [new_revision, time.time(), trace.task_id]
            moved = untouched and conn.execute(_SQL_REBASE, params).rowcount == 1
            if moved:
                change = {'old_revision': trace.registry_revision, 'new_revision': new_revision}
                change['reason'] = _clip(reason, 120)
                trace.registry_revision = new_revision
                self._log_event(conn, trace, 'registry.rebased', change)
            return moved

        unpinned = trace.execution_path == 'unassigned'
        return self._guarded_tx(rebase, False) if unpinned else False

    @_requires_trace()
    def record_runtime_event(
        self, trace: TurnTrace | None, event_type: str, data: dict | None = None
    ) -> None:
        """Log an allowlisted metadata event; content keys are stripped as usual."""
        kind = re.sub(r'[^a-z0-9_.-]', '_', str(event_type or 'runtime.event').lower())[:120]
        self._guarded_tx(lambda conn: self._log_event(conn, trace, kind, data))

    # ------------------------------------------------------------------ orchestrator state

    def _bump_orchestrated(self, conn, trace: TurnTrace, assignments: str, values: list) -> bool:
        """Optimistic update of a running orchestrated task; True when this caller won."""
        sql = _SQL_BUMP_ORCHESTRATED.format(assignments=assignments)
        params = [*values, time.time(), trace.task_id, trace.expected_version]
        return conn.execute(sql, params).rowcount == 1

    def _append_checkpoint(self, conn, trace, sequence, status, state, state_hash, at) -> None:
        checkpoint_id = f'cp_{uuid.uuid4().hex}'
        row = {'id': checkpoint_id, 'task_id': trace.task_id, 'sequence': sequence}
        row['orchestration_status'] = status
        row['state_encrypted'] = state
        row['state_hash'] = _clip(state_hash, 128)
        row['runtime_version'] = RUNTIME_VERSION
        row['registry_revision'] = trace.registry_revision
        row['created_at'] = at
        _insert(conn, 'runtime_checkpoints', row)
        note = {'checkpoint_id': checkpoint_id, 'sequence': sequence}
        note['orchestration_status'] = status
        self._log_event(conn, trace, 'orchestrator.checkpoint', note)

    def _note_conflict(self, conn, trace: TurnTrace, kind: str, stage: str = '') -> None:
        detail = {'expected_version': trace.expected_version}
        if stage:
            detail['stage'] = stage
        self._log_event(conn, trace, kind, detail)

    def _versioned(self, trace: TurnTrace, work) -> bool:
        """Run an optimistic step; the in-memory version follows only after a commit."""
        won = self._guarded_tx(work, False) is True
        if won:
            trace.expected_version += 1
        return won

    @_requires_trace(False)
    def initialize_orchestrator(
        self,
        trace: TurnTrace | None,
        actor_hash: str,
        objective_encrypted: str,
        state_encrypted: str,
        state_hash: str,
        orchestration_status: str,
        budget: dict,
        deadline_at: float | None,
    ) -> bool:
        """Store the encrypted objective/state and checkpoint #1 in one optimistic transaction."""
        sealed = all(
            str(blob).startswith('enc:') for blob in (objective_encrypted, state_encrypted)
        )
        if not sealed or trace.execution_path not in CHECKPOINTED_PATHS:
            return False
        status = _clip(orchestration_status, 80, 'CREATED')
        budget_json = _compact_json(budget if isinstance(budget, dict) else {}, sort=True)
        values = [_clip(actor_hash, 128), objective_encrypted, state_encrypted, status]
        values += [budget_json, deadline_at]

        def initialize(conn):
            stamp = time.time()
            won = self._bump_orchestrated(conn, trace, _INIT_ASSIGNMENTS, values)
            if won:
                self._append_checkpoint(conn, trace, 1, status, state_encrypted, state_hash, stamp)
            else:
                self._note_conflict(conn, trace, 'orchestrator.version_conflict', 'initialize')
            return won

        return self._versioned(trace, initialize)

    @_requires_trace(False)
    def checkpoint_orchestrator(
        self,
        trace: TurnTrace | None,
        state_encrypted: str,
        state_hash: str,
        orchestration_status: str,
    ) -> bool:
        """Append an encrypted checkpoint and bump the task version atomically."""
        sealed = str(state_encrypted).startswith('enc:')
        if not sealed or trace.execution_path not in CHECKPOINTED_PATHS:
            return False
        status = _clip(orchestration_status, 80, 'RUNNING')
        assignments = 'active_state_encrypted = ?, orchestration_status = ?'

        def checkpoint(conn):
            stamp = time.time()
            sequence = conn.execute(_SQL_NEXT_CHECKPOINT, [trace.task_id]).fetchone()[0]
            won = self._bump_orchestrated(conn, trace, assignments, [state_encrypted, status])
            if won:
                ordinal = int(sequence or 1)
                self._append_checkpoint(
                    conn, trace, ordinal, status, state_encrypted, state_hash, stamp
                )
            else:
                self._note_conflict(conn, trace, 'orchestrator.version_conflict', 'checkpoint')
            return won

        return self._versioned(trace, checkpoint)

    def load_orchestrator_checkpoint(self, task_id: str) -> dict | None:
        """Latest checkpoint plus its task row, still encrypted; decryption is the caller's job."""
        key = [str(task_id)]

        def load(conn):
            task = conn.execute(_SQL_ORCHESTRATED_TASK, key).fetchone()
            latest = conn.execute(_SQL_LATEST_CHECKPOINT, key).fetchone()
            both = bool(task and latest)
            return {'task': dict(task), 'checkpoint': dict(latest)} if both else None

        return self._guarded_read(load)

    def resume_trace(self, task_id: str) -> TurnTrace | None:
        """Rebuild the trace of a checkpointed task, only if it is still on the pinned versions."""
        saved = self.load_orchestrator_checkpoint(task_id) or {}
        task, latest = saved.get('task') or {}, saved.get('checkpoint') or {}
        same_runtime = (
            task.get('runtime_version') == RUNTIME_VERSION == latest.get('runtime_version')
        )
        same_registry = latest.get('registry_revision') == task.get('registry_revision')
        resumable = (
            bool(saved) and task.get('status') == 'RUNNING' and same_runtime and same_registry
        )

        def rebuild(conn):
            first_step = conn.execute(_SQL_FIRST_STEP, [str(task_id)]).fetchone()
            if first_step:
                return TurnTrace(
                    task_id=str(task['id']),
                    step_id=str(first_step['id']),
                    session_id=str(task['session_id']),
                    channel=str(task['channel']),
                    expected_version=int(task['version']),
                    registry_revision=str(task['registry_revision']),
                    model_profile_revision=str(task['model_profile_revision']),
                    execution_path='orchestrator',
                    canary_bucket=task.get('canary_bucket'),
                    canary_policy_version=str(task.get('canary_policy_version') or ''),
                )

        return self._guarded_read(rebuild) if resumable else None

    @_requires_trace(False)
    def claim_orchestrator_resume(self, trace: TurnTrace | None) -> bool:
        """Optimistic claim so two workers never resume the same task together."""

        def claim(conn):
            won = self._bump_orchestrated(conn, trace, "orchestration_status = 'RESUMING'", [])
            if won:
                claimed = {'expected_version': trace.expected_version}
                self._log_event(conn, trace, 'orchestrator.resume_claimed', claimed)
            else:
                self._note_conflict(conn, trace, 'orchestrator.resume_conflict')
            return won

        checkpointed = trace.execution_path in CHECKPOINTED_PATHS
        return self._versioned(trace, claim) if checkpointed else False

    @_requires_trace()
    def create_child_step(
        self,
        trace: TurnTrace | None,
        step_kind: str,
        objective_hash: str,
        attempt: int = 1,
        parent_step_id: str | None = None,
    ) -> TurnTrace | None:
        """Open a sub-step with its own id; parallel steps do not race on the task version."""
        if trace.execution_path not in CHECKPOINTED_PATHS:
            return
        child_id = f'rs_{uuid.uuid4().hex}'
        opened = time.time()

        def open_step(conn):
            kind = _clip(step_kind, 80, 'read')
            tries = max(1, int(attempt or 1))
            ordinal = int(conn.execute(_SQL_NEXT_ORDINAL, [trace.task_id]).fetchone()[0] or 1)
            step = {'id': child_id, 'task_id': trace.task_id, 'ordinal': ordinal, 'attempt': tries}
            step['status'] = 'RUNNING'
            step['started_at'] = opened
            step['parent_step_id'] = parent_step_id or trace.step_id
            step['step_kind'] = kind
            step['objective_hash'] = _clip(objective_hash, 128)
            _insert(conn, 'runtime_steps', step)
            # Same task, own step id; a fresh child starts without the parent's error flag.
            child = dataclasses.replace(
                trace, step_id=child_id, execution_path='orchestrator', had_error=False
            )
            started = {'ordinal': ordinal, 'step_kind': kind, 'attempt': tries}
            self._log_event(conn, child, 'orchestrator.step_started', started)
            return child

        return self._guarded_tx(open_step)

    @_requires_trace(False)
    def finish_child_step(self, trace: TurnTrace | None, status: str, error_code: str = '') -> bool:
        if trace.execution_path not in CHECKPOINTED_PATHS:
            return False  # only orchestrated tasks have child steps
        final = status if status in _STEP_END_STATES else 'FAILED'
        code = _clip(error_code, 120)

        def close_step(conn):
            params = [final, time.time(), code, trace.step_id, trace.task_id]
            closed = conn.execute(_SQL_CLOSE_CHILD, params).rowcount == 1
            if closed:
                outcome = {'status': final, 'error_code': code}
                self._log_event(conn, trace, 'orchestrator.step_finished', outcome)
            return closed

        return self._guarded_tx(close_step, False)

    # ------------------------------------------------------------------ read evidence reuse

    def _latest_successful_read(self, extra: str, filters: str, params: list):
        return self._fetch_dict(_SQL_SUCCESSFUL_READ.format(extra=extra, filters=filters), params)

    def find_reusable_read(
        self,
        task_id: str,
        capability_id: str,
        capability_revision: str,
        args_hash: str,
        now: float | None = None,
    ) -> dict | None:
        """Evidence that may be reused: same task, capability revision and argument hash."""
        filters = 'i.task_id = ? AND i.capability_id = ? AND i.capability_revision = ?'
        filters += ' AND i.args_hash = ?'
        keys = [str(task_id), str(capability_id), str(capability_revision), str(args_hash)]
        with contextlib.suppress(Exception):
            keys.append(float(now or time.time()))
            return self._latest_successful_read('', filters, keys)

    def find_step_read_evidence(
        self, task_id: str, step_id: str, capability_id: str, capability_revision: str
    ) -> dict | None:
        """After a restart, a step that already succeeded reuses its evidence, no second read."""
        filters = 'i.task_id = ? AND i.step_id = ? AND i.capability_id = ?'
        filters += ' AND i.capability_revision = ?'
        keys = [str(task_id), str(step_id), str(capability_id), str(capability_revision)]
        return self._latest_successful_read(', i.args_hash', filters, [*keys, time.time()])

    # ------------------------------------------------------------------ quota

    def task_quota_usage(self, task_id: str) -> dict:
        """Token totals of a task, rebuilt from the durable reservation ledger."""

        def total(conn):
            spent_in, spent_out, rounds = conn.execute(_SQL_TASK_USAGE, [str(task_id)]).fetchone()
            usage = {'input_tokens': int(spent_in or 0), 'output_tokens': int(spent_out or 0)}
            usage['model_rounds'] = int(rounds or 0)
            return usage

        nothing = {'input_tokens': 0, 'output_tokens': 0, 'model_rounds': 0}
        return self._guarded_read(total, on_error=lambda _exc: nothing)

    def admit_quota(
        self,
        trace: TurnTrace | None,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        rolling_tpm_limit: int,
        window_seconds: int = 60,
    ) -> QuotaAdmission:
        """Reserve tokens against a rolling window; an unknown limit refuses (fails closed)."""
        want_in, want_out = _token_count(input_tokens), _token_count(output_tokens)
        asked = want_in + want_out
        ceiling = max(0, int(rolling_tpm_limit or 0))
        if not trace or ceiling <= 0 or asked <= 0:
            return QuotaAdmission(False, '', 'quota_unknown', asked, 0, ceiling, 0)
        now = time.time()
        window = max(1, min(int(window_seconds or 60), 3600))
        provider_key, model_key = provider or '?', model or '?'

        def admit(conn):
            self._expire_reservations(conn, now)
            # Only reservations still in flight are counted here. Settled usage is owned by
            # quota_scheduler, which also sees turns that never touch this store; counting it
            # in both places would throttle throughput for nothing.
            in_flight_params = [str(provider_key), str(model_key), now - window]
            pending = conn.execute(_SQL_IN_FLIGHT, in_flight_params).fetchone()[0]
            # Real usage from every other caller (background loops, tasks, reminders, bots).
            used = int(pending or 0) + quota_scheduler.used(provider, model, window, now)
            left = max(0, ceiling - used)
            figures = {'provider': provider_key, 'model': model_key, 'requested_tokens': asked}
            figures.update(used_tokens=used, limit_tokens=ceiling)
            if asked > left:
                figures.update(remaining_tokens=left, reason='rolling_tpm')
                self._log_event(conn, trace, 'quota.rejected', figures)
                return QuotaAdmission(False, '', 'rolling_tpm', asked, used, ceiling, left)
            ticket = f'qa_{uuid.uuid4().hex}'
            hold = {'id': ticket, 'task_id': trace.task_id, 'step_id': trace.step_id}
            hold.update(provider=provider_key, model=model_key)
            hold.update(input_reserved=want_in, output_reserved=want_out, status='ADMITTED')
            hold.update(expires_at=now + window, created_at=now)
            _insert(conn, 'quota_reservations', hold)
            conn.execute(_SQL_STEP_ESTIMATE, [provider_key, model_key, want_in, trace.step_id])
            figures['remaining_tokens'] = left - asked
            self._log_event(conn, trace, 'quota.admitted', figures)
            return QuotaAdmission(True, ticket, 'admitted', asked, used, ceiling, left - asked)

        def store_failed(_exc):
            return QuotaAdmission(False, '', 'quota_store_error', asked, 0, ceiling, 0)

        return self._guarded_tx(admit, on_error=store_failed)

    @_requires_trace(None, 'reservation_id')
    def consume_quota(
        self,
        trace: TurnTrace | None,
        reservation_id: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        spent = [_token_count(input_tokens), _token_count(output_tokens)]

        def consume(conn):
            # EXPIRED is accepted too: a stream longer than the window gets reaped mid-way, and
            # its real usage must still land or later turns would be over-admitted.
            matched = conn.execute(_SQL_CONSUME, [*spent, str(reservation_id), trace.task_id])
            if matched.rowcount == 1:
                conn.execute(_SQL_STEP_USAGE, [*spent, trace.step_id])
                usage = dict(zip(('input_tokens', 'output_tokens'), spent))
                self._log_event(conn, trace, 'usage.canary', usage)

        self._guarded_tx(consume)

    @_requires_trace(False, 'reservation_id')
    def release_quota(
        self, trace: TurnTrace | None, reservation_id: str, reason: str = 'setup_failed'
    ) -> bool:
        """Give back a reservation before the model call; never refunds tokens already sent."""
        note = {'reservation_id': str(reservation_id)[:120], 'reason': _clip(reason, 120)}

        def release(conn):
            freed = conn.execute(_SQL_RELEASE, [str(reservation_id), trace.task_id]).rowcount == 1
            if freed:
                self._log_event(conn, trace, 'quota.released', note)
            return freed

        return self._guarded_tx(release, False)

    # ------------------------------------------------------------------ capability leases

    @_requires_trace('')
    def create_capability_lease(
        self,
        trace: TurnTrace | None,
        capability_id: str,
        capability_revision: str,
        schema_hash: str,
        actor_hash: str,
        allowed_effect: str,
        resource_scope: dict,
        ttl_seconds: int = 120,
    ) -> str:
        # 'write' leases only serve the write ledger; claim_read_invocation still accepts
        # none/read alone in its SQL, so a write lease can never drive a read.
        if allowed_effect not in {'none', 'read', 'write'}:
            return ''
        lease_id = f'cl_{uuid.uuid4().hex}'
        issued = time.time()
        scope = resource_scope if isinstance(resource_scope, dict) else {}
        note = {'lease_id': lease_id, 'capability_id': capability_id}
        note.update(capability_revision=capability_revision, schema_hash=schema_hash)
        note['allowed_effect'] = allowed_effect

        def issue(conn):
            lease = {'id': lease_id, 'task_id': trace.task_id, 'step_id': trace.step_id}
            lease.update(capability_id=capability_id, capability_revision=capability_revision)
            lease.update(schema_hash=schema_hash, actor_hash=actor_hash)
            lease['allowed_effect'] = allowed_effect
            lease['resource_scope_json'] = _compact_json(scope, sort=True)
            lease['status'] = 'ACTIVE'
            lease['expires_at'] = issued + max(1, min(int(ttl_seconds or 120), 900))
            lease['created_at'] = issued
            _insert(conn, 'runtime_capability_leases', lease)
            self._log_event(conn, trace, 'lease.issued', note)
            return lease_id

        return self._guarded_tx(issue, '')

    def get_capability_lease(self, lease_id: str) -> dict | None:
        def load(conn):
            found = conn.execute(_SQL_LEASE, [str(lease_id)]).fetchone()
            if found:
                lease = dict(found)
                lease['resource_scope'] = json.loads(lease.pop('resource_scope_json') or '{}')
                return lease

        return self._guarded_read(load)

    @_requires_trace(False, 'lease_id')
    def revoke_capability_lease(
        self, trace: TurnTrace | None, lease_id: str, reason: str = 'cancelled'
    ) -> bool:
        note = {'lease_id': str(lease_id)[:120], 'reason': _clip(reason, 120)}

        def revoke(conn):
            revoked = conn.execute(_SQL_REVOKE_LEASE, [str(lease_id), trace.task_id]).rowcount
            if revoked == 1:
                self._log_event(conn, trace, 'lease.revoked', note)
            return revoked == 1

        return self._guarded_tx(revoke, False)

    @_requires_trace('')
    def claim_read_invocation(
        self,
        trace: TurnTrace | None,
        lease_id: str,
        capability_id: str,
        capability_revision: str,
        schema_hash: str,
        actor_hash: str,
        args_hash: str,
    ) -> str:
        """Spend a single-use lease before the I/O; only the argument hash is stored."""
        claimed_at = time.time()
        invocation_id = f'ri_{uuid.uuid4().hex}'
        lease_match = [claimed_at, lease_id, trace.task_id, trace.step_id, capability_id]
        lease_match += [capability_revision, schema_hash, actor_hash, claimed_at]

        def claim(conn):
            if conn.execute(_SQL_SPEND_LEASE, lease_match).rowcount != 1:
                refusal = {'lease_id': lease_id, 'capability_id': capability_id}
                refusal['reason'] = 'lease_mismatch_or_expired'
                self._log_event(conn, trace, 'invocation.rejected', refusal)
                return ''
            call = {'id': invocation_id, 'task_id': trace.task_id, 'step_id': trace.step_id}
            call.update(lease_id=lease_id, capability_id=capability_id)
            call.update(capability_revision=capability_revision, args_hash=args_hash)
            call.update(status='RUNNING', created_at=claimed_at, updated_at=claimed_at)
            _insert(conn, 'runtime_invocations', call)
            note = {'invocation_id': invocation_id, 'lease_id': lease_id}
            note.update(capability_id=capability_id, capability_revision=capability_revision)
            note['args_hash'] = args_hash
            self._log_event(conn, trace, 'invocation.started', note)
            return invocation_id

        return self._guarded_tx(claim, '')

    @_requires_trace(False)
    def finish_read_invocation(
        self,
        trace: TurnTrace | None,
        invocation_id: str,
        lease_id: str,
        status: str,
        evidence_id: str = '',
        error_code: str = '',
    ) -> bool:
        final = status if status in _READ_END_STATES else 'FAILED_FINAL'
        code = _clip(error_code, 120)
        lease_state = 'CONSUMED' if final == 'SUCCEEDED' else 'FAILED'
        note = {'invocation_id': invocation_id, 'lease_id': lease_id, 'status': final}
        note.update(evidence_id=evidence_id or '', error_code=code)

        def settle(conn):
            params = [final, _clip(evidence_id, 120), code, time.time(), invocation_id]
            closed = conn.execute(_SQL_FINISH_READ, [*params, trace.task_id]).rowcount == 1
            if closed:
                conn.execute(_SQL_LEASE_STATUS, [lease_state, lease_id, trace.task_id])
                self._log_event(conn, trace, 'invocation.finished', note)
            return closed

        return self._guarded_tx(settle, False)

    # ------------------------------------------------------------------ write ledger
    # Three independent guards each stop a duplicate write on their own: the unique
    # idempotency key, a per-resource lock, and conditional state moves
    # (PREPARED -> RUNNING -> final). An UNKNOWN write is never retried blindly; it is settled
    # by a read-back or by asking the user.

    def prepare_write_invocation(
        self,
        trace: TurnTrace | None,
        lease_id: str,
        capability_id: str,
        capability_revision: str,
        actor_hash: str,
        args_hash: str,
        idempotency_key: str,
        resource_lock_key: str,
        confirmation_code: str,
        session_id: str,
        ttl_seconds: int = 900,
    ) -> dict:
        """Record a write intent as PREPARED, before confirmation and before any I/O.

        Returns ``{"status": "prepared" | "duplicate" | "locked" | "error", ...}``; a repeated
        idempotency key hands back the existing invocation instead of creating another one."""
        if not trace:
            return {'status': 'error', 'error_code': 'no_trace'}
        now = time.time()
        invocation_id = f'wi_{uuid.uuid4().hex}'
        lifetime = max(60, min(int(ttl_seconds or 900), 86_400))
        intent = {'id': invocation_id, 'task_id': trace.task_id, 'step_id': trace.step_id}
        intent.update(lease_id=lease_id, capability_id=capability_id)
        intent.update(capability_revision=capability_revision, args_hash=args_hash)
        intent.update(status='PREPARED', created_at=now, updated_at=now)
        intent.update(idempotency_key=str(idempotency_key), effect='write')
        intent['resource_lock_key'] = str(resource_lock_key or '')
        intent['confirmation_code'] = str(confirmation_code or '')
        intent['actor_hash'] = str(actor_hash or '')
        intent['session_id'] = str(session_id or '')
        intent['expires_at'] = now + lifetime

        def prepare(conn):
            twin = conn.execute(_SQL_BY_IDEMPOTENCY, [str(idempotency_key)]).fetchone()
            if twin:
                seen = {'invocation_id': twin['id'], 'status': twin['status']}
                seen['capability_id'] = capability_id
                self._log_event(conn, trace, 'write.duplicate_intent', seen)
                answer = {'status': 'duplicate', 'invocation_id': twin['id']}
                answer['invocation_status'] = twin['status']
                answer['evidence_id'] = twin['result_evidence_id'] or ''
                answer['error_code'] = twin['error_code'] or ''
                return answer
            if resource_lock_key:
                lock = {'lock_key': str(resource_lock_key), 'task_id': trace.task_id}
                lock.update(invocation_id=invocation_id, capability_id=capability_id)
                lock.update(acquired_at=now, expires_at=now + lifetime)
                holder = self._take_resource_lock(conn, trace, lock)
                if holder is not None:
                    return {'status': 'locked', 'holder_invocation_id': holder}
            _insert(conn, 'runtime_invocations', intent)
            note = {'invocation_id': invocation_id, 'capability_id': capability_id}
            note.update(capability_revision=capability_revision, args_hash=args_hash)
            note['resource_locked'] = bool(resource_lock_key)
            self._log_event(conn, trace, 'write.prepared', note)
            return {
                'status': 'prepared',
                'invocation_id': invocation_id,
                'expires_at': now + lifetime,
            }

        def failed(exc):
            return {'status': 'error', 'error_code': type(exc).__name__}

        return self._guarded_tx(prepare, on_error=failed)

    def _take_resource_lock(self, conn, trace: TurnTrace, lock: dict):
        """Insert ``lock`` unless its key is held; return the holder's invocation id if so."""
        conn.execute(_SQL_PURGE_LOCKS, [lock['acquired_at']])
        holder = conn.execute(_SQL_LOCK_HOLDER, [lock['lock_key']]).fetchone()
        if holder:
            blocked = {'capability_id': lock['capability_id']}
            blocked['holder_invocation_id'] = holder['invocation_id']
            self._log_event(conn, trace, 'write.resource_locked', blocked)
            return holder['invocation_id']
        _insert(conn, 'runtime_resource_locks', lock)

    def find_pending_write(self, session_id: str, confirmation_code: str) -> dict | None:
        """Look up the write awaiting the confirmation code the user typed back."""
        typed = str(confirmation_code or '').strip().upper()
        lookup = [str(session_id or ''), typed, time.time()]
        return self._fetch_dict(_SQL_PENDING_WRITE, lookup) if typed else None

    @_requires_trace(False, 'invocation_id')
    def start_write_invocation(
        self, trace: TurnTrace | None, invocation_id: str, actor_hash: str
    ) -> bool:
        """PREPARED -> RUNNING once the user confirmed. Succeeds exactly once."""
        note = {'invocation_id': str(invocation_id)[:120]}

        def start(conn):
            now = time.time()
            params = [now, str(invocation_id), str(actor_hash or ''), now]
            started = conn.execute(_SQL_START_WRITE, params).rowcount == 1
            if not started:
                note['reason'] = 'not_prepared_or_actor_mismatch'
            kind = 'write.started' if started else 'write.start_rejected'
            self._log_event(conn, trace, kind, note)
            return started

        return self._guarded_tx(start, False)

    @_requires_trace(False, 'invocation_id')
    def finish_write_invocation(
        self,
        trace: TurnTrace | None,
        invocation_id: str,
        lease_id: str,
        status: str,
        evidence_id: str = '',
        error_code: str = '',
        provider_request_id: str = '',
    ) -> bool:
        """Close a write. UNKNOWN keeps the resource lock until it has been reconciled."""
        final = status if status in _WRITE_END_STATES else 'UNKNOWN'
        unsettled = final == 'UNKNOWN'
        note = {'invocation_id': str(invocation_id)[:120], 'status': final}
        note.update(evidence_id=_clip(evidence_id, 120), error_code=_clip(error_code, 120))
        note['provider_request_id'] = _clip(provider_request_id, 200)
        note['lock_retained'] = unsettled

        def settle(conn):
            params = [final, note['evidence_id'], note['error_code'], note['provider_request_id']]
            params += [time.time(), str(invocation_id)]
            closed = conn.execute(_SQL_FINISH_WRITE, params).rowcount == 1
            if closed and lease_id:
                lease_state = 'CONSUMED' if final == 'SUCCEEDED' else 'FAILED'
                conn.execute(_SQL_LEASE_STATUS, [lease_state, lease_id, trace.task_id])
            if closed and not unsettled:
                conn.execute(_SQL_DROP_LOCKS, [str(invocation_id)])
            if closed:
                self._log_event(conn, trace, 'write.finished', note)
            return closed

        return self._guarded_tx(settle, False)

    @_requires_trace(False, 'invocation_id')
    def resolve_unknown_write(
        self, trace: TurnTrace | None, invocation_id: str, landed: bool, evidence_id: str = ''
    ) -> bool:
        """Settle an UNKNOWN write from reconcile evidence, then free its lock."""
        final = 'SUCCEEDED' if landed else 'FAILED_FINAL'
        verdict = 'reconciled_landed' if landed else 'reconciled_not_landed'
        note = {'invocation_id': str(invocation_id)[:120], 'status': final, 'landed': bool(landed)}

        def settle(conn):
            params = [final, verdict, time.time(), str(evidence_id or ''), str(invocation_id)]
            settled = conn.execute(_SQL_RESOLVE_WRITE, params).rowcount == 1
            if settled:
                conn.execute(_SQL_DROP_LOCKS, [str(invocation_id)])
                self._log_event(conn, trace, 'write.reconciled', note)
            return settled

        return self._guarded_tx(settle, False)

    def sweep_stale_writes(self, max_running_seconds: float = 300.0) -> list[dict]:
        """Startup reconcile: a write still RUNNING after a crash turns UNKNOWN and is not rerun.

        Its lock is kept so nothing else writes the same resource before it is settled. Meant
        for process start, when no write of this process can be in flight; smaller thresholds
        exist for tests."""
        limit = 300.0 if max_running_seconds is None else max_running_seconds
        stale_before = time.time() - max(0.0, float(limit))

        def sweep(conn):
            stranded = [dict(row) for row in conn.execute(_SQL_STRANDED_WRITES, [stale_before])]
            for write in stranded:
                conn.execute(_SQL_MARK_UNKNOWN, [time.time(), write['id']])
                detail = {'invocation_id': write['id'], 'capability_id': write['capability_id']}
                event = {'task_id': write['task_id'], 'step_id': None}
                event['event_type'] = 'write.unknown_after_restart'
                event['payload_json'] = _compact_json(detail)
                event['created_at'] = time.time()
                _insert(conn, 'runtime_events', event)
            # A PREPARED write past its expiry never ran, so it can be failed and unlocked.
            never_ran = [row[0] for row in conn.execute(_SQL_EXPIRED_PREPARED, [time.time()])]
            for invocation_id in never_ran:
                conn.execute(_SQL_MARK_EXPIRED, [time.time(), invocation_id])
                conn.execute(_SQL_DROP_LOCKS, [invocation_id])
            return stranded

        return self._guarded_tx(sweep, on_error=lambda _exc: [])

    def get_invocation(self, invocation_id: str) -> dict | None:
        return self._fetch_dict(_SQL_INVOCATION, [str(invocation_id)])

    # ------------------------------------------------------------------ evidence

    @_requires_trace(False, 'evidence_id', 'artifact_path', 'excerpt_encrypted')
    def persist_evidence_metadata(
        self,
        trace: TurnTrace | None,
        evidence_id: str,
        source_type: str,
        source_ref: str,
        content_type: str,
        artifact_path: str,
        excerpt_encrypted: str,
        content_hash: str,
        trust: str,
        metadata: dict | None = None,
        expires_at: float | None = None,
    ) -> bool:
        # Enforced here at the store boundary rather than trusted to callers: the excerpt must
        # be ciphertext and the artifact path must stay relative inside the evidence root.
        relative = str(artifact_path)
        escapes = relative.startswith(('/', '\\')) or '..' in relative.replace('\\', '/').split('/')
        if escapes or not str(excerpt_encrypted).startswith('enc:'):
            return False
        flat_meta = {}
        for key, value in (metadata or {}).items():
            if value is None or isinstance(value, _SCALARS):
                flat_meta[str(key)[:80]] = value
        source_bytes = str(source_ref or '').encode('utf-8', errors='replace')
        record = {'id': evidence_id, 'task_id': trace.task_id, 'step_id': trace.step_id}
        record['source_type'] = _clip(source_type, 80, 'unknown')
        record['source_ref_hash'] = hashlib.sha256(source_bytes).hexdigest()
        record['content_type'] = _clip(content_type, 120, 'text/plain')
        record.update(artifact_path=artifact_path, excerpt_encrypted=excerpt_encrypted)
        record.update(content_hash=content_hash, trust=_clip(trust, 40, 'tool_result'))
        record['metadata_json'] = _compact_json(flat_meta, sort=True)
        note = {'evidence_id': evidence_id, 'source_type': record['source_type']}
        note.update(content_type=record['content_type'], content_hash=content_hash)
        note['trust'] = record['trust']

        def persist(conn):
            stored = {**record, 'created_at': time.time(), 'expires_at': expires_at}
            _insert(conn, 'runtime_evidence', stored)
            self._log_event(conn, trace, 'evidence.created', note)
            return True

        return self._guarded_tx(persist, False)

    def get_evidence_metadata(self, evidence_id: str) -> dict | None:
        def load(conn):
            found = conn.execute(_SQL_EVIDENCE, [str(evidence_id)]).fetchone()
            if found:
                evidence = dict(found)
                evidence['metadata'] = json.loads(evidence.pop('metadata_json') or '{}')
                return evidence

        return self._guarded_read(load)

    def evidence_retention_snapshot(self, now: float | None = None) -> dict:
        def split(conn):
            rows = conn.execute(_SQL_EVIDENCE_EXPIRY).fetchall()
            moment = float(now or time.time())
            live_paths, lapsed = set(), []
            for item in rows:
                if item['expires_at'] is None or float(item['expires_at']) > moment:
                    live_paths.add(str(item['artifact_path']))
                else:
                    lapsed.append({'id': item['id'], 'artifact_path': item['artifact_path']})
            return {'active_paths': live_paths, 'expired': lapsed}

        empty = {'active_paths': set(), 'expired': []}
        return self._guarded_read(split, on_error=lambda _exc: empty)

    def delete_evidence_metadata(self, evidence_ids: list[str]) -> int:
        doomed = [str(item) for item in evidence_ids or [] if str(item)]
        if not doomed:
            return 0
        sql = f'DELETE FROM runtime_evidence WHERE id IN ({_placeholders(len(doomed))})'
        removed = self._guarded_tx(lambda conn: conn.execute(sql, doomed).rowcount)
        return int(removed or 0)

    # ------------------------------------------------------------------ estimate calibration
    # See `_he_so_hieu_chinh`.
    _CALIBRATION_MIN_SAMPLES = 5
    _HIEU_CHINH_TRAN = 20.0
    _CALIBRATION_WINDOW = 40

    def _he_so_hieu_chinh(self, db, provider: str) -> float:
        """How many times bigger real input usage is than the estimate, learned per provider.

        For API engines the estimate covers the whole request. Subscription CLIs (Claude Code,
        Codex) run their own agent loop on top, resending the growing context each round, and
        only report a total at the end; measured estimates were off by up to 96%. Since
        ``admit_quota`` guards limits with this estimate, the factor matters.

        The factor is the median of actual/estimate over recent steps (a median, so one runaway
        turn cannot skew it), needs a minimum number of samples, and is clamped to the range
        1.0 .. ``_HIEU_CHINH_TRAN``: overestimating is merely cautious, underestimating lets
        through what the guard exists to stop."""
        key = str(provider or '').strip()
        if not key:
            return 1.0
        try:
            samples = db.execute(_SQL_CALIBRATION_SAMPLES, [key, self._CALIBRATION_WINDOW])
            samples = samples.fetchall()
        except Exception:  # noqa: BLE001 - a failed calibration must not break the turn
            return 1.0
        if len(samples) < self._CALIBRATION_MIN_SAMPLES:
            return 1.0
        ratios = sorted(float(item['actual']) / float(item['est']) for item in samples)
        return min(max(ratios[len(ratios) // 2], 1.0), self._HIEU_CHINH_TRAN)

    # ------------------------------------------------------------------ usage and observation

    def observe_payload(
        self, trace: TurnTrace | None, messages, tools=None, provider: str = '', model: str = ''
    ) -> dict:
        if not trace:
            return {}
        ratio = self._policy()['chars_per_token']
        meta = payload_attribution(messages, tools, chars_per_token=ratio)

        def observe(conn):
            seen_at = time.time()
            ticket = f'qr_{uuid.uuid4().hex}'
            factor = self._he_so_hieu_chinh(conn, provider)
            measured = int(meta['estimated_input_tokens'])
            guess = max(measured, int(round(measured * factor)))
            # Keep the measured figure next to the calibrated guess, so a bad factor can be
            # traced back later.
            meta['estimated_input_tokens_raw'] = measured
            meta['calibration_factor'] = round(factor, 3)
            meta['estimated_input_tokens'] = guess
            conn.execute(_SQL_OBSERVED_ESTIMATE, [provider, model, guess, trace.step_id])
            self._log_event(conn, trace, 'payload.observed', meta)
            hold = {'id': ticket, 'task_id': trace.task_id, 'step_id': trace.step_id}
            hold.update(provider=provider or '?', model=model or '?')
            hold.update(input_reserved=guess, output_reserved=0, status='OBSERVED')
            hold.update(expires_at=seen_at + 300, created_at=seen_at)
            _insert(conn, 'quota_reservations', hold)
            return meta

        return self._guarded_tx(observe, meta)

    @_requires_trace()
    def record_usage(self, trace: TurnTrace | None, input_tokens=0, output_tokens=0) -> None:
        spent = [int(input_tokens or 0), int(output_tokens or 0)]

        def reconcile(conn):
            self._expire_reservations(conn)
            conn.execute(_SQL_STEP_USAGE, [*spent, trace.step_id])
            # EXPIRED counts as well: a turn that outlived its TTL must still be matched with
            # real usage, otherwise the longest and costliest turns vanish from the numbers.
            conn.execute(_SQL_RECONCILE, [*spent, trace.task_id, trace.step_id])
            usage = dict(zip(('input_tokens', 'output_tokens'), spent))
            self._log_event(conn, trace, 'usage.observed', usage)

        self._guarded_tx(reconcile)

    @_requires_trace(None, 'source_ref')
    def add_evidence_ref(
        self, trace: TurnTrace | None, source_type: str, source_ref: str, trust: str = 'observed'
    ) -> str | None:
        """Store a hashed source reference; neither content nor the raw path is kept."""
        ref_id = f're_{uuid.uuid4().hex}'
        digest = hashlib.sha256(str(source_ref).encode('utf-8', errors='replace')).hexdigest()
        kind, trust_level = _clip(source_type, 80, 'unknown'), _clip(trust, 40, 'observed')
        ref = {'id': ref_id, 'task_id': trace.task_id, 'step_id': trace.step_id}
        ref.update(source_type=kind, source_ref_hash=digest, trust=trust_level)
        note = {'evidence_id': ref_id, 'source_type': kind, 'trust': trust_level}

        def store(conn):
            _insert(conn, 'runtime_evidence_refs', {**ref, 'created_at': time.time()})
            self._log_event(conn, trace, 'evidence.ref_observed', note)
            return ref_id

        return self._guarded_tx(store)

    def _record_report(self, trace: TurnTrace, kind: str, data: dict) -> None:
        self._guarded_tx(lambda conn: self._log_event(conn, trace, kind, data))

    @_requires_trace()
    def record_shadow_resolution(self, trace: TurnTrace | None, report: dict) -> None:
        """Log a redacted resolver decision; the raw query and tool schemas stay out."""
        chosen = report.get('selected') or []
        filtered = report.get('filtered') or {}
        derived = {'pinned_registry_revision': trace.registry_revision}
        derived['revision_mismatch'] = report.get('registry_revision') != trace.registry_revision
        derived['selected_ids'] = ','.join(str(x.get('capability_id') or '') for x in chosen[:20])
        derived['filtered_counts'] = ','.join(f'{k}:{filtered[k]}' for k in sorted(filtered))
        self._record_report(trace, 'resolver.shadow', _picked(report, _RESOLVER_FIELDS, derived))

    @_requires_trace()
    def record_compiler_shadow(self, trace: TurnTrace | None, report: dict) -> None:
        excluded = report.get('excluded') or {}
        per_reason: dict = {}
        for why in excluded.values() if isinstance(excluded, dict) else []:
            _tally(per_reason, str(why))
        summary = ','.join(f'{why}:{per_reason[why]}' for why in sorted(per_reason))
        data = _picked(report, _COMPILER_FIELDS, {'excluded_counts': summary})
        self._record_report(trace, 'compiler.shadow', data)

    @_requires_trace()
    def record_quality_shadow(self, trace: TurnTrace | None, report: dict) -> None:
        self._record_report(trace, 'quality.shadow', _picked(report, _QUALITY_FIELDS))

    def token_estimate_stats(self, provider: str, model: str, limit: int = 200) -> dict:
        """Error of the legacy estimator against real usage; aggregates only, no content."""

        def measure(conn):
            params = [str(provider or '?'), str(model or '?'), max(1, min(int(limit), 1000))]
            pairs = conn.execute(_SQL_ESTIMATE_PAIRS, params).fetchall()
            gaps = sorted(abs(int(guess) - int(real)) / max(1, int(real)) for guess, real in pairs)
            count = len(gaps)
            stats = {'samples': count, 'median_abs_pct_error': 0.0, 'p95_abs_pct_error': 0.0}
            if count:
                stats['median_abs_pct_error'] = round(gaps[count // 2], 6)
                stats['p95_abs_pct_error'] = round(gaps[min(count - 1, int(count * 0.95))], 6)
            return stats

        blank = {'samples': 0, 'median_abs_pct_error': 0.0, 'p95_abs_pct_error': 0.0}
        return self._guarded_read(measure, on_error=lambda _exc: blank)

    @_requires_trace()
    def note_error(self, trace: TurnTrace | None, error_code: str) -> None:
        trace.had_error = True
        self._record_report(trace, 'turn.error', {'error_code': str(error_code)[:120]})

    @_requires_trace(False)
    def finish(
        self, trace: TurnTrace | None, status: str = 'COMPLETED', error_code: str = ''
    ) -> bool:
        final = status if status in _TASK_END_STATES else 'FAILED'
        code = _clip(error_code, 120)
        ended = time.time()

        def close_task(conn):
            params = [final, ended, trace.task_id, trace.expected_version]
            won = conn.execute(_SQL_FINISH_TASK, params).rowcount == 1
            if won:
                conn.execute(_SQL_FINISH_STEP, [final, ended, code, trace.step_id])
                self._log_event(conn, trace, 'task.finished', {'status': final, 'error_code': code})
            else:
                self._note_conflict(conn, trace, 'task.version_conflict')
            return won

        return self._versioned(trace, close_task)

    # ------------------------------------------------------------------ diagnostics

    def diagnostics_snapshot(self, limit: int = 200, hours: float = 24.0) -> dict:
        """Read-only summary for the diagnostics page: where the tokens went.

        Only metadata comes out: no objective, no actor hash, no evidence excerpt, no
        arguments. The page answers "where did the tokens go", not "what was said"."""
        since = time.time() - max(0.1, float(hours or 24.0)) * 3600
        row_cap = max(1, min(int(limit or 200), 1000))
        report: dict = {'mode': self._policy()['mode'], 'window_hours': hours, 'tasks': []}
        for histogram in ('paths', 'channels', 'quality', 'miss_classes', 'fallback_reasons'):
            report[histogram] = {}
        report['tokens'] = {'estimated': 0, 'actual_input': 0, 'actual_output': 0}
        report['capsule'] = {'samples': 0, 'median_tokens': 0, 'max_tokens': 0}

        def collect(conn):
            tasks = conn.execute(_SQL_RECENT_TASKS, [since, row_cap]).fetchall()
            ids = [task['id'] for task in tasks]
            usage, pin_reasons, capsule_sizes = {}, {}, []
            if ids:
                slots = _placeholders(len(ids))
                usage = {
                    row['task_id']: dict(row)
                    for row in conn.execute(_SQL_USAGE_BY_TASK.format(slots=slots), ids)
                }
                events = conn.execute(_SQL_TASK_EVENTS.format(slots=slots), ids)
                self._scan_events(events, report, pin_reasons, capsule_sizes)
            for task in tasks:
                self._add_task_line(report, task, usage.get(task['id'], {}), pin_reasons)
            if capsule_sizes:
                capsule_sizes.sort()
                middle = capsule_sizes[len(capsule_sizes) // 2]
                report['capsule'] = {'samples': len(capsule_sizes), 'median_tokens': middle}
                report['capsule']['max_tokens'] = capsule_sizes[-1]
            totals = report['tokens']
            real = totals['actual_input']
            drift = round((totals['estimated'] - real) / real * 100, 1) if real else None
            totals['estimate_error_pct'] = drift
            return report

        def failed(exc):
            report['error'] = type(exc).__name__
            return report

        return self._guarded_read(collect, on_error=failed)

    @staticmethod
    def _add_task_line(report: dict, task, spent: dict, pin_reasons: dict) -> None:
        estimated = int(spent.get('est') or 0)
        spent_in, spent_out = int(spent.get('ain') or 0), int(spent.get('aout') or 0)
        path = task['execution_path'] or 'unassigned'
        line = {'task_id': task['id'], 'channel': task['channel'], 'status': task['status']}
        line.update(execution_path=path, bucket=task['canary_bucket'])
        line['policy_version'] = task['canary_policy_version'] or ''
        line['registry_revision'] = task['registry_revision'] or ''
        line.update(provider=spent.get('provider') or '', model=spent.get('model') or '')
        # Why the path was chosen, so the page can say why a turn skipped the shortcut.
        line['ly_do'] = pin_reasons.get(task['id'], '')
        line['estimated_input_tokens'] = estimated
        line['actual_input_tokens'] = spent_in
        line['actual_output_tokens'] = spent_out
        line.update(created_at=task['created_at'], updated_at=task['updated_at'])
        report['tasks'].append(line)
        _tally(report['paths'], path)
        _tally(report['channels'], task['channel'])
        totals = report['tokens']
        totals['estimated'] += estimated
        totals['actual_input'] += spent_in
        totals['actual_output'] += spent_out

    @staticmethod
    def _scan_events(events, report: dict, pin_reasons: dict, capsule_sizes: list) -> None:
        """One pass over task events in order: fills the histograms of ``report``, the final
        pin reason per task (a later pin wins) and the capsule token sizes."""
        for event in events:
            try:
                payload = json.loads(event['payload_json'] or '{}')
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            kind = event['event_type']
            if kind == 'canary.decision':
                why = str(payload.get('reason') or '')
                if why:
                    pin_reasons[event['task_id']] = why
                    _tally(report['fallback_reasons'], why)
            elif kind in {'quality.shadow', 'quality.canary'}:
                # reason_codes are stored as one comma string (see _safe_event_payload);
                # iterating it directly would count characters.
                codes = [c for c in str(payload.get('reason_codes') or '').split(',') if c]
                for code in codes or ['pass']:
                    _tally(report['quality'], code)
            elif kind in {'resolver.shadow', 'resolver.readonly', 'resolver.orchestrator'}:
                miss = str(payload.get('miss_class') or '')
                if miss:
                    _tally(report['miss_classes'], miss)
            elif kind in {'compiler.shadow', 'compiler.canary'}:
                size = int(payload.get('estimated_input_tokens') or 0)
                if size:
                    capsule_sizes.append(size)

    def get_task(self, task_id: str) -> dict | None:
        """Task row for tests and admin tools; it never holds raw content."""
        return self._fetch_dict(_SQL_TASK, [task_id])

    def list_events(self, task_id: str) -> list[dict]:
        def load(conn):
            listed = []
            for event in conn.execute(_SQL_EVENTS, [task_id]).fetchall():
                listed.append({**dict(event), 'payload': json.loads(event['payload_json'] or '{}')})
            return listed

        return self._guarded_read(load, on_error=lambda _exc: [])

    def close(self) -> None:
        with self._lock:
            conn, self._db = self._db, None
            if conn is not None:
                conn.close()


_shared_runtime: ObserveRuntime | None = None


def get_runtime() -> ObserveRuntime:
    """The process-wide runtime, created on first use."""
    global _shared_runtime
    if _shared_runtime is None:
        _shared_runtime = ObserveRuntime()
    return _shared_runtime
