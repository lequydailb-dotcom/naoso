"""Usage views for improvement runs, built from the usage events; call records only show where telemetry is missing."""

from __future__ import annotations

import sqlite3

from usage_execution import _aggregate
import usage_index
import usage_store

_LEDGER_NAME = 'resonance.sqlite3'
_TRIAL_PREFIX = 'improvement_trial:'
_OPERATION_PREFIX = 'improvement_operation:'
_TRIAL_CALLS_SQL = "context_ref=? AND purpose='improve_probe' AND engine_at IS NOT NULL"
_OPERATION_CALLS_SQL = (
    'SELECT attempt FROM agent_calls WHERE context_ref=? '
    "AND purpose IN ('improve_propose','improve_evaluate','improve_compose') AND engine_at IS NOT NULL "
    'AND mirror_ref=?'
)


def _from_ledger(collect):
    """(references, sources, error count) from a read-only look at the call ledger. ``collect`` receives the open
    connection and returns the references; a missing ledger yields nothing, an unreadable one one error."""
    ledger = usage_store._PATH.parent / _LEDGER_NAME
    if not ledger.is_file():
        return set(), [], 0
    connection = None
    try:
        connection = sqlite3.connect(ledger.resolve().as_uri() + '?mode=ro', uri=True)
        return collect(connection), [_LEDGER_NAME], 0
    except (OSError, sqlite3.Error):
        return set(), [_LEDGER_NAME], 1
    finally:
        if connection is not None:
            connection.close()


def _trial_of(mirror, call_id) -> str:
    if str(mirror).startswith(_TRIAL_PREFIX):
        return mirror.split(':', 1)[1]
    return f'unscoped-call:{call_id}'


def _execution_references(experiment_id, trial_id=None):
    conditions = _TRIAL_CALLS_SQL
    params = ['improvement:' + experiment_id]
    if trial_id is not None:
        conditions += ' AND mirror_ref=?'
        params.append(_TRIAL_PREFIX + trial_id)

    def collect(connection):
        rows = connection.execute(
            'SELECT id,mirror_ref,attempt FROM agent_calls WHERE ' + conditions, params
        )
        return {(_trial_of(mirror, call_id), attempt) for call_id, mirror, attempt in rows}

    return _from_ledger(collect)


def _operation_references(experiment_id, operation_id):
    scope = _OPERATION_PREFIX + operation_id

    def collect(connection):
        rows = connection.execute(_OPERATION_CALLS_SQL, ('improvement:' + experiment_id, scope))
        return {(scope, row[0]) for row in rows}

    return _from_ledger(collect)


def _aggregate_or_fail(load, telemetry_errors):
    """(events, aggregate) for the given loaders; any failure gives no events and one telemetry error."""
    try:
        events, details = load()
        return events, _aggregate(events, details, telemetry_errors())
    except Exception:
        return [], _aggregate([], telemetry_errors=1)


def _settle(result: dict, events, id_field: str, ledger) -> dict:
    """Count attempts the ledger saw but no usage event reported, and mark the view partial when any exist."""
    references, sources, errors = ledger
    reported = set()
    for event in events:
        execution = event.get('execution', {})
        reported.add((execution.get(id_field), execution.get('attempt')))
    unreported = references - reported
    coverage = result['coverage']
    coverage.update(execution_sources=sources, execution_reference_errors=errors)
    if unreported or errors:
        result['attempts'] += len(unreported)
        coverage['unobserved_attempts'] += len(unreported)
        coverage.update(
            status='partial', tokens_complete=False, money_complete=False, requests_complete=False
        )
        result['requests'] = None
    return result


def trial_usage(experiment_id, trial_id=None):
    events, result = _aggregate_or_fail(
        lambda: usage_index.improvement_events(experiment_id, trial_id),
        lambda: usage_store.improvement_telemetry_errors(experiment_id, trial_id),
    )
    _settle(result, events, 'trial_id', _execution_references(experiment_id, trial_id))
    result.update(experiment_id=experiment_id, trial_id=trial_id)
    return result


def operation_usage(experiment_id, operation_id):
    """Usage of one real operation; these roles are never folded into the older solver view."""
    if type(operation_id) is not str or not operation_id:
        raise ValueError('operation_usage_identity_required')
    events, result = _aggregate_or_fail(
        lambda: usage_index.improvement_events(experiment_id, operation_id=operation_id),
        lambda: usage_store.operation_telemetry_errors(experiment_id, operation_id),
    )
    _settle(result, events, 'execution_id', _operation_references(experiment_id, operation_id))
    result.update(experiment_id=experiment_id, operation_id=operation_id)
    return result
