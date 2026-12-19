"""HTTP routes the brain owner uses to author and review skill-edit candidates.

Writes run as tracked operations, so shutting down waits for SQL and blob work already started
instead of cutting it off halfway.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass
from typing import Callable

from fastapi import Request
from fastapi.responses import JSONResponse, Response

import localefmt
import improvement_assets as IA
import improvement_cases as IC
import improvement_store as IM
from evidence_store import redact
from improvement_blobs import AssetUnavailable, MAX_ASSET_BYTES
from improvement_candidate_records import CandidateRecords, identifier
from improvement_private_review import PrivateReview
from improvement_skill_candidates import SkillCandidates
from improvement_skill_patch import _FIELDS as PATCH_FIELDS
from improvement_trial_requests import read_json, _json_tree, TrialRequestError
from improvement_trial_runner import _drain, _settled_call
from resonance_store import Principal


async def _owned_result(task):
    """Wait for `task` even through cancellation, then hand back its outcome."""
    outcome, cancellation = await _drain(asyncio.gather(task, return_exceptions=True))
    if cancellation is not None:
        raise cancellation
    (value,) = outcome
    if isinstance(value, BaseException):
        raise value
    return value


def _mark_retrieved(task):
    # Reading the exception keeps asyncio from logging "exception was never retrieved".
    if not task.cancelled():
        task.exception()


class CandidateOperations:
    """Keeps every SQL/blob operation, reads included, running to completion through cancellation."""

    def __init__(self):
        self._owner_loop = None  # the event loop that first used this object
        self._operations: set[asyncio.Task] = set()
        self._closed = False
        self._final_wait = None  # created once by close(), awaited by every close() call

    def _check_loop(self):
        current = asyncio.get_running_loop()
        if self._owner_loop is None:
            self._owner_loop = current
        if self._owner_loop is not current:
            raise RuntimeError('candidate_operations_loop_changed')

    async def run(self, action):
        self._check_loop()
        if self._closed:
            raise RuntimeError('candidate_operations_closed')
        job = asyncio.create_task(_settled_call(action))
        self._operations.add(job)
        job.add_done_callback(self._operations.discard)
        job.add_done_callback(_mark_retrieved)
        return await _owned_result(job)

    async def _wait_for_all(self):
        pending = tuple(self._operations)
        await _drain(asyncio.gather(*pending, return_exceptions=True))

    async def close(self):
        self._check_loop()
        self._closed = True
        if self._final_wait is None:
            self._final_wait = asyncio.create_task(self._wait_for_all())
            self._final_wait.add_done_callback(_mark_retrieved)
        await _owned_result(self._final_wait)


_DEPENDENCY_NAMES = (
    'read_store',
    'write_store',
    'resolve_brain',
    'owner_session',
    'operations',
    'pack_state_dir',
)


def _is_async(target) -> bool:
    return inspect.iscoroutinefunction(target) or inspect.iscoroutinefunction(
        getattr(target, '__call__', None)
    )


@dataclass
class CandidateApiDeps:
    read_store: Callable[[], IM.ImprovementStore | None]
    write_store: Callable[[], IM.ImprovementStore | None]
    resolve_brain: Callable[[str], str]
    owner_session: Callable[[Request], Response | None]
    operations: Callable[[], CandidateOperations]
    pack_state_dir: Callable[[], str]

    def __post_init__(self):
        # One pass in field order, so the first bad dependency decides which error is raised.
        # Only the owner gate may be async: every other factory runs on a worker thread.
        for name in _DEPENDENCY_NAMES:
            factory = getattr(self, name)
            if not callable(factory):
                raise TypeError('candidate_api_dependencies_required')
            if name != 'owner_session' and _is_async(factory):
                raise TypeError('synchronous_candidate_factory_required')


_BODY_FIELDS = {
    'region': {
        'experiment_id',
        'base_revision_id',
        'start',
        'end',
        'expected_target_generation',
        'event_key',
    },
    'stage': {'experiment_id', 'patch', 'event_key'},
    'authorize': {'expected_generation', 'before_hash', 'after_hash', 'event_key'},
    'revoke': {'expected_generation', 'event_key'},
    'review': set(),
    'artifact': {'attempt'},
    'baseline': {'target_id'},
}
_ID_FIELDS = ('experiment_id', 'base_revision_id', 'target_id')
_COUNTER_FIELDS = ('expected_generation', 'attempt')
_HASH_FIELDS = ('before_hash', 'after_hash')
_EVENT_KEY_LENGTH = range(8, 161)
_INT64_MAX = (1 << 63) - 1
# Anything the checks below can raise on a malformed body; all of it becomes a plain 400.
_MALFORMED = (ValueError, KeyError, TypeError, UnicodeError, RecursionError, OverflowError)


def _require_int(candidate, low=1, high=_INT64_MAX):
    if type(candidate) is int and low <= candidate <= high:
        return
    raise TrialRequestError()


def _check_body(body, operation):
    _json_tree(body)
    IC._fields(body, _BODY_FIELDS[operation])
    if 'event_key' in body:
        event_key = body['event_key']
        if type(event_key) is not str or len(event_key) not in _EVENT_KEY_LENGTH:
            raise TrialRequestError
    for name in _ID_FIELDS:
        if name in body:
            identifier(body[name])
    if operation == 'stage':
        patch = body['patch']
        IC._fields(patch, PATCH_FIELDS)
        identifier(patch['target_id'])
        identifier(patch['base_revision_id'])
        IC._digest(patch['before_hash'])
    if operation == 'region':
        _require_int(body['start'], 0, MAX_ASSET_BYTES)
        _require_int(body['end'], body['start'], MAX_ASSET_BYTES)
        _require_int(body['expected_target_generation'])
    for name in _COUNTER_FIELDS:
        if name in body:
            _require_int(body[name])
    for name in _HASH_FIELDS:
        if name in body:
            IC._digest(body[name])


def _validated(body, operation):
    """`body` after every shape check for `operation`; any failure is a TrialRequestError."""
    try:
        _check_body(body, operation)
    except _MALFORMED:
        raise TrialRequestError() from None
    return body


def _status_and_reason(error):
    if isinstance(error, TrialRequestError):
        too_large = error.status_code == 413
        reason = 'candidate_request_too_large' if too_large else 'invalid_candidate_request'
        return error.status_code, reason
    if isinstance(error, IM.ConflictError):
        return 409, 'candidate_conflict'
    if isinstance(error, PermissionError):
        return 403, 'candidate_scope_unavailable'
    if isinstance(error, ValueError) and not isinstance(error, IA.SourceError):
        return 400, 'invalid_candidate_request'
    return 503, 'candidate_unavailable'


def _failure(error):
    status, reason = _status_and_reason(error)
    message = localefmt.chu(
        'Không thể thực hiện yêu cầu cải tiến trong phạm vi hiện tại.',
        'The improvement request is unavailable in the current scope.',
    )
    return JSONResponse({'ok': False, 'reason': reason, 'error': message}, status_code=status)


def _valid_page_size(raw: str) -> bool:
    return len(raw) <= 3 and raw.isascii() and raw.isdecimal() and 1 <= int(raw) <= 100


_PATH_NAME = re.compile(r'\{(\w+)\}')


def _signature(order, defaults):
    """Endpoint signature in the given parameter order: request, path segments, query strings."""
    keyword = inspect.Parameter.POSITIONAL_OR_KEYWORD
    missing = inspect.Parameter.empty

    def describe(name):
        if name == 'request':
            return inspect.Parameter(name, keyword, annotation=Request)
        return inspect.Parameter(name, keyword, default=defaults.get(name, missing), annotation=str)

    return inspect.Signature([describe(name) for name in order])


def register(app, deps: CandidateApiDeps):
    if type(deps) is not CandidateApiDeps:
        raise TypeError('candidate_api_dependencies_required')

    async def gate(request):
        refusal = deps.owner_session(request)
        if inspect.isawaitable(refusal):
            refusal = await refusal
        if refusal is not None and not isinstance(refusal, Response):
            raise TypeError('candidate_owner_session_response_required')
        return refusal

    async def run_tracked(work):
        tracker = await _settled_call(deps.operations)
        if type(tracker) is not CandidateOperations:
            raise TypeError('concrete_candidate_operations_required')
        return await tracker.run(work)

    async def serve(request, brain, route, params):
        try:
            refusal = await gate(request)
            if refusal is not None:
                return refusal
            for raw_id in route['ids'](params):
                identifier(raw_id)
            if route['query'] is not None:
                route['query'](params)
            brain_id = await _settled_call(deps.resolve_brain, brain)
            if type(brain_id) is not str or not brain_id:
                raise TypeError('candidate_brain_required')
            principal = Principal('owner', 'owner', brain_id)
            operation = route['operation']
            body = None
            if operation is not None:
                body = _validated(await read_json(request), operation)

            def work():
                factory = deps.write_store if route['write'] else deps.read_store
                store = factory()
                if store is not None and type(store) is not IM.ImprovementStore:
                    raise TypeError('concrete_candidate_store_required')
                return route['action'](store, principal, body, params)

            # Reads with no body run directly; anything with a body is a tracked operation.
            pending = _settled_call(work) if operation is None else run_tracked(work)
            result = await pending
            if redact(result) != result:
                raise AssetUnavailable('candidate_view_unavailable')
            return JSONResponse({'ok': True, route['key']: result}, status_code=route['status'])
        except Exception as error:
            # CancelledError is a BaseException: tracked work settles before it propagates.
            return _failure(error)

    def mount(
        method,
        path,
        name,
        order,
        *,
        key,
        operation=None,
        write=False,
        status=200,
        query=None,
        ids=None,
        defaults=None,
    ):
        values = {'brain': 'brain', **(defaults or {})}
        path_names = _PATH_NAME.findall(path)

        def pick_ids(params):
            return ids(params) if ids is not None else tuple(params[n] for n in path_names)

        def attach(action):
            route = dict(
                action=action,
                key=key,
                operation=operation,
                write=write,
                status=status,
                query=query,
                ids=pick_ids,
            )

            async def endpoint(**params):
                request = params.pop('request')
                return await serve(request, params['brain'], route, params)

            endpoint.__name__ = endpoint.__qualname__ = name
            endpoint.__signature__ = _signature(order, values)
            app.add_api_route(path, endpoint, methods=[method], name=name)
            return action

        return attach

    def existing(store):
        if store is None:
            raise PermissionError('candidate_records_unavailable')
        return store

    def skill_candidates(assets):
        return SkillCandidates(existing(assets), pack_state_dir=deps.pack_state_dir())

    def private_review(assets):
        return PrivateReview(existing(assets), pack_state_dir=deps.pack_state_dir())

    def check_context_query(params):
        slug, limit = params['slug'], params['limit']
        if not IA._SLUG.fullmatch(slug) or slug in IA._DEVICES or not _valid_page_size(limit):
            raise TrialRequestError
        if params['cursor']:
            identifier(params['cursor'])

    @mount(
        'GET',
        '/improvement-candidate-contexts',
        'improvement_candidate_contexts',
        ('request', 'brain', 'slug', 'cursor', 'limit'),
        key='contexts',
        query=check_context_query,
        ids=lambda params: (),
        defaults={'slug': '', 'cursor': '', 'limit': '50'},
    )
    def list_contexts(assets, principal, body, params):
        if not assets:
            return {'items': [], 'next_cursor': None}
        return CandidateRecords(assets).contexts(
            principal,
            f'skills/{params["slug"]}/SKILL.md',
            cursor=params['cursor'] or None,
            limit=int(params['limit']),
        )

    @mount(
        'GET',
        '/improvement-candidates',
        'improvement_candidates',
        ('request', 'brain', 'experiment_id'),
        key='candidates',
        ids=lambda params: (params['experiment_id'],),
        defaults={'experiment_id': ''},
    )
    def list_candidates(assets, principal, body, params):
        if not assets:
            return []
        return CandidateRecords(assets).list(principal, params['experiment_id'])

    @mount(
        'POST',
        '/improvement-edit-regions',
        'improvement_edit_region',
        ('request', 'brain'),
        key='authority',
        operation='region',
        write=True,
        status=201,
    )
    def declare_region(assets, principal, body, params):
        return skill_candidates(assets).declare_region(
            principal,
            body['experiment_id'],
            body['base_revision_id'],
            body['start'],
            body['end'],
            expected_target_generation=body['expected_target_generation'],
            event_key=body['event_key'],
        )

    @mount(
        'POST',
        '/improvement-candidates',
        'improvement_candidate_stage',
        ('request', 'brain'),
        key='candidate',
        operation='stage',
        write=True,
        status=201,
    )
    def stage_candidate(assets, principal, body, params):
        return skill_candidates(assets).stage(
            principal, body['experiment_id'], body['patch'], event_key=body['event_key']
        )

    @mount(
        'POST',
        '/improvement-candidates/{candidate_id}/review',
        'improvement_candidate_review',
        ('candidate_id', 'request', 'brain'),
        key='review',
        operation='review',
    )
    def review_candidate(assets, principal, body, params):
        return private_review(assets).candidate(principal, params['candidate_id'])

    @mount(
        'POST',
        '/improvement-candidates/{candidate_id}/authorize',
        'improvement_candidate_authorize',
        ('candidate_id', 'request', 'brain'),
        key='authority',
        operation='authorize',
        write=True,
    )
    def authorize_candidate(assets, principal, body, params):
        return skill_candidates(assets).authorize_diff(
            principal,
            params['candidate_id'],
            expected_generation=body['expected_generation'],
            before_hash=body['before_hash'],
            after_hash=body['after_hash'],
            event_key=body['event_key'],
        )

    @mount(
        'POST',
        '/improvement-edit-authorities/{authority_id}/revoke',
        'improvement_candidate_authority_revoke',
        ('authority_id', 'request', 'brain'),
        key='authority',
        operation='revoke',
        write=True,
    )
    def revoke_authority(assets, principal, body, params):
        return CandidateRecords(existing(assets)).revoke_authority(
            principal,
            params['authority_id'],
            expected_generation=body['expected_generation'],
            event_key=body['event_key'],
        )

    @mount(
        'POST',
        '/improvement-trials/{trial_id}/artifact-review',
        'improvement_artifact_review',
        ('trial_id', 'request', 'brain'),
        key='review',
        operation='artifact',
    )
    def review_artifact(assets, principal, body, params):
        return private_review(assets).artifact(principal, params['trial_id'], body['attempt'])

    @mount(
        'POST',
        '/improvement-candidate-baselines/{experiment_id}/review',
        'improvement_candidate_baseline_review',
        ('experiment_id', 'request', 'brain'),
        key='review',
        operation='baseline',
    )
    def review_baseline(assets, principal, body, params):
        return private_review(assets).baseline(
            principal, params['experiment_id'], body['target_id']
        )
