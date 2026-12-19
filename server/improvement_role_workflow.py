"""Base for the owned role workflows plus the gates on a real native product; it offers no
role dispatch API of its own."""

from __future__ import annotations

import asyncio
from contextlib import closing

import improvement_store as IM
from improvement_operation_execution import OperationExecution
from improvement_operation_results import OperationResults
from improvement_operation_tasks import OperationTasks
from improvement_qualification_records import require_product_store
from improvement_result_domain import NATIVE_GATES, require_product_report
from improvement_trial_records import _brain

# Checks a product report must carry with a "pass" verdict.
_REQUIRED = {
    'materialization',
    'worker_protocol',
    'installation',
    'tool_inventory',
    'side_effects',
    'completion',
    'actual_model',
    'native_session',
}
# Checks the engine cannot observe; "pass" or "unknown" are both acceptable.
_UNOBSERVED = {'actual_reasoning', 'actual_input_use'}

_NO_EVIDENCE = 'proposal_native_evidence_unavailable'
_OWNER_CANCELLED = (
    "SELECT 1 FROM improvement_events WHERE brain_id=? AND operation='operation_owner_cancel' "
    "AND json_extract(result_json,'$.operation_id')=?"
)
_RESULT_ROWS = (
    'SELECT * FROM improvement_operation_results WHERE operation_id=? AND brain_id=? AND attempt=?'
)
_TRACE_ROWS = (
    'SELECT * FROM improvement_operation_observations '
    'WHERE operation_id=? AND brain_id=? AND attempt=? ORDER BY sequence'
)


def _product_checks(report):
    """The report must list exactly the expected checks; reading the concrete result is what
    vouches for its history."""
    require_product_report(report)
    version = report.get('version')
    if type(version) is not int or version not in (1, 2):
        raise PermissionError(_NO_EVIDENCE)
    must_pass = set(_REQUIRED)
    if version == 2:
        must_pass |= NATIVE_GATES
    entries = report.get('checks')
    if type(entries) is not list:
        raise PermissionError(_NO_EVIDENCE)
    for entry in entries:
        if type(entry) is not dict or type(entry.get('id')) is not str:
            raise PermissionError(_NO_EVIDENCE)
    verdicts = {}
    for entry in entries:
        verdicts[entry['id']] = entry.get('verdict')
    if len(verdicts) != len(entries) or set(verdicts) != must_pass | _UNOBSERVED:
        raise PermissionError(_NO_EVIDENCE)
    if any(verdicts[name] != 'pass' for name in must_pass):
        raise PermissionError(_NO_EVIDENCE)
    if any(verdicts[name] not in ('pass', 'unknown') for name in _UNOBSERVED):
        raise PermissionError(_NO_EVIDENCE)


def _owner_cancelled(connection, brain_id, operation_id) -> bool:
    found = connection.execute(_OWNER_CANCELLED, (brain_id, operation_id)).fetchone()
    return bool(found)


def _rows(connection, query, operation_id, row):
    cursor = connection.execute(query, (operation_id, row['brain_id'], row['attempt']))
    return [dict(item) for item in cursor]


def _call_matches(attempt, call, pin) -> bool:
    if attempt['status'] != 'completed' or attempt['engine_at'] is None:
        return False
    if call['engine_at'] != attempt['engine_at'] or call['status'] != 'ok':
        return False
    return call['engine'] == pin['provider'] and call['model'] == pin['model']


def _report_matches(report, record, attempt, pin) -> bool:
    return (
        IM._hash(report) == record['result_hash']
        and attempt['result_json'] == IM._json(report)
        and report['materialization_hash'] == attempt['materialization_hash']
        and report['engine_config_hash'] == IM._hash(pin)
    )


def _stale(code):
    return IM.ConflictError(code)


