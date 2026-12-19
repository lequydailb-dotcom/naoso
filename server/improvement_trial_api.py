"""HTTP routes for improvement trials run by the brain owner.

The application keeps its own login and CSRF layers; this module only adds the owner gate.
Registering the routes builds nothing on its own: stores, hosts and services all come from
the host through TrialApiDeps, and a request can never choose its principal or runtime pins.
"""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass, field
from typing import Callable

from fastapi import Request
from fastapi.responses import JSONResponse, Response

import localefmt
import improvement_cases as IC
import improvement_store as IM
from evidence_store import redact
from improvement_blobs import AssetUnavailable
from improvement_trial_associations import TrialCaseAssociations
from improvement_trial_decisions import OwnerDecisionStore
from improvement_trial_host import HostContextStore
from improvement_trial_records import HostContextRecords
from improvement_trial_requests import TrialRequestError, parse_body, project_contract
from improvement_trial_results import TrialResults
from improvement_trial_runner import _settled_call
from improvement_trial_service import OwnerTrialService, recover_trials
from improvement_trial_views import read_trial
from improvement_trials import TrialStore
from resonance_store import Principal

# Every factory the host must hand over. The owner gate may be async; the others may not,
# because they are driven through _settled_call on a worker thread.
_FACTORY_NAMES = (
    'read_store',
    'write_store',
    'resolve_brain',
    'owner_session',
    'capture_host',
    'service',
    'active_service',
)
_SYNC_ONLY = tuple(name for name in _FACTORY_NAMES if name != 'owner_session')

_CONTEXT_FIELDS = (
    'context_id',
    'experiment_id',
    'baseline_context_hash',
    'scope_hash',
    'grant_hash',
    'engine_config_hash',
    'target_generations',
    'policy_version',
    'grant_status',
    'generation',
)
_ENGINE_FIELDS = ('provider', 'engine_id', 'model', 'reasoning')
_DECISION_FIELDS = ('output_hash', 'contract_hash', 'expected_generation', 'event_key')

_PATH_PARAM = re.compile(r'\{(\w+)\}')
_MAX_ATTEMPT_DIGITS = 19


def _is_coroutine_callable(target) -> bool:
    if inspect.iscoroutinefunction(target):
        return True
    return inspect.iscoroutinefunction(getattr(target, '__call__', None))


@dataclass
class TrialApiDeps:
    read_store: Callable[[], IM.ImprovementStore | None]
    write_store: Callable[[], IM.ImprovementStore]
    resolve_brain: Callable[[str], str]
    owner_session: Callable[[Request], Response | None]
    capture_host: Callable[[list | None], HostContextStore]
    service: Callable[[], OwnerTrialService]
    active_service: Callable[[], OwnerTrialService | None]
    checker_registry: dict[str, Callable] = field(default_factory=dict)

    def __post_init__(self):
        if any(not callable(getattr(self, name)) for name in _FACTORY_NAMES):
            raise TypeError('trial_api_dependencies_required')
        if type(self.checker_registry) is not dict:
            raise TypeError('trial_api_checker_registry_required')
        if any(_is_coroutine_callable(getattr(self, name)) for name in _SYNC_ONLY):
            raise TypeError('synchronous_trial_api_factory_required')


def _require_identifier(raw):
    if type(raw) is str and IC._ID.fullmatch(raw):
        return
    raise TrialRequestError


def _parse_attempt(raw) -> int:
    well_formed = (
        type(raw) is str and raw.isascii() and raw.isdecimal() and len(raw) <= _MAX_ATTEMPT_DIGITS
    )
    number = int(raw) if well_formed else 0
    if 1 <= number < 1 << 63:
        return number
    raise TrialRequestError


def _context_view(record):
    """Public projection of a host context: listed fields plus a trimmed engine block."""
    view = dict((name, record[name]) for name in _CONTEXT_FIELDS)
    engine = record['engine_config']
    view['engine_config'] = dict((name, engine[name]) for name in _ENGINE_FIELDS)
    return view


def _classify(error):
    if isinstance(error, TrialRequestError):
        return error.status_code, error.code
    if isinstance(error, IM.ConflictError):
        return 409, 'trial_conflict'
    if isinstance(error, PermissionError):
        return 403, 'trial_scope_unavailable'
    if isinstance(error, ValueError):
        text = str(error)
        if text == 'unknown_brain' or text.startswith(('invalid_', 'duplicate_')):
            return 422, 'invalid_trial_request'
    return 503, 'trial_unavailable'


