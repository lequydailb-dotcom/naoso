"""Native usage telemetry recorded by the host into the usage pipeline already in place.

This is never a model ledger or a billing ledger: it only mirrors what the engine reported.
"""

import contextlib
import json
import math
import sqlite3
from dataclasses import dataclass, field

import turn_context
import usage_index
import usage_store

_SOURCE = 'improvement-native-v1'
_FINAL_STATES = frozenset(
    {'completed', 'failed', 'unknown', 'interrupted', 'cancelled', 'quota_stop'}
)
_DRIFT_KEYS = ('experiment_id', 'operation_id', 'role', 'purpose', 'learning_origin')
_REQUEST_KEYS = (
    'experiment_id',
    'context_id',
    'kind',
    'role',
    'purpose',
    'candidate_id',
    'parent_id',
    'input_hash',
)
_OPERATION_ROW_SQL = ' '.join(
    (
        'SELECT o.*, a.engine_at AS attempt_engine_at',
        'FROM improvement_operations o',
        'JOIN improvement_operation_attempts a',
        'ON a.operation_id = o.id AND a.brain_id = o.brain_id',
        'WHERE o.id = ? AND o.brain_id = ? AND a.attempt = ? AND a.call_id = ?',
    )
)
_REQUEST_ID_MAX = 512

# Error codes the trial and operation runners report.
_UNBOUND_OPERATION = 'operation_usage_call_unbound'
_UNBOUND_TRIAL = 'trial_usage_call_unbound'
_IDENTITY_DRIFT = 'operation_usage_identity_drift'
_CONFIG_DRIFT = 'trial_usage_configuration_drift'
_SESSION_SWITCH = 'trial_native_session_mismatch'
_BAD_SESSION = 'invalid_trial_native_session'
_BAD_EVENT = 'invalid_trial_usage_event'
_BAD_STATUS = 'invalid_trial_usage_status'
_ROW_ERRORS = (sqlite3.Error, ValueError, TypeError, KeyError)


def _whole(raw):
    """`raw` when it is a non-negative int (bools excluded), else None."""
    return raw if type(raw) is int and raw >= 0 else None


def _token_counts(usage):
    """(input total, output, cache read, cache write); the input total is None unless all three
    of its parts are known."""
    fields = usage if isinstance(usage, dict) else {}
    plain, cached, written = (
        _whole(fields.get(name))
        for name in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')
    )
    parts = (plain, cached, written)
    total = None if None in parts else sum(parts)
    return total, _whole(fields.get('output_tokens')), cached, written


def _cost(raw):
    finite = type(raw) in (int, float) and math.isfinite(raw)
    return raw if finite and raw >= 0 else None


def _request_id(raw):
    usable = isinstance(raw, str) and 1 <= len(raw) <= _REQUEST_ID_MAX
    return raw if usable else None


def _attempt_rows_match(ledger, call_id, meta, brain, marker):
    """The stored operation attempt still owns this call. Revoking an operation later must not
    hide usage that really happened, so only this historical ownership is checked."""
    import agent_ledger
    import improvement_operation_protocol
    import improvement_store

    plausible = type(ledger) is agent_ledger.CallLedger and type(call_id) is int and call_id >= 1
    params = (meta['operation_id'], brain, meta['attempt'], call_id)
    with contextlib.suppress(*_ROW_ERRORS):
        row = None
        if plausible:
            with contextlib.closing(ledger.store._conn()) as db:
                row = db.execute(_OPERATION_ROW_SQL, params).fetchone()
        if row is None or row['attempt_engine_at'] != marker:
            return False
        stored = json.loads(row['request_json'])
        request = improvement_operation_protocol.operation_request(stored)
        owners = ('experiment_id', 'role', 'purpose')
        return (
            all(row[name] == meta[name] for name in owners)
            and improvement_store._hash(request) == row['request_hash']
            and row['input_blob_hash'] == request['input_hash']
            and all(request[name] == row[name] for name in _REQUEST_KEYS)
        )
    return False


def _call_matches(ledger, call_id, call, meta, brain_id, provider, model, operation):
    """Whether the ledger call is the one this execution started, on the expected engine."""
    if not meta or not meta.get('experiment_id'):
        return False
    if provider != 'anthropic-cli' or not isinstance(model, str) or not model or not call:
        return False
    mirror = (
        meta.get('execution_id') if operation else 'improvement_trial:' + meta.get('trial_id', '')
    )
    expected = {
        'purpose': meta.get('purpose') if operation else 'improve_probe',
        'brain_id': brain_id,
        'context_ref': 'improvement:' + meta['experiment_id'],
        'mirror_ref': mirror,
        'attempt': meta['attempt'],
        'engine': provider,
        'model': model,
    }
    started = call.get('engine_at') is not None and call.get('status') != 'refunded'
    if not started or any(call.get(name) != value for name, value in expected.items()):
        return False
    reason = mirror + ':attempt:' + str(meta['attempt']) if operation else None
    return not operation or (
        call.get('reason_ref') == reason
        and _attempt_rows_match(ledger, call_id, meta, brain_id, call['engine_at'])
    )


@dataclass
class _Tally:
    """What the recorder counted so far, replayed from stored events after a restart."""

    requests: set = field(default_factory=set)
    unidentified: int = 0
    summary_complete: bool = False
    stored_errors: int = 0


