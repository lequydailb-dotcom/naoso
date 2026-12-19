"""HTTP routes for improvement experiments, served only to the owner's session.

A cold GET reads history through the read store and never builds the execution service; only
the POST controls reach the experiment service, and the history classes are imported lazily.
"""

from __future__ import annotations

import contextlib
import importlib
import inspect
import sys
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse, Response

import improvement_experiment_requests as experiment_requests
import improvement_store as IM
import improvement_trial_requests as trial_requests
import localefmt
from evidence_store import redact
from improvement_experiments import _identifier
from improvement_trial_runner import _settled_call
from resonance_store import Principal

TrialRequestError = trial_requests.TrialRequestError

# Where each history reader lives: (module, class, built with from_existing instead of the class).
_EXPERIMENTS = ('improvement_experiments', 'ExperimentRecords', False)
_REPORTS = ('improvement_comparison_results', 'ComparisonResults', True)
_PREPARATIONS = ('improvement_preparation_records', 'PreparationRecords', False)
_OPERATIONS = ('improvement_operation_records', 'OperationRecords', False)
_SEMANTIC = ('improvement_semantic_records', 'SemanticReceipts', False)
_COMPOSE = ('improvement_compose_permissions', 'ComposePermissions', True)

# Compose controls that may replay an earlier answer instead of running again.
_COMPOSE_REPLAYS = ('compose', 'compose-authorize', 'compose-preview')
# Service methods called by name with the request body as keyword arguments.
_KEYWORD_CONTROLS = ('cancel', 'recover', 'resume', 'next')
# One closed POST route per control; an HTTP string never picks an attribute on its own.
_CONTROL_ROUTES = (
    'bind',
    'freeze',
    'next',
    'report',
    'select',
    'cancel',
    'resume',
    'recover',
    'view-freeze',
    'view-evidence',
)
# (path suffix, response key, ComposePermissions method) for the read-only compose history.
_COMPOSE_HISTORY = (
    ('compose-consents', 'consents', 'list'),
    ('compositions', 'compositions', 'compositions'),
    ('compose-outcomes', 'outcomes', 'outcomes'),
    ('policy', 'policy', 'policy'),
)

# View bindings arrived with store schema 7; older stores have none to show.
_VIEW_BINDING_SCHEMA = 7
_COMPARISON_IN_SCOPE = (
    'SELECT 1 FROM improvement_comparisons WHERE id=? AND brain_id=? AND experiment_id=?'
)


def _is_async(callback):
    """True for a coroutine function or an object whose __call__ is one."""
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(getattr(callback, '__call__', None))


def _load_class(source):
    module_name, class_name, _from_existing = source
    return getattr(importlib.import_module(module_name), class_name)


def _dependency_problem(deps):
    """The reason code for the first unusable dependency, or None when all of them are fine."""
    writer = deps.write_store
    if writer is not None and (not callable(writer) or _is_async(writer)):
        return 'synchronous_experiment_writer_required'
    for field_name in ('read_store', 'resolve_brain', 'owner_session', 'service'):
        factory = getattr(deps, field_name)
        if not callable(factory):
            return 'experiment_api_dependencies_required'
        # The owner check may be async; every store and service factory must not be.
        if field_name != 'owner_session' and _is_async(factory):
            return 'synchronous_experiment_factory_required'
    return None


@dataclass
class ExperimentApiDeps:
    """Factories the routes call; the stores and the service are built only when needed."""

    read_store: Callable[[], IM.ImprovementStore | None]
    resolve_brain: Callable[[str], str]
    owner_session: Callable[[Request], Response | None]
    service: Callable[[], object]
    write_store: Callable[[], IM.ImprovementStore] | None = None
    # Called as (principal, report_id) once a report is published, for example to open the
    # canaries a qualified final earned. A failure is only logged; the report stays published.
    after_report: Callable[[Principal, str], object] | None = None

    def __post_init__(self):
        problem = _dependency_problem(self)
        if problem is not None:
            raise TypeError(problem)


