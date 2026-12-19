"""Adapter that runs real operation identities on the selected native engine."""

from __future__ import annotations

import asyncio
import math
import time
from contextlib import aclosing

from improvement_cases import _digest, _fields, _frozen
from improvement_claude import ClaudeTrialAdapter, _verify_owned
from improvement_operation_workspace import OperationWorkspace
from improvement_store import _hash

_REQUEST_FIELDS = frozenset(
    (
        'version',
        'operation_id',
        'attempt',
        'role',
        'purpose',
        'deadline_at',
        'engine_config_hash',
        'capability_hash',
    )
)
# request fields the workspace receipt has to repeat exactly
_RECEIPT_FIELDS = ('operation_id', 'attempt', 'role', 'purpose')
_HASH_FIELDS = ('engine_config_hash', 'capability_hash')


def _is_int(value, allowed) -> bool:
    return type(value) is int and value in allowed


def _check_request(request) -> None:
    """Refuse a request that has the wrong shape, an unknown version or attempt, or a deadline already past."""
    _fields(request, set(_REQUEST_FIELDS))
    if not _is_int(request['version'], (1,)) or not _is_int(request['attempt'], (1, 2)):
        raise ValueError('invalid_operation_execution_request')
    deadline = request['deadline_at']
    usable = type(deadline) in (int, float) and math.isfinite(deadline)
    if not usable or deadline <= time.time():
        raise ValueError('operation_deadline_expired')
    for field in _HASH_FIELDS:
        _digest(request[field])


class ClaudeOperationAdapter:
    def __init__(self, config_pin, *, workspace=None, before_engine_start=None):
        # the selected runtime's own verification is reused; no Trial is created here
        self._native = ClaudeTrialAdapter(config_pin)
        self.pin = self._native.pin
        if workspace is not None and type(workspace) is not OperationWorkspace:
            raise TypeError('concrete_operation_workspace_required')
        self.workspace = workspace
        self.before_engine_start = before_engine_start

    def verify(self):
        return self._native.verify()

    def bind_native_authority(self, assets, principal, *, scope_hash, current, lock=None):
        self._native.bind_native_authority(
            assets, principal, scope_hash=scope_hash, current=current, lock=lock
        )

    async def verify_async(self):
        return await self._native.verify_async()

    def _drifted(self, request, receipt, manifest) -> bool:
        if any(request[field] != receipt[field] for field in _RECEIPT_FIELDS):
            return True
        wanted = request['engine_config_hash']
        return wanted != manifest['engine_config_hash'] or wanted != _hash(self.pin)

    def _native_packets(self, request, receipt, manifest, on_closing_observations):
        """Packets from the native parent boundary (manifest version 2)."""
        boundary = self._native._native_boundary
        if boundary is None:
            raise ValueError('operation_native_parent_unbound')
        from improvement_operation_profile import operation_system_prompt

        return boundary.execute(
            'operation',
            request,
            receipt,
            adapter=self._native,
            workspace_root=self.workspace.root,
            brain_id=manifest['brain_id'],
            before_engine_start=self.before_engine_start,
            system_prompt=operation_system_prompt(manifest),
            tool_policy='fixture_only',
            on_closing_observations=on_closing_observations,
        )

    async def _worker_packets(self, request, receipt, manifest):
        """Packets from the legacy worker transport, after the capability still matches the request."""
        if self._native._native_boundary is not None:
            raise ValueError('operation_native_parent_legacy_input')
        checked = await _verify_owned(self)
        if (
            not checked.get('supported')
            or checked.get('capability_hash') != request['capability_hash']
        ):
            raise ValueError('operation_capability_drift')
        from improvement_native_transport import execute_worker

        return execute_worker(
            'operation',
            request,
            receipt,
            config_pin=self.pin,
            workspace_root=self.workspace.root,
            brain_id=manifest['brain_id'],
            before_engine_start=self.before_engine_start,
        )

    async def execute(self, request, workspace, *, on_closing_observations=None):
        if self.workspace is None or not callable(self.before_engine_start):
            raise ValueError('operation_start_boundary_unbound')
        request = _frozen(request)
        receipt = _frozen(workspace)
        _check_request(request)
        manifest = await asyncio.to_thread(self.workspace.validate, receipt)
        if self._drifted(request, receipt, manifest):
            raise ValueError('operation_configuration_drift')
        if manifest['version'] == 2:
            source = self._native_packets(request, receipt, manifest, on_closing_observations)
        else:
            source = await self._worker_packets(request, receipt, manifest)
        async with aclosing(source) as packets:
            async for packet in packets:
                yield packet