class NativeUsageRecorder:
    """Takes adapter events the host has validated, once a real durable engine-start marker
    exists.

    TrialRunner keeps raw traces, settles the call and handles recovery; this class only
    records usage. No event from the worker or the model can pick its execution identity or
    its engine.
    """

    def __init__(self, ledger, call_id, execution, *, brain_id, provider, model):
        meta = turn_context.execution_metadata(execution)
        entry = ledger.get(call_id)
        operation = bool(meta and 'operation_id' in meta)
        if not _call_matches(ledger, call_id, entry, meta, brain_id, provider, model, operation):
            raise ValueError(_UNBOUND_OPERATION if operation else _UNBOUND_TRIAL)
        self._execution = meta
        self._provider = provider
        self._model = model
        self._tally = _Tally()
        self._replay(operation)

    def _earlier_events(self, operation):
        meta = self._execution
        scope = (
            {'operation_id': meta['operation_id']} if operation else {'trial_id': meta['trial_id']}
        )
        found, _details = usage_index.improvement_events(meta['experiment_id'], **scope)
        return found

    def _ours(self, event, operation):
        """An event this attempt wrote before (a restart picks the count up from there)."""
        stamped = event.get('execution', {})
        if (
            stamped.get('attempt') != self._execution['attempt']
            or event.get('source_id') != _SOURCE
        ):
            return False
        return not operation or stamped.get('execution_id') == self._execution['execution_id']

    def _replay(self, operation):
        meta, tally = self._execution, self._tally
        for event in self._earlier_events(operation):
            if not self._ours(event, operation):
                continue
            if operation:
                earlier = turn_context.execution_metadata(event.get('execution'))
                if earlier is None or any(earlier.get(k) != meta[k] for k in _DRIFT_KEYS):
                    raise ValueError(_IDENTITY_DRIFT)
            if (event.get('provider'), event.get('model')) != (self._provider, self._model):
                raise ValueError(_CONFIG_DRIFT)
            stamped = event.get('execution', {})
            self._session(stamped.get('cli_session_id'))
            stored_kind = event.get('event_kind')
            if stored_kind == 'cli_detail':
                tally.requests.add(event.get('request_id') or event['event_id'])
                tally.unidentified += 0 if event.get('request_id') else 1
            elif stored_kind == 'cli_fallback':
                tally.summary_complete = bool(event.get('tokens_known'))
            tally.stored_errors = max(tally.stored_errors, event.get('telemetry_errors') or 0)

    def _session(self, session_id):
        """Adopt the CLI session id the engine reported, refusing a switch to another one."""
        if session_id is None:
            return
        known = self._execution.get('cli_session_id')
        if known and session_id != known:
            raise ValueError(_SESSION_SWITCH)
        updated = dict(self._execution, cli_session_id=session_id, cli_session_new=True)
        if turn_context.execution_metadata(updated) is None:
            raise ValueError(_BAD_SESSION)
        self._execution = updated

    def _packet_id(self, event, sequence):
        """(event id, request id) of one per-request observation."""
        request = _request_id(event.get('message_id'))
        self._tally.unidentified += 1 if request is None else 0
        label = 'request:' + request if request else 'unidentified-packet:' + str(sequence)
        self._tally.requests.add(request or label)
        return label, request

    def observe(self, event, *, sequence):
        valid = isinstance(event, dict) and type(sequence) is int and sequence >= 1
        if not valid:
            raise ValueError(_BAD_EVENT)
        event_type = event.get('type')
        if event_type == 'native_system':
            if event.get('subtype') == 'init':
                self._session((event.get('data') or {}).get('session_id'))
        elif event_type in ('observation', 'usage'):
            self._record_usage(event, event_type == 'observation', sequence)

    def _record_usage(self, event, per_request, sequence):
        self._session(event.get('session_id'))
        total_in, total_out, cached, written = _token_counts(event.get('usage'))
        if per_request:
            label, request = self._packet_id(event, sequence)
            spent = None
        else:
            label, request = 'native-summary', None
            spent = _cost(event.get('cost_usd'))
            self._tally.summary_complete = total_in is not None and total_out is not None
        usage_store.record(
            self._provider,
            self._model,
            total_in,
            total_out,
            cost=spent,
            execution=self._execution,
            source_id=_SOURCE,
            event_id=label,
            request_id=request,
            event_kind='cli_detail' if per_request else 'cli_fallback',
            cache_read=cached,
            cache_create=written,
        )

    def _stored_errors(self):
        meta = self._execution
        if 'operation_id' in meta:
            return usage_store.operation_telemetry_errors(
                meta['experiment_id'], meta['operation_id'], meta['execution_id']
            )
        return usage_store.improvement_telemetry_errors(
            meta['experiment_id'], meta['trial_id'], meta['execution_id']
        )

    def finish(self, status):
        if status not in _FINAL_STATES:
            raise ValueError(_BAD_STATUS)
        tally = self._tally
        errors = max(self._stored_errors(), tally.stored_errors)
        usage_store.record(
            self._provider,
            self._model,
            None,
            None,
            execution=self._execution,
            source_id=_SOURCE,
            event_id='native-execution-terminal',
            event_kind='execution',
            status=status,
            expected_requests=len(tally.requests),
            telemetry_errors=errors,
            usage_complete=tally.summary_complete and not tally.unidentified,
        )