def _failure_response(error):
    status, reason = _classify(error)
    payload = {
        'ok': False,
        'reason': reason,
        'error': localefmt.chu(
            'Không thể thực hiện yêu cầu thử nghiệm trong phạm vi hiện tại.',
            'The trial request is unavailable in the current scope.',
        ),
    }
    return JSONResponse(payload, status_code=status)


def _endpoint_signature(path_names):
    """Signature FastAPI reads: the request, every path segment as str, then ?brain=."""
    keyword = inspect.Parameter.POSITIONAL_OR_KEYWORD
    params = [inspect.Parameter('request', keyword, annotation=Request)]
    params.extend(inspect.Parameter(name, keyword, annotation=str) for name in path_names)
    params.append(inspect.Parameter('brain', keyword, default='brain', annotation=str))
    return inspect.Signature(params)


def register(app, deps: TrialApiDeps):
    if type(deps) is not TrialApiDeps:
        raise TypeError('trial_api_dependencies_required')

    # Factories are looked up on deps at call time, so a host may swap them after register.

    async def open_store(writable=False):
        factory = deps.write_store if writable else deps.read_store
        opened = await _settled_call(factory)
        if opened is None and not writable:
            raise PermissionError('trial_records_unavailable')
        if type(opened) is not IM.ImprovementStore:
            raise TypeError('concrete_trial_api_store_required')
        return opened

    async def trial_view(assets, principal, trial_id):
        # Every trial route answers with the same redacted read model.
        return await _settled_call(read_trial, assets, principal, trial_id)

    async def open_host(selections):
        captured = await _settled_call(deps.capture_host, selections)
        if type(captured) is not HostContextStore:
            raise TypeError('concrete_trial_api_host_required')
        return captured

    async def open_service(active=False):
        runner = await _settled_call(deps.active_service if active else deps.service)
        if active and runner is None:
            return None
        if type(runner) is not OwnerTrialService:
            raise TypeError('concrete_trial_api_service_required')
        return runner

    async def check_owner(request):
        verdict = deps.owner_session(request)
        if inspect.isawaitable(verdict):
            verdict = await verdict
        if verdict is not None and not isinstance(verdict, Response):
            raise TypeError('trial_owner_session_response_required')
        return verdict

    async def handle(request, brain, path, spec):
        operation, response_key, status, handler = spec
        try:
            # The owner gate runs before the body is read and before any factory is touched.
            refusal = await check_owner(request)
            if refusal is not None:
                return refusal
            brain_id = await _settled_call(deps.resolve_brain, brain)
            if type(brain_id) is not str or not brain_id:
                raise TypeError('concrete_trial_brain_required')
            principal = Principal('owner', 'owner', brain_id)
            for name, raw in path.items():
                if name != 'attempt':
                    _require_identifier(raw)
            attempt = _parse_attempt(path['attempt']) if 'attempt' in path else None
            body = None if operation is None else await parse_body(request, operation)
            result = await handler(principal, body, attempt, path)
            if redact(result) != result:
                raise AssetUnavailable('trial_api_view_unavailable')
            return JSONResponse({'ok': True, response_key: result}, status_code=status)
        except Exception as error:
            # CancelledError is a BaseException and passes through, letting owned work drain.
            return await _settled_call(_failure_response, error)

    def mount(method, path, name, operation, response_key, status=200):
        path_names = _PATH_PARAM.findall(path)

        def attach(handler):
            spec = (operation, response_key, status, handler)

            async def endpoint(request, brain='brain', **segments):
                values = {key: segments[key] for key in path_names}
                return await handle(request, brain, values, spec)

            endpoint.__name__ = endpoint.__qualname__ = name
            endpoint.__signature__ = _endpoint_signature(path_names)
            app.add_api_route(path, endpoint, methods=[method], name=name)
            return handler

        return attach

    # The fixed recovery path goes in before any path with a {trial_id} segment.

    @mount(
        'POST',
        '/improvement-trials/recover',
        'improvement_trial_recover',
        'recover_trials',
        'recovery',
    )
    async def recover(principal, body, attempt, path):
        assets = await open_store(True)
        return await _settled_call(recover_trials, assets, principal, event_key=body['event_key'])

    @mount(
        'POST',
        '/improvement-contexts/{experiment_id}',
        'improvement_context_create',
        'create_context',
        'context',
        201,
    )
    async def create_context(principal, body, attempt, path):
        selections = body['source_selections']
        capture = await open_host(selections)
        record = await _settled_call(
            capture.create,
            principal,
            path['experiment_id'],
            body['surface'],
            body['target_ids'],
            source_refs=[item['source_ref'] for item in selections],
            event_key=body['event_key'],
        )
        return _context_view(record)

    @mount(
        'GET', '/improvement-contexts/{experiment_id}', 'improvement_context_get', None, 'context'
    )
    async def get_context(principal, body, attempt, path):
        records = HostContextRecords(await open_store())
        record = await _settled_call(records.get, principal, path['experiment_id'])
        return _context_view(record)

    @mount(
        'POST',
        '/improvement-contexts/{experiment_id}/revoke',
        'improvement_context_revoke',
        'revoke_context',
        'context',
    )
    async def revoke_context(principal, body, attempt, path):
        records = HostContextRecords(await open_store(True))
        record = await _settled_call(records.revoke, principal, path['experiment_id'], **body)
        return _context_view(record)

    @mount(
        'POST',
        '/improvement-contexts/{experiment_id}/snapshots',
        'improvement_snapshot_create',
        'capture_snapshot',
        'snapshot',
        201,
    )
    async def capture_snapshot(principal, body, attempt, path):
        capture = await open_host(None)
        return await _settled_call(
            capture.capture_snapshot, principal, path['experiment_id'], **body
        )

    @mount(
        'POST',
        '/improvement-contracts',
        'improvement_contract_create',
        'create_contract',
        'contract',
        201,
    )
    async def create_contract(principal, body, attempt, path):
        contract = await _settled_call(
            project_contract, body, checker_registry=deps.checker_registry
        )
        cases = IC.CaseStore(await open_store(True))
        return await _settled_call(
            cases.put_contract, principal, contract, event_key=body['event_key']
        )

    @mount(
        'POST',
        '/improvement-contexts/{experiment_id}/case-sets',
        'improvement_case_set_create',
        'create_case_set',
        'case_set',
        201,
    )
    async def create_case_set(principal, body, attempt, path):
        host = await open_host(None)
        linker = TrialCaseAssociations(host, checker_registry=deps.checker_registry)
        return await _settled_call(
            linker.create,
            principal,
            path['experiment_id'],
            body['contract_id'],
            body['cases'],
            body['seed'],
            event_key=body['event_key'],
        )

    @mount(
        'POST', '/improvement-bundles', 'improvement_bundle_create', 'create_bundle', 'bundle', 201
    )
    async def create_bundle(principal, body, attempt, path):
        assets = await open_store(True)
        return await _settled_call(assets.create_bundle, principal, **body)

    @mount('POST', '/improvement-trials', 'improvement_trial_start', 'start_trial', 'trial', 202)
    async def start_trial(principal, body, attempt, path):
        runner = await open_service()
        return await runner.start(principal, body)

    @mount('GET', '/improvement-trials/{trial_id}', 'improvement_trial_get', None, 'trial')
    async def get_trial(principal, body, attempt, path):
        assets = await open_store()
        return await trial_view(assets, principal, path['trial_id'])

    @mount(
        'POST',
        '/improvement-trials/{trial_id}/cancel',
        'improvement_trial_cancel',
        'cancel_trial',
        'trial',
    )
    async def cancel_trial(principal, body, attempt, path):
        trial_id = path['trial_id']
        live = await open_service(True)
        if live is not None:
            return await live.cancel(principal, trial_id, **body)
        assets = await open_store(True)
        await _settled_call(TrialStore(assets).cancel, principal, trial_id, **body)
        return await trial_view(assets, principal, trial_id)

    @mount(
        'POST',
        '/improvement-trials/{trial_id}/attempts/{attempt}/owner-decisions',
        'improvement_owner_decision',
        'record_owner_decision',
        'trial',
    )
    async def record_decision(principal, body, attempt, path):
        trial_id = path['trial_id']
        assets = await open_store(True)
        decisions = OwnerDecisionStore(TrialStore(assets))
        extras = {name: body[name] for name in _DECISION_FIELDS}
        await _settled_call(
            decisions.record,
            principal,
            trial_id,
            attempt,
            body['criterion_id'],
            body['verdict'],
            **extras,
        )
        return await trial_view(assets, principal, trial_id)

    @mount(
        'POST',
        '/improvement-trials/{trial_id}/attempts/{attempt}/reevaluate',
        'improvement_trial_reevaluate',
        'reevaluate',
        'trial',
    )
    async def reevaluate(principal, body, attempt, path):
        trial_id = path['trial_id']
        assets = await open_store(True)
        results = TrialResults(TrialStore(assets))
        await _settled_call(
            results.reevaluate,
            principal,
            trial_id,
            attempt,
            **body,
            checker_registry=deps.checker_registry,
        )
        return await trial_view(assets, principal, trial_id)
