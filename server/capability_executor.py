"""Capability leases and the executor that honours them (adaptive runtime, phase 6).

A lease pins one capability revision and schema to one task step and actor. The executor checks
the arguments against that lease, runs the tool once, and stores the result as evidence.

jsonschema is imported lazily: it costs about 50 ms and sits on main.py's start-up path although
only issue_lease and _validate need it, and only when a lease is really issued or checked. On a
VPS a slow start eats straight into the deploy healthcheck window. Both imports stay OUTSIDE the
try blocks on purpose: those blocks turn SchemaError into "invalid", so an import inside them would
make a missing jsonschema look like a bad schema, a gate that seems checked but checks nothing.
Outside the try an ImportError surfaces, just as a top-of-file import would.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import context_runtime
from capability_registry import CapabilityRegistry
from evidence_store import Evidence, EvidenceStore

EXECUTOR_POLICY_VERSION = 'readonly-executor-v1'

_COMPACT = (',', ':')
_READ_EFFECTS = frozenset({'none', 'read'})
_MAX_SCHEMA_DEPTH = 64
_MAX_SCHEMA_CHARS = 262_144
_MSG_BAD_LEASE = 'ERROR: capability lease không hợp lệ hoặc đã hết hạn.'
_MSG_REVISION = 'ERROR: capability revision đã thay đổi; cần resolve lại.'
_MSG_CLAIM = 'ERROR: capability lease đã dùng hoặc không còn hợp lệ.'
_MSG_SCHEMA = 'ERROR: arguments không đạt JSON Schema của capability.'
_EVIDENCE_HINT = 'Chỉ dùng excerpt này cho dữ liệu live và phải dẫn evidence_ref.'


def _canonical_sha256(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=_COMPACT, default=str)
    return hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest()


def arguments_hash(value: Any) -> str:
    """Canonical hash of the arguments for checkpoints and reuse; the raw arguments are not kept."""
    return _canonical_sha256(value)


def idempotency_key(
    task_id: str, logical_action_id: str, capability_id: str, capability_revision: str, args: Any
) -> str:
    """Duplicate-run guard (spec 14.2), computed over the normalised arguments.

    Every part comes from durable state, never from process memory, so the same write intent in
    the same task always yields the same key, even after a restart.
    """
    parts = {
        'task_id': task_id,
        'logical_action_id': logical_action_id,
        'capability_id': capability_id,
        'capability_revision': capability_revision,
    }
    keyed = {name: str(part or '') for name, part in parts.items()}
    keyed['args'] = args
    return _canonical_sha256(keyed)


def resource_lock_key(capability_id: str, args: Any, lock_fields: tuple[str, ...]) -> str:
    """Lock name for the touched resource; with no lock_fields the whole capability is locked."""
    if not lock_fields:
        return f'cap:{capability_id}'
    picked = {
        name: args.get(name) if isinstance(args, dict) else None for name in sorted(lock_fields)
    }
    return f'cap:{capability_id}:{_canonical_sha256(picked)[:32]}'


def _refers_outside(value: Any) -> bool:
    """True when a schema refers to anything outside itself ($ref not starting with '#/')."""
    if isinstance(value, dict):
        ref = value.get('$ref')
        outside = isinstance(ref, str) and bool(ref) and not ref.startswith('#/')
        return outside or any(_refers_outside(item) for item in value.values())
    if isinstance(value, list):
        return any(_refers_outside(item) for item in value)
    return False


def _nesting_depth(value: Any, limit: int = 65) -> int:
    """Nesting depth of dicts and lists; stops descending (and reports 66) past limit."""
    if limit < 1:
        return 66
    if isinstance(value, (dict, list)):
        children = value.values() if isinstance(value, dict) else value
        return 1 + max((_nesting_depth(child, limit - 1) for child in children), default=0)
    return 1


_BAD_NUMBER = (TypeError, ValueError, OverflowError)


def _as_int(value: Any, default: int) -> int:
    """int(value), or int(default) when value is not a usable integer."""
    with contextlib.suppress(*_BAD_NUMBER):
        return int(value)
    return int(default)


def _as_float(value: Any, default: float) -> float:
    """A finite float(value), or float(default)."""
    number = None
    with contextlib.suppress(*_BAD_NUMBER):
        number = float(value)
    if number is None or not math.isfinite(number):
        return float(default)
    return number


def _clamped_int(profile: dict, key: str, default: int, low: int, high: int) -> int:
    return max(low, min(_as_int(profile.get(key), default), high))


def _dict_or_empty(value) -> dict:
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class CapabilityLease:
    lease_id: str
    capability_id: str
    capability_name: str
    revision: str
    schema_hash: str
    schema: dict
    task_id: str
    step_id: str
    actor_hash: str
    allowed_effect: str
    resource_scope: dict
    expires_at: float
    brain: str
    timeout_seconds: float
    excerpt_chars: int
    max_artifact_bytes: int
    retention_seconds: int
    profile_id: str


@dataclass(frozen=True)
class InvocationResult:
    status: str
    model_payload: str
    invocation_id: str = ''
    evidence: Evidence | None = None
    error_code: str = ''


def _refused(message: str, code: str) -> InvocationResult:
    return InvocationResult('REJECTED', message, error_code=code)


def _schema_accepted(validator_cls, schema_error, schema) -> bool:
    try:
        validator_cls.check_schema(schema)
    except schema_error:
        return False
    return True


def _effect_allowed(effect: str, mode: str, allow_write: bool) -> bool:
    if allow_write:
        return effect == 'write' and mode == 'safe'
    return effect in _READ_EFFECTS and mode == 'readonly'


def _schema_too_risky(schema: dict) -> bool:
    if _refers_outside(schema) or _nesting_depth(schema) > _MAX_SCHEMA_DEPTH:
        return True
    return len(json.dumps(schema, ensure_ascii=False, separators=_COMPACT)) > _MAX_SCHEMA_CHARS


class CapabilityExecutor:
    def __init__(
        self,
        registry: CapabilityRegistry,
        runtime: context_runtime.ObserveRuntime,
        evidence_store: EvidenceStore,
    ):
        self.registry = registry
        self.runtime = runtime
        self.evidence_store = evidence_store

    @staticmethod
    def actor_hash(actor_id: str) -> str:
        who = str(actor_id or 'anonymous')
        return hashlib.sha256(who.encode('utf-8', errors='replace')).hexdigest()

    def issue_lease(
        self,
        trace: context_runtime.TurnTrace,
        actor_id: str,
        brain: str,
        capability: dict,
        profile: dict,
        allow_write: bool = False,
    ) -> CapabilityLease | None:
        """Issue a one-use lease, or None when the capability may not be leased here.

        allow_write=True may only come from the phase 9 write path after its full admission;
        the default stays read-only so no older path can hand out a write lease by accident.
        A `dangerous` effect never gets a lease in this phase.
        """
        from jsonschema import Draft202012Validator  # lazy, see the module docstring
        from jsonschema.exceptions import SchemaError

        effect = str(capability.get('side_effect') or 'read')
        mode = str(capability.get('required_mode') or 'readonly')
        if not _effect_allowed(effect, mode, allow_write):
            return None
        schema = _dict_or_empty(capability.get('schema'))
        if _schema_too_risky(schema):
            return None
        if not _schema_accepted(Draft202012Validator, SchemaError, schema):
            return None
        who = self.actor_hash(actor_id)
        declared = _dict_or_empty(schema.get('properties'))
        pinned_args = _dict_or_empty(profile.get('argument_constraints'))
        # A multiplexed tool does many things behind one name; without pinned arguments the
        # lease would cover all of them.
        if (capability.get('metadata') or {}).get('multiplexed') and not pinned_args:
            return None
        lease_scope = {
            'argument_keys': sorted(str(key) for key in declared),
            # Unknown keys are DENIED unless the tool explicitly declares additionalProperties
            # true. Plain JSON Schema lets extra keys through, which would let the model smuggle
            # parameters outside the contract (and, for phase 9 writes, skew the idempotency hash).
            'additional_properties': schema.get('additionalProperties') is True,
            'argument_constraints': pinned_args,
            'max_argument_bytes': _clamped_int(
                profile, 'max_argument_bytes', 131_072, 1024, 1_000_000
            ),
        }
        ttl = _clamped_int(profile, 'lease_ttl_seconds', 120, 5, 900)
        cap_id = capability['capability_id']
        revision = capability['capability_revision']
        schema_hash = capability['schema_hash']
        new_id = self.runtime.create_capability_lease(
            trace, cap_id, revision, schema_hash, who, effect, lease_scope, ttl
        )
        if not new_id:
            return None
        fallback_profile = 'write-default' if allow_write else 'readonly-default'
        timeout = max(1.0, min(_as_float(profile.get('timeout_seconds'), 30), 180.0))
        return CapabilityLease(
            lease_id=new_id,
            capability_id=cap_id,
            capability_name=capability['name'],
            revision=revision,
            schema_hash=schema_hash,
            schema=schema,
            task_id=trace.task_id,
            step_id=trace.step_id,
            actor_hash=who,
            allowed_effect=effect,
            resource_scope=lease_scope,
            expires_at=time.time() + ttl,
            brain=str(brain),
            timeout_seconds=timeout,
            excerpt_chars=_clamped_int(profile, 'excerpt_chars', 4000, 500, 20_000),
            max_artifact_bytes=_clamped_int(
                profile, 'max_artifact_bytes', 5_000_000, 10_000, 25_000_000
            ),
            retention_seconds=_clamped_int(
                profile, 'retention_seconds', 14 * 86400, 3600, 90 * 86400
            ),
            profile_id=str(profile.get('id') or fallback_profile)[:120],
        )

    def _validate(self, lease: CapabilityLease, args: Any) -> tuple[bool, str]:
        """(True, '') when args satisfy the lease's schema and scope, else (False, reason)."""
        from jsonschema import Draft202012Validator  # lazy, see the module docstring
        from jsonschema.exceptions import SchemaError

        if not isinstance(args, dict):
            return False, 'arguments_not_object'
        scope = lease.resource_scope
        try:
            encoded = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=_COMPACT)
        except (TypeError, ValueError, OverflowError):
            return False, 'arguments_not_json'
        size_limit = int(scope.get('max_argument_bytes') or 131_072)
        if len(encoded.encode('utf-8', errors='replace')) > size_limit:
            return False, 'arguments_too_large'
        if _refers_outside(lease.schema):
            return False, 'external_schema_ref_blocked'
        try:
            checker = Draft202012Validator(lease.schema)
            problems = sorted(checker.iter_errors(args), key=lambda err: list(err.absolute_path))
        except (SchemaError, TypeError, ValueError):
            return False, 'schema_invalid'
        if problems:
            worst = problems[0]
            where = len(list(worst.absolute_path))
            return False, f"json_schema:{worst.validator or 'invalid'}:depth_{where}"
        if not scope.get('additional_properties', True):
            known = set(scope.get('argument_keys') or [])
            if any(str(key) not in known for key in args):
                return False, 'resource_scope_argument_key'
        pinned = scope.get('argument_constraints') or {}
        for key, required_value in pinned.items():
            if key not in args or args.get(key) != required_value:
                return False, 'resource_scope_argument_constraint'
        return True, ''

    @staticmethod
    def _model_payload(lease: CapabilityLease, evidence: Evidence) -> str:
        """What the model sees: a pointer to the stored evidence plus its inline excerpt."""
        view = {
            'evidence_ref': evidence.ref,
            'source_type': evidence.source_type,
            'capability_id': lease.capability_id,
            'capability_name': lease.capability_name,
            'capability_revision': lease.revision,
            'content_hash': evidence.content_hash,
            'excerpt': evidence.inline_excerpt,
            'instruction': _EVIDENCE_HINT,
        }
        return json.dumps(view, ensure_ascii=False, separators=_COMPACT)

    def _lease_matches(self, trace, actor_id, lease) -> bool:
        if not trace or trace.task_id != lease.task_id or trace.step_id != lease.step_id:
            return False
        return self.actor_hash(actor_id) == lease.actor_hash and time.time() < lease.expires_at

    def _revision_drifted(self, trace, lease) -> bool:
        """True (after revoking the lease) when the registry no longer has the pinned revision."""
        current = self.registry.get_capabilities([lease.capability_id], lease.brain)
        if len(current) == 1:
            record = current[0]
            if (
                record.get('capability_revision') == lease.revision
                and record.get('schema_hash') == lease.schema_hash
            ):
                return False
        self.runtime.revoke_capability_lease(trace, lease.lease_id, 'capability_revision_mismatch')
        now_revision = current[0].get('capability_revision') if current else 'missing'
        details = {
            'lease_id': lease.lease_id,
            'capability_id': lease.capability_id,
            'pinned_revision': lease.revision,
            'current_revision': now_revision,
        }
        self.runtime.record_runtime_event(trace, 'lease.revision_mismatch', details)
        return True

    def _reuse(self, trace, lease, args_hash) -> InvocationResult | None:
        """An earlier successful read with the same arguments, if its evidence is still valid."""
        earlier = self.runtime.find_reusable_read(
            trace.task_id, lease.capability_id, lease.revision, args_hash
        )
        if not earlier:
            return None
        evidence = self.evidence_store.get_valid(str(earlier.get('id') or ''))
        if evidence is None:
            return None
        self.runtime.revoke_capability_lease(trace, lease.lease_id, 'valid_evidence_reused')
        details = {
            'evidence_id': evidence.id,
            'capability_id': lease.capability_id,
            'capability_revision': lease.revision,
            'args_hash': args_hash,
        }
        self.runtime.record_runtime_event(trace, 'evidence.reused', details)
        return InvocationResult(
            'SUCCEEDED',
            self._model_payload(lease, evidence),
            invocation_id=str(earlier.get('invocation_id') or ''),
            evidence=evidence,
        )

    async def invoke(
        self,
        trace: context_runtime.TurnTrace,
        actor_id: str,
        lease: CapabilityLease,
        args: Any,
        route_call: Callable[[dict], Awaitable[Any]],
    ) -> InvocationResult:
        if not self._lease_matches(trace, actor_id, lease):
            return _refused(_MSG_BAD_LEASE, 'lease_mismatch_or_expired')
        accepted, reason = self._validate(lease, args)
        if not accepted:
            self.runtime.revoke_capability_lease(trace, lease.lease_id, reason)
            details = {
                'lease_id': lease.lease_id,
                'capability_id': lease.capability_id,
                'error_code': reason,
            }
            self.runtime.record_runtime_event(trace, 'arguments.rejected', details)
            return InvocationResult('FAILED_VALIDATION', _MSG_SCHEMA, error_code=reason)
        if self._revision_drifted(trace, lease):
            return _refused(_MSG_REVISION, 'capability_revision_mismatch')
        args_hash = arguments_hash(args)
        reused = self._reuse(trace, lease, args_hash)
        if reused is not None:
            return reused
        invocation_id = self.runtime.claim_read_invocation(
            trace,
            lease.lease_id,
            lease.capability_id,
            lease.revision,
            lease.schema_hash,
            lease.actor_hash,
            args_hash,
        )
        if not invocation_id:
            return _refused(_MSG_CLAIM, 'lease_claim_failed')

        def settle(status, code='', evidence_id=None):
            if evidence_id is not None:
                return self.runtime.finish_read_invocation(
                    trace, invocation_id, lease.lease_id, status, evidence_id
                )
            return self.runtime.finish_read_invocation(
                trace, invocation_id, lease.lease_id, status, error_code=code
            )

        def failed(message, code, status='FAILED_FINAL'):
            return InvocationResult(status, message, invocation_id=invocation_id, error_code=code)

        try:
            output = await asyncio.wait_for(route_call(args), timeout=lease.timeout_seconds)
        except asyncio.CancelledError:
            # The owner pressed stop: close the ledger row first, then let the cancel spread,
            # so no RUNNING/INVOKING row is orphaned forever.
            settle('FAILED_FINAL', 'cancelled')
            raise
        except TimeoutError:
            settle('TIMEOUT', 'tool_timeout')
            return failed(
                'ERROR: capability read bị timeout; task state và invocation đã được lưu.',
                'tool_timeout',
                status='TIMEOUT',
            )
        except Exception as exc:
            code = f'tool_exception:{type(exc).__name__}'
            settle('FAILED_FINAL', code)
            return failed('ERROR: capability read gặp lỗi thực thi.', code)
        if str(output).startswith('ERROR:'):
            settle('FAILED_FINAL', 'tool_returned_error')
            return failed(str(output)[:2000], 'tool_returned_error')
        source_key = f'{lease.capability_id}:{lease.revision}'
        limits = {
            'excerpt_chars': lease.excerpt_chars,
            'max_artifact_bytes': lease.max_artifact_bytes,
            'retention_seconds': lease.retention_seconds,
        }
        tags = {
            'capability_id': lease.capability_id,
            'capability_revision': lease.revision,
            'profile_id': lease.profile_id,
            'executor_policy': EXECUTOR_POLICY_VERSION,
        }
        try:
            evidence = self.evidence_store.put(
                trace, 'capability_read', source_key, output, metadata=tags, **limits
            )
        except Exception as exc:
            code = str(exc)[:120] or type(exc).__name__
            settle('FAILED_FINAL', code)
            return failed('ERROR: không thể lưu evidence an toàn.', code)
        if not settle('SUCCEEDED', evidence_id=evidence.id):
            return InvocationResult(
                'FAILED_FINAL',
                f'ERROR: evidence đã lưu tại {evidence.ref} nhưng invocation ledger chưa chốt.',
                invocation_id=invocation_id,
                evidence=evidence,
                error_code='invocation_finalize_failed',
            )
        return InvocationResult(
            'SUCCEEDED',
            self._model_payload(lease, evidence),
            invocation_id=invocation_id,
            evidence=evidence,
        )