class RoleWorkflow:
    _product_kinds = frozenset()

    def __init__(self, execution, tasks):
        concrete = type(execution) is OperationExecution and type(tasks) is OperationTasks
        if not concrete or tasks.execution is not execution:
            raise TypeError('concrete_role_workflow_dependencies_required')
        self.execution = execution
        self.tasks = tasks
        self.plans = execution.plans
        self.assets = execution.assets
        self.store = execution.store
        self.blobs = execution.blobs
        self.products = OperationResults(execution)
        self._operations = {}
        self._closed = False
        self._closing = None
        self._loop = None

    def _bind(self):
        current = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = current
            return
        if self._loop is not current:
            raise RuntimeError('role_workflow_loop_changed')

    def _open(self):
        if self._closed:
            raise RuntimeError('role_workflow_closed')

    def _guard(self, principal, connection=None):
        # The product store must still belong to this principal before and after each read.
        if connection is None:
            require_product_store(self.assets, principal)
        else:
            require_product_store(self.assets, principal, connection=connection)

    def _product(self, connection, principal, identifier):
        self._guard(principal, connection)
        execution = self.execution
        row = execution._row(connection, principal, identifier)
        if row['kind'] not in self._product_kinds or row['status'] != 'completed':
            raise _stale('proposal_operation_incomplete')
        if _owner_cancelled(connection, row['brain_id'], identifier):
            raise _stale('proposal_operation_cancelled')
        attempt = execution._attempt(connection, row)
        call = execution.bound_call(connection, row, attempt)
        host = self.plans.host
        pin = host._decode(host._row(connection, row['brain_id'], row['experiment_id']))[
            'engine_config'
        ]
        if not _call_matches(attempt, call, pin):
            raise _stale('proposal_call_incomplete')
        records = _rows(connection, _RESULT_ROWS, identifier, row)
        if len(records) != 1:
            raise _stale('proposal_result_unavailable')
        record = records[0]
        report = self.products.read(principal, identifier, row['attempt'])
        if not _report_matches(report, record, attempt, pin):
            raise _stale('proposal_result_changed')
        _product_checks(report)
        trace = _rows(connection, _TRACE_ROWS, identifier, row)
        late = any(item['late'] for item in trace)
        if late or [item['payload_hash'] for item in trace] != report['trace_hashes']:
            raise _stale('proposal_native_trace_changed')
        raw = self.products.artifact(principal, identifier, row['attempt']).decode('utf-8')
        self._guard(principal, connection)
        return {
            'row': dict(row),
            'attempt': dict(attempt),
            'call': call,
            'record': record,
            'report': report,
            'trace': trace,
            'raw': raw,
        }

    def _product_fence(self, connection, principal, product):
        self._guard(principal, connection)
        execution = self.execution
        row = execution._row(connection, principal, product['row']['id'])
        attempt = execution._attempt(connection, row)
        unchanged = dict(row) == product['row'] and dict(attempt) == product['attempt']
        if not unchanged or execution.bound_call(connection, row, attempt) != product['call']:
            raise _stale('proposal_operation_changed')
        if _owner_cancelled(connection, row['brain_id'], row['id']):
            raise _stale('proposal_operation_cancelled')
        if _rows(connection, _TRACE_ROWS, row['id'], row) != product['trace']:
            raise _stale('proposal_native_trace_changed')
        self._guard(principal, connection)

    def _read_product(self, principal, identifier):
        with closing(self.store._conn()) as connection:
            return self._product(connection, principal, identifier)

    async def _settled(self, principal, task):
        outcome = await self.tasks._join(task)
        self._guard(principal)
        return outcome

    async def _run_owned(self, principal, scope_id, event_key, payload, factory):
        self._guard(principal)
        self._bind()
        self._open()
        slot = (_brain(principal), event_key)
        fingerprint = IM._hash(payload)
        running = self._operations.get(slot)
        if running is not None:
            if running[0] != fingerprint:
                raise _stale('role_workflow_event_conflict')
            return await self._settled(principal, running[1])
        task = asyncio.create_task(factory())
        self._operations[slot] = fingerprint, task, scope_id, principal

        def on_done(done):
            current = self._operations.get(slot, (None, None))
            if current[1] is done:
                self._operations.pop(slot)
            self.tasks._consume(done)

        task.add_done_callback(on_done)
        return await self._settled(principal, task)

    async def close(self):
        self._bind()
        if self._closing is not None:
            return await self.tasks._join(self._closing)
        self._closed = True
        self._closing = asyncio.create_task(self._close())
        return await self.tasks._join(self._closing)

    async def _close(self):
        problem = None
        try:
            await self.tasks.close()
        except BaseException as error:
            problem = error
        pending = [entry[1] for entry in list(self._operations.values())]
        await asyncio.gather(*pending, return_exceptions=True)
        if problem is not None:
            raise problem
        return True
