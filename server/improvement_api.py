"""Owner-only M0 metadata routes, loaded lazily. Trials and conditional activation are not
wired up here."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from fastapi import Request
from fastapi.responses import JSONResponse

import localefmt
from improvement_assets import capture_source
from improvement_blobs import AssetUnavailable
from improvement_store import ConflictError, SchemaError
from resonance_store import Principal

# `manual_apply`: the owner may apply an authorized candidate to one assistant chat (M2E).
# `activation` stays False because no conditional or automatic activation exists.
CAPABILITIES = {'capture': True, 'trial': False, 'activation': False, 'manual_apply': True}

# Failures a route turns into a JSON error instead of a crash.
_HANDLED = (ValueError, PermissionError, AssetUnavailable, SchemaError, OSError)
# Failures whose text is a host-defined code that is safe to echo back.
_CODED = (ValueError, PermissionError, AssetUnavailable, SchemaError)
_POLICY_MODES = ('off', 'suggest')
_NO_POLICY = {'mode': 'suggest', 'version': 0}


@dataclass
class ImprovementApiDeps:
    read_store: Callable
    write_store: Callable
    resolve_brain: Callable[[str], str]
    agent_key: Callable[[str, str], str] = lambda root, slug: ''


def strict_brain(value: str, *, default_root: Path, brains_root: Path) -> str:
    """Resolve a brain the caller named explicitly, without the chat's fallback."""
    name = str(value or '').strip()
    if name == 'brain':
        folder = Path(default_root)
    else:
        name = name.removeprefix('path:')
        folder = Path(name)
        if not folder.is_absolute():
            plain = name and name not in ('.', '..') and not any(c in name for c in '/\\:')
            if not plain:
                raise ValueError('unknown_brain')
            folder = Path(brains_root) / name
    if not folder.is_dir():
        raise ValueError('unknown_brain')
    return str(folder.resolve(strict=True))


async def _body(request: Request, required: set[str], optional: set[str] | None = None) -> dict:
    try:
        data = await request.json()
    except Exception as error:
        raise ValueError('invalid_json') from error
    if not isinstance(data, dict):
        raise ValueError('invalid_fields')
    allowed = required | (optional or set())
    if not required.issubset(data) or set(data) - allowed:
        raise ValueError('invalid_fields')
    key = data.get('event_key')
    if not isinstance(key, str) or not 8 <= len(key) <= 160:
        raise ValueError('invalid_event_key')
    return data


def _status_and_text(error: Exception):
    if isinstance(error, ConflictError):
        return 409, localefmt.chu(
            'Phiên bản đã đổi. Hãy tải lại trước khi quyết định.',
            'The version changed. Refresh before deciding.',
        )
    if isinstance(error, PermissionError):
        status = 404 if str(error).endswith('unavailable') else 403
        return status, localefmt.chu(
            'Không thể thực hiện trong phạm vi hiện tại.', 'Unavailable in the current scope.'
        )
    if isinstance(error, (AssetUnavailable, SchemaError, OSError)):
        return 503, localefmt.chu(
            'Chưa đọc được dữ liệu cải tiến. Hãy thử lại.',
            'Improvement data is unavailable. Try again.',
        )
    status = 404 if str(error) == 'unknown_brain' else 422
    return status, localefmt.chu(
        'Thông tin cải tiến hoặc bộ não chưa hợp lệ.',
        'Invalid improvement data or brain selection.',
    )


def _error(error: Exception):
    status, text = _status_and_text(error)
    # Only host-defined codes go out, never source bytes or storage paths.
    reason = str(error) if isinstance(error, _CODED) else 'storage_unavailable'
    return JSONResponse({'ok': False, 'error': text, 'reason': reason}, status_code=status)


def _in_thread(fn, *args, **kwargs):
    return asyncio.to_thread(fn, *args, **kwargs)


def register(app, deps: ImprovementApiDeps):
    async def owner(brain: str):
        root = await _in_thread(deps.resolve_brain, brain)
        return Principal('owner', 'owner', root)

    async def read_policy(principal):
        store = await _in_thread(deps.read_store)
        if not store:
            return dict(_NO_POLICY), store
        return await _in_thread(store.get_policy, principal), store

    async def as_owner(brain, work):
        # Every route acts for the owner of the named brain; failures become JSON errors.
        try:
            principal = await owner(brain)
            return await work(principal)
        except _HANDLED as error:
            return _error(error)

    def with_capabilities(policy):
        return {'ok': True, 'policy': policy, 'capabilities': dict(CAPABILITIES)}

    @app.get('/improvement-policy')
    async def improvement_policy(brain: str = 'brain'):
        async def work(principal):
            policy, _ = await read_policy(principal)
            return with_capabilities(policy)

        return await as_owner(brain, work)

    @app.put('/improvement-policy')
    async def improvement_set_policy(request: Request, brain: str = 'brain'):
        async def work(principal):
            data = await _body(request, {'mode', 'expected_version', 'event_key'})
            if data['mode'] not in _POLICY_MODES or type(data['expected_version']) is not int:
                raise ValueError('unsupported_improvement_policy')
            store = await _in_thread(deps.write_store)
            policy = await _in_thread(
                store.set_policy,
                principal,
                data['mode'],
                expected_version=data['expected_version'],
                event_key=data['event_key'],
            )
            return with_capabilities(policy)

        return await as_owner(brain, work)

    @app.get('/improvement-targets')
    async def improvement_targets(brain: str = 'brain'):
        async def work(principal):
            _, store = await read_policy(principal)
            found = await _in_thread(store.targets, principal) if store else []
            return {'ok': True, 'targets': found}

        return await as_owner(brain, work)

    @app.post('/improvement-targets/capture')
    async def improvement_capture(request: Request, brain: str = 'brain'):
        async def work(principal):
            data = await _body(request, {'kind', 'slug', 'event_key'}, {'expected_generation'})
            policy, _ = await read_policy(principal)
            if policy['mode'] == 'off':
                raise PermissionError('improvement_disabled')
            root = principal.brain_id
            source, content = await _in_thread(
                capture_source,
                Path(root),
                data['kind'],
                data['slug'],
                agent_identity=lambda: deps.agent_key(root, data['slug']),
            )
            store = await _in_thread(deps.write_store)
            captured = await _in_thread(
                store.capture,
                principal,
                source,
                content,
                event_key=data['event_key'],
                expected_generation=data.get('expected_generation'),
            )
            return {'ok': True, 'capture': captured}

        return await as_owner(brain, work)

    @app.get('/improvement-targets/{target_id}/revisions')
    async def improvement_revisions(target_id: str, brain: str = 'brain'):
        async def work(principal):
            _, store = await read_policy(principal)
            if store is None:
                raise PermissionError('target_unavailable')
            history = await _in_thread(store.revisions, principal, target_id)
            return {'ok': True, 'revisions': history}

        return await as_owner(brain, work)

    @app.post('/improvement-targets/{target_id}/retire')
    async def improvement_retire(target_id: str, request: Request, brain: str = 'brain'):
        async def work(principal):
            data = await _body(request, {'expected_generation', 'event_key'})
            reader = await _in_thread(deps.read_store)
            if reader is None:
                raise PermissionError('target_unavailable')
            # Reading the revisions first proves the target exists for this owner.
            await _in_thread(reader.revisions, principal, target_id)
            writer = await _in_thread(deps.write_store)
            retired = await _in_thread(
                writer.retire,
                principal,
                target_id,
                expected_generation=data['expected_generation'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'target': retired}

        return await as_owner(brain, work)

    return deps