def _failure_status(error):
    """Map an exception to (HTTP status, reason code) without leaking its message."""
    if isinstance(error, TrialRequestError):
        too_large = error.status_code == 413
        reason = 'experiment_request_too_large' if too_large else 'invalid_experiment_request'
        return error.status_code, reason
    if isinstance(error, IM.ConflictError):
        return 409, 'experiment_conflict'
    if isinstance(error, PermissionError):
        return 403, 'experiment_scope_unavailable'
    if isinstance(error, ValueError) and str(error).startswith(('invalid_', 'unknown_brain')):
        return 422, 'invalid_experiment_request'
    return 503, 'experiment_unavailable'


def _failure_response(error):
    status, reason = _failure_status(error)
    message = localefmt.chu(
        'Không thể thực hiện yêu cầu cải tiến trong phạm vi hiện tại.',
        'The improvement request is unavailable in the current scope.',
    )
    return JSONResponse({'ok': False, 'reason': reason, 'error': message}, status_code=status)


def _same_store(candidate, reference):
    """The write store must be a real store over the same database and blob folder."""
    return (
        type(candidate) is IM.ImprovementStore
        and candidate.store.path.resolve() == reference.store.path.resolve()
        and candidate.blobs.root.resolve() == reference.blobs.root.resolve()
    )


def register(app, deps):
    if type(deps) is not ExperimentApiDeps:
        raise TypeError('experiment_api_dependencies_required')

    # Services this adapter is running a compose workflow on right now, keyed by
    # (brain, experiment, event key). A saved start nobody is running never gets a service
    # built just to look at it; the service itself owns the workflow.
    running_composes = {}

    async def open_store():
        store = await _settled_call(deps.read_store)
        if store is None:
            raise PermissionError('experiment_unavailable')
        if type(store) is not IM.ImprovementStore:
            raise TypeError('concrete_experiment_store_required')
        return store

    async def open_reader(source):
        reader_class = _load_class(source)
        store = await open_store()
        return reader_class.from_existing(store) if source[2] else reader_class(store)

    async def read_from(source, method, principal, *args, **kwargs):
        reader = await open_reader(source)
        return await _settled_call(getattr(reader, method), principal, *args, **kwargs)

    async def owner_denial(request):
        """None for the owner, otherwise the Response the session check produced."""
        denial = deps.owner_session(request)
        if inspect.isawaitable(denial):
            denial = await denial
        if denial is not None and not isinstance(denial, Response):
            raise TypeError('experiment_owner_session_response_required')
        return denial

    async def principal_for(brain):
        brain_root = await _settled_call(deps.resolve_brain, brain)
        if type(brain_root) is not str or not brain_root:
            raise TypeError('concrete_experiment_brain_required')
        return Principal('owner', 'owner', brain_root)

    async def answer(request, brain, action, *, key, identifiers=(), operation=None):
        """Owner check, scope, id and body validation around `action`, as one JSON reply."""
        try:
            denial = await owner_denial(request)
            if denial is not None:
                return denial
            principal = await principal_for(brain)
            for raw_id in identifiers:
                _identifier(raw_id)
            body = None
            if operation:
                raw = await trial_requests.read_json(request)
                body = experiment_requests.validate(raw, operation)
            payload = await action(principal, body)
            # A view that still carries something redaction would hide is never served.
            if redact(payload) != payload:
                raise ValueError('experiment_view_unavailable')
            return JSONResponse({'ok': True, key: payload})
        except Exception as failure:
            return await _settled_call(_failure_response, failure)

    def serve(request, brain, key, source, method, *ids):
        """Answer a history GET by calling `method(principal, *ids)` on a reader of `source`."""

        async def action(principal, _body):
            return await read_from(source, method, principal, *ids)

        return answer(request, brain, action, key=key, identifiers=ids)

    async def experiment_list(
        request: Request, brain: str = 'brain', cursor: str | None = None, limit: str = '50'
    ):
        async def action(principal, _body):
            page_size_ok = limit.isascii() and limit.isdecimal() and len(limit) <= 3
            if not page_size_ok:
                raise TrialRequestError()
            return await read_from(_EXPERIMENTS, 'list', principal, cursor=cursor, limit=int(limit))

        return await answer(request, brain, action, key='experiments')

    async def experiment_get(experiment_id: str, request: Request, brain: str = 'brain'):
        return await serve(request, brain, 'experiment', _EXPERIMENTS, 'get', experiment_id)

    async def comparison_report_get(report_id: str, request: Request, brain: str = 'brain'):
        return await serve(request, brain, 'report', _REPORTS, 'read', report_id)

    async def preparation_history(experiment_id: str, request: Request, brain: str = 'brain'):
        return await serve(request, brain, 'preparations', _PREPARATIONS, 'list', experiment_id)

    async def operation_history(experiment_id: str, request: Request, brain: str = 'brain'):
        return await serve(request, brain, 'operations', _OPERATIONS, 'list', experiment_id)

    async def operation_metadata(operation_id: str, request: Request, brain: str = 'brain'):
        return await serve(request, brain, 'operation', _OPERATIONS, 'get', operation_id)

    async def semantic_history(candidate_id: str, request: Request, brain: str = 'brain'):
        return await serve(request, brain, 'receipts', _SEMANTIC, 'history', candidate_id)

    async def view_history(
        experiment_id: str, comparison_id: str, request: Request, brain: str = 'brain'
    ):
        async def action(principal, _body):
            from improvement_view_history import metadata as binding_metadata

            store = await open_store()
            if IM._schema_version(store.store) < _VIEW_BINDING_SCHEMA:
                return None
            scope = (comparison_id, principal.brain_id, experiment_id)

            def read_binding():
                with contextlib.closing(store.store._conn()) as db:
                    if db.execute(_COMPARISON_IN_SCOPE, scope).fetchone() is None:
                        raise PermissionError('experiment_comparison_unavailable')
                    return binding_metadata(db, principal.brain_id, comparison_id)

            return await _settled_call(read_binding)

        ids = (experiment_id, comparison_id)
        return await answer(request, brain, action, key='view_binding', identifiers=ids)

    # Registration order is part of the route table, so it follows this list exactly.
    history_routes = (
        ('/improvement-experiments', experiment_list),
        ('/improvement-experiments/{experiment_id}', experiment_get),
        ('/improvement-comparison-reports/{report_id}', comparison_report_get),
        ('/improvement-experiments/{experiment_id}/preparation', preparation_history),
        ('/improvement-experiments/{experiment_id}/operations', operation_history),
        ('/improvement-operations/{operation_id}', operation_metadata),
        ('/improvement-candidates/{candidate_id}/semantic-history', semantic_history),
        ('/improvement-experiments/{experiment_id}/views/{comparison_id}', view_history),
    )
    for path, endpoint in history_routes:
        app.add_api_route(path, endpoint, methods=['GET'])

    def add_compose_history(suffix, key, method):
        async def endpoint(experiment_id: str, request: Request, brain: str = 'brain'):
            return await serve(request, brain, key, _COMPOSE, method, experiment_id)

        endpoint.__name__ = f'experiment_{suffix}'.replace('-', '_')
        path = f'/improvement-experiments/{{experiment_id}}/{suffix}'
        app.add_api_route(path, endpoint, methods=['GET'])

    for suffix, key, method in _COMPOSE_HISTORY:
        add_compose_history(suffix, key, method)

    async def revoke_compose(principal, experiment_id, body):
        """Check the grant in the read store, and again in the write store before revoking."""
        permissions = _load_class(_COMPOSE)
        read_side = await open_store()
        grants = permissions.from_existing(read_side)
        authorization = body['authorization_id']
        await _settled_call(grants.scope, principal, experiment_id, authorization)
        if deps.write_store is not None:
            write_side = await _settled_call(deps.write_store)
            if not _same_store(write_side, read_side):
                raise PermissionError('experiment_compose_store_unavailable')
            grants = permissions.from_existing(write_side)
            await _settled_call(grants.scope, principal, experiment_id, authorization)
        return await _settled_call(grants.revoke, principal, **body)

    async def run_workflow(service, compose_key, principal, identifier, operation, body):
        """Workflow step; a compose event already running joins its live owner."""
        step = (principal, identifier, operation, body)
        tracked = compose_key is not None
        if not tracked:
            return await service.workflow(*step)
        live_owner = running_composes.get(compose_key)
        if live_owner is not None:
            return await live_owner.workflow(*step)
        running_composes[compose_key] = service
        try:
            return await service.workflow(*step)
        finally:
            running_composes.pop(compose_key, None)

    async def notify_report(principal, outcome):
        """Run the after-report hook; its failure never undoes the stored report."""
        if deps.after_report is None or not isinstance(outcome, dict):
            return
        if not outcome.get('report_id'):
            return
        try:
            await _settled_call(deps.after_report, principal, outcome['report_id'])
        except Exception as hook_error:  # noqa: BLE001 - the report is already durable
            label = f'{type(hook_error).__name__}: {hook_error}'
            print(f'[improvement canary] after report: {label}', file=sys.stderr)

    async def replay_compose(principal, operation, experiment_id, body):
        """Ask the compose history first: (key, live service, replayed?, earlier answer)."""
        grants = await open_reader(_COMPOSE)
        replayed, earlier = await _settled_call(
            grants.replay_control, principal, experiment_id, operation, body
        )
        compose_key = (principal.brain_id, experiment_id, body['event_key'])
        return compose_key, running_composes.get(compose_key), replayed, earlier

    async def run_control(principal, operation, experiment_id, body):
        if operation == 'compose-revoke':
            return await revoke_compose(principal, experiment_id, body)

        compose_key, service = None, None
        if operation in _COMPOSE_REPLAYS:
            compose_key, service, replayed, earlier = await replay_compose(
                principal, operation, experiment_id, body
            )
            # A finished event answers from history unless this process is still running it.
            if replayed and service is None:
                return earlier

        from improvement_experiment_service import ExperimentService as service_class

        service = await _settled_call(deps.service) if service is None else service
        if type(service) is not service_class:
            raise TypeError('concrete_experiment_service_required')

        identifier = body['experiment_id'] if operation == 'create' else experiment_id
        if operation in experiment_requests.WORKFLOW_CONTROLS:
            return await run_workflow(service, compose_key, principal, identifier, operation, body)
        if operation in _KEYWORD_CONTROLS:
            return await getattr(service, operation)(principal, identifier, **body)
        outcome = await service.control(principal, identifier, operation, body)
        if operation == 'report':
            await notify_report(principal, outcome)
        return outcome

    async def post_control(request, brain, operation, experiment_id=None):
        async def action(principal, body):
            return await run_control(principal, operation, experiment_id, body)

        ids = () if experiment_id is None else (experiment_id,)
        return await answer(
            request, brain, action, key='result', operation=operation, identifiers=ids
        )

    async def experiment_create(request: Request, brain: str = 'brain'):
        return await post_control(request, brain, 'create')

    app.add_api_route('/improvement-experiments', experiment_create, methods=['POST'])

    def add_control(operation):
        async def endpoint(experiment_id: str, request: Request, brain: str = 'brain'):
            return await post_control(request, brain, operation, experiment_id)

        endpoint.__name__ = f'experiment_{operation}'
        path = f'/improvement-experiments/{{experiment_id}}/{operation}'
        app.add_api_route(path, endpoint, methods=['POST'])

    for operation in (*_CONTROL_ROUTES, *sorted(experiment_requests.WORKFLOW_CONTROLS)):
        add_control(operation)
