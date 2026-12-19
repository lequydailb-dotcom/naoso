"""Write tools gated per capability group (adaptive runtime, phase 9).

Safety rests on three rules:

1. There is no global switch for write tools. The operator enables each group
   separately in `write_canary.capability_profiles`; an empty list blocks all.
2. Nothing writes without a human confirming. The first turn only drafts a
   proposal and records it as PREPARED; the second turn runs it once the user
   types the exact confirmation code back.
3. No blind retries. A timeout or an unclear failure becomes UNKNOWN, keeps the
   resource lock, and is settled only by a read-back or by the user.

Capabilities marked `dangerous` never take this path, whatever the settings.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

import capability_resolver
import context_compiler
import context_runtime
import fast_path_runtime
from capability_executor import (
    CapabilityExecutor,
    CapabilityLease,
    arguments_hash,
    idempotency_key,
    resource_lock_key,
)

WRITE_POLICY_VERSION = 'write-single-step-v1'
Discoverer = Callable[[str, str], Awaitable[tuple[list[dict], dict]]]

# Code letters skip look-alikes such as O/0, I/1, S/5 and B/8.
_CODE_SYMBOLS = 'ACDEFGHJKLMNPQRTUVWXY34679'
_CODE_LENGTH = 6

# Only "xac nhan <code>" counts as consent. Loose replies like "ok" or "u" are
# deliberately ignored: they prove nothing for an action that cannot be undone.
_CODE_PATTERN = re.compile(r'(?i)\bxac\s*nhan\s+([a-z0-9]{6})\b')
_ABORT_PATTERN = re.compile(r'(?i)\b(huy|huy bo|khong lam|dung lai|cancel|abort)\b')

# Profile keys matched with shell-style globs, paired with how to read the
# matching value off a capability record.
_PROFILE_GLOBS = (
    ('source_type', lambda cap: cap.get('source_type')),
    ('source_id_pattern', lambda cap: (cap.get('metadata') or {}).get('source_id')),
    ('name_pattern', lambda cap: cap.get('name')),
    ('capability_id_pattern', lambda cap: cap.get('capability_id')),
)


def _as_int(raw: Any, fallback: int = 0) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return int(fallback)


def _as_float(raw: Any, fallback: float = 0.0) -> float:
    try:
        number = float(raw)
    except (TypeError, ValueError, OverflowError):
        return float(fallback)
    return number if math.isfinite(number) else float(fallback)


def _clamp(number, low, high):
    return min(max(number, low), high)


def _fold(text: str) -> str:
    """Lowercase, strip Vietnamese diacritics and collapse whitespace."""
    plain = str(text or '').replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFKD', plain.casefold())
    kept = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ' '.join(kept.split())


def confirmation_code(task_id: str, args_hash: str, salt: str) -> str:
    """Derive the 6-character code from the write intent itself.

    Being deterministic, the same intent yields the same code after a restart.
    """
    seed = '|'.join((salt, task_id, args_hash)).encode('utf-8', errors='replace')
    head = hashlib.sha256(seed).digest()[:_CODE_LENGTH]
    width = len(_CODE_SYMBOLS)
    return ''.join(_CODE_SYMBOLS[byte % width] for byte in head)


def parse_confirmation(message: str) -> tuple[str, str]:
    """Classify a reply as `("confirm", code)`, `("cancel", "")` or `("", "")`."""
    folded = _fold(message)
    found = _CODE_PATTERN.search(folded)
    if found is not None:
        return 'confirm', found.group(1).upper()
    return ('cancel', '') if _ABORT_PATTERN.search(folded) else ('', '')


def _dict_or_empty(value) -> dict:
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class WritePolicy:
    mode: str
    allocation_basis_points: int
    salt: str
    channels: tuple[str, ...]
    provider_kinds: tuple[str, ...]
    registry_max_age_seconds: int
    min_resolver_score: float
    estimator_safety_factor: float
    confirmation_ttl_seconds: int
    capability_profiles: tuple[dict, ...]
    quota_policy: fast_path_runtime.CanaryPolicy
    version: str

    @classmethod
    def from_settings(cls, settings: dict) -> 'WritePolicy':
        runtime_cfg = _dict_or_empty((settings or {}).get('context_runtime') or {})
        cfg = _dict_or_empty(runtime_cfg.get('write_canary'))
        mode = cfg.get('mode', runtime_cfg.get('mode', 'off'))
        # Quota profiles fall back to the read canary's list when not given here.
        own_quota = cfg.get('quota_profiles')
        if not own_quota:
            own_quota = (runtime_cfg.get('canary') or {}).get('quota_profiles') or []
        canary_cfg = dict(cfg)
        canary_cfg['quota_profiles'] = own_quota
        quota = fast_path_runtime.CanaryPolicy.from_settings(
            {'context_runtime': {'mode': mode, 'canary': canary_cfg}}
        )
        enabled_groups = []
        for entry in cfg.get('capability_profiles') or []:
            if isinstance(entry, dict) and str(entry.get('id') or '').strip():
                enabled_groups.append(dict(entry))
        return cls(
            mode=str(mode).lower(),
            allocation_basis_points=_clamp(
                _as_int(cfg.get('allocation_basis_points'), 0), 0, 10_000
            ),
            salt=str(cfg.get('salt') or WRITE_POLICY_VERSION),
            channels=tuple(map(str, cfg.get('channels') or ['dashboard'])),
            provider_kinds=tuple(map(str, cfg.get('provider_kinds') or ['api'])),
            registry_max_age_seconds=max(_as_int(cfg.get('registry_max_age_seconds'), 900), 1),
            min_resolver_score=_clamp(_as_float(cfg.get('min_resolver_score'), 0.55), 0.0, 1.0),
            estimator_safety_factor=_clamp(
                _as_float(cfg.get('estimator_safety_factor'), 1.35), 1.0, 3.0
            ),
            confirmation_ttl_seconds=_clamp(
                _as_int(cfg.get('confirmation_ttl_seconds'), 900), 60, 86_400
            ),
            capability_profiles=tuple(enabled_groups),
            quota_policy=quota,
            version=str(cfg.get('policy_version') or WRITE_POLICY_VERSION)[:120],
        )

    def profile_for(self, capability: dict) -> Optional[dict]:
        """Pick the enabled group covering this capability; None means no write."""
        observed = {key: str(read(capability) or '') for key, read in _PROFILE_GLOBS}

        def covers(group: dict) -> bool:
            return all(
                fnmatch.fnmatchcase(observed[key], str(group.get(key) or '*'))
                for key, _ in _PROFILE_GLOBS
            )

        def specificity(group: dict):
            # Highest priority first, then the longest (most specific) patterns.
            return (
                -_as_int(group.get('priority'), 0),
                -len(str(group.get('capability_id_pattern') or '')),
                -len(str(group.get('name_pattern') or '')),
                str(group.get('id') or ''),
            )

        candidates = [group for group in self.capability_profiles if covers(group)]
        if not candidates:
            return None
        return dict(min(candidates, key=specificity))


@dataclass(frozen=True)
class WritePlan:
    # action is one of: not_applicable, legacy, reject, propose, execute
    action: str
    reason: str
    execution_path: str = 'unassigned'
    bucket: Optional[int] = None
    messages: tuple[dict, ...] = ()
    tool_spec: Optional[dict] = None
    lease: Optional[CapabilityLease] = None
    route_call: Optional[Callable[[dict], Awaitable[Any]]] = None
    compile_request: Optional[context_compiler.CompileRequest] = None
    reservation_id: str = ''
    estimated_input_tokens: int = 0
    reserved_input_tokens: int = 0
    reserved_output_tokens: int = 0
    policy_version: str = WRITE_POLICY_VERSION
    rejection_message: str = ''
    profile: Optional[dict] = None
    logical_action_id: str = ''
    # Filled only for the confirmation turn.
    invocation: Optional[dict] = None
    confirmation_code: str = ''


def _error_name(exc: BaseException) -> str:
    return type(exc).__name__


class WritePathCanary:
    def __init__(
        self,
        registry,
        resolver,
        compiler,
        runtime,
        executor: CapabilityExecutor,
        settings_reader: Callable[[], dict],
        discoverer: Discoverer,
    ):
        self.registry = registry
        self.resolver = resolver
        self.compiler = compiler
        self.runtime = runtime
        self.executor = executor
        self.settings_reader = settings_reader
        self.discoverer = discoverer

    # Plan builders ---------------------------------------------------------

    @staticmethod
    def _plan(
        action: str,
        why: str,
        rules: WritePolicy,
        bucket: Optional[int] = None,
        path: str = 'unassigned',
        rejection: str = '',
        **extra,
    ) -> WritePlan:
        return WritePlan(
            action,
            why,
            path,
            bucket=bucket,
            policy_version=rules.version,
            rejection_message=rejection,
            **extra,
        )

    def _pinned_path(self, trace, wanted: str, bucket, rules: WritePolicy, why: str) -> str:
        if not trace:
            return wanted
        return self.runtime.pin_execution_path(trace, wanted, bucket, rules.version, why)

    def _legacy(self, trace, rules, bucket, why) -> WritePlan:
        path = self._pinned_path(trace, 'legacy', bucket, rules, why)
        return self._plan('legacy', why, rules, bucket, path)

    def _reject(self, trace, rules, bucket, why, notice) -> WritePlan:
        path = self._pinned_path(trace, 'write', bucket, rules, why)
        return self._plan('reject', why, rules, bucket, path, notice)

    def policy(self) -> WritePolicy:
        try:
            current = self.settings_reader() or {}
            return WritePolicy.from_settings(current)
        except Exception:
            return WritePolicy.from_settings({})

    # Discovery and resolution ----------------------------------------------

    async def _refresh_full(self, trace, brain: str, why: str) -> bool:
        try:
            tools, route = await self.discoverer('refresh_full', brain)
            outcome = await asyncio.to_thread(self.registry.refresh_tools, brain, tools, route)
            latest = str(outcome.get('revision') or self.registry.revision(brain))
            if latest == trace.registry_revision:
                return True
            return self.runtime.rebase_registry_revision(trace, latest, why)
        except Exception as err:
            self.runtime.record_runtime_event(
                trace, 'write.discovery_failed', {'mode': 'full', 'error_type': _error_name(err)}
            )
            return False

    def _resolve_one_write(
        self, trace, objective: str, brain: str, channel: str, rules: WritePolicy
    ) -> tuple[dict | None, dict, str]:
        """Return exactly one write capability; any ambiguity stops instead of guessing."""
        actor = capability_resolver.ActorPolicy(
            mode='safe', channel=channel, allowed_effects=frozenset({'write'})
        )
        resolution = self.resolver.resolve(objective, brain, actor)
        picked = resolution.get('selected') or []
        self.runtime.record_runtime_event(
            trace,
            'resolver.write',
            {
                'policy_version': resolution.get('policy_version') or '',
                'registry_revision': resolution.get('registry_revision') or '',
                'candidate_count': resolution.get('candidate_count', 0),
                'selected_count': len(picked),
                'miss_class': resolution.get('miss_class') or '',
            },
        )
        problem = ''
        if not picked:
            problem = 'no_write_capability'
        elif len(picked) > 1:
            problem = 'write_capability_ambiguous'
        elif resolution.get('miss_class'):
            problem = 'higher_ranked_capability_blocked'
        elif float(picked[0].get('score') or 0) < rules.min_resolver_score:
            problem = 'resolver_score_too_low'
        if problem:
            return None, resolution, problem

        found = self.registry.get_capabilities([picked[0]['capability_id']], brain)
        if len(found) != 1:
            return None, resolution, 'registry_record_missing'
        record = found[0]
        is_safe_write = (
            record.get('side_effect') == 'write' and record.get('required_mode') == 'safe'
        )
        if not is_safe_write:
            return None, resolution, 'capability_not_write_safe'
        return record, resolution, ''

    def _registry_is_stale(self, brain: str, trace, rules: WritePolicy) -> bool:
        status = self.registry.inventory_status(brain)
        age = status.get('age_seconds')
        return (
            not status.get('ready')
            or age is None
            or age > rules.registry_max_age_seconds
            or status.get('revision') != trace.registry_revision
        )

    # Turn one: draft the proposal ------------------------------------------

    async def prepare(
        self,
        trace: context_runtime.TurnTrace | None,
        objective: str,
        brain: str,
        channel: str,
        provider: str,
        model: str,
        provider_kind: str,
        actor_id: str,
        has_attachments: bool = False,
    ) -> WritePlan:
        """Run every admission check before any model call; nothing here invokes a tool."""
        active = self.policy()
        if not trace:
            return self._plan('not_applicable', 'trace_unavailable', active)
        bucket = fast_path_runtime.stable_bucket(trace.session_id, active.salt)

        def skip(reason: str) -> WritePlan:
            return self._plan('not_applicable', reason, active, bucket)

        def fallback(reason: str) -> WritePlan:
            return self._legacy(trace, active, bucket, reason)

        if active.mode not in ('canary', 'on'):
            return skip('mode_not_canary')
        if bucket >= active.allocation_basis_points:
            return skip('outside_allocation')
        if not active.capability_profiles:
            return skip('no_write_group_enabled')
        if channel not in active.channels or provider_kind not in active.provider_kinds:
            return skip('route_not_allowed')
        if has_attachments:
            return fallback('attachment_present')
        quota_rule = active.quota_policy.quota_rule(provider, model)
        if quota_rule is None:
            return fallback('hard_quota_unknown')
        if not self.executor.evidence_store.ready():
            return fallback('evidence_store_unavailable')

        if self._registry_is_stale(brain, trace, active):
            refreshed = await self._refresh_full(trace, brain, 'write_preflight_refresh')
            if not refreshed:
                return fallback('registry_refresh_failed')

        capability, resolution, problem = await asyncio.to_thread(
            self._resolve_one_write, trace, objective, brain, channel, active
        )
        if problem == 'no_write_capability':
            return skip(problem)
        if problem:
            return fallback(problem)
        group = active.profile_for(capability)
        if group is None:
            return fallback('capability_not_allowlisted')
        # A tool with no read-back must either stay on legacy or be explicitly
        # accepted by the operator as one that may end in UNKNOWN.
        if not (group.get('reconcile_capability_id') or group.get('allow_unreconcilable')):
            return fallback('capability_cannot_reconcile')

        tool_name = capability['name']
        try:
            live_tools, live_routes = await self.discoverer('write', brain)
            live_tool = None
            for item in live_tools:
                if str(item.get('fn') or item.get('name') or '') == tool_name:
                    live_tool = item
            route_entry = live_routes.get(tool_name)
        except Exception as err:
            self.runtime.record_runtime_event(
                trace, 'write.discovery_failed', {'mode': 'write', 'error_type': _error_name(err)}
            )
            return fallback('write_discovery_failed')
        schema_now = self.registry.schema_hash((live_tool or {}).get('schema') or {})
        if not live_tool or not route_entry or schema_now != capability.get('schema_hash'):
            # The schema moved between resolving and invoking; never write with the old one.
            return fallback('schema_revision_mismatch')
        route_ok = (
            str(route_entry.get('effect') or '') == 'write'
            and str(route_entry.get('required_mode') or '') == 'safe'
            and callable(route_entry.get('call'))
        )
        if not route_ok:
            return fallback('write_route_invalid')

        compile_req = context_compiler.CompileRequest(
            task_id=trace.task_id,
            step_id=trace.step_id,
            objective=objective,
            brain=brain,
            channel=channel,
            provider=provider,
            model=model,
            model_kind=provider_kind,
            rolling_tpm_remaining=quota_rule.rolling_tpm,
            hard_max_input_tokens=quota_rule.hard_max_input_tokens,
            reserved_output_tokens=quota_rule.reserved_output_tokens,
            execution_mode='canary',
        )
        compilation = self.compiler.compile_canary(compile_req, resolution)
        summary = compilation.trace_report
        compiled_ok = (
            compilation.status == 'compiled'
            and compilation.capsule is not None
            and summary.get('selected_count') == 1
            and summary.get('preflight_decision') == 'would_allow'
        )
        if not compiled_ok:
            return self._reject(
                trace,
                active,
                bucket,
                'write_compile_rejected',
                'Yêu cầu vượt context budget đã xác minh cho vòng lập tham số. '
                'Naota chưa gửi model call và chưa gọi tool.',
            )
        input_estimate = max(_as_int(summary.get('estimated_input_tokens'), 1), 1)
        if input_estimate > quota_rule.hard_max_input_tokens:
            return self._reject(
                trace,
                active,
                bucket,
                'hard_input_limit',
                'Yêu cầu vượt hard context limit. Naota chưa gửi model call nào.',
            )
        input_reserve = int(math.ceil(input_estimate * active.estimator_safety_factor))
        pinned = self.runtime.pin_execution_path(
            trace, 'write', bucket, active.version, 'write_admission_candidate'
        )
        if pinned != 'write':
            return self._plan('legacy', 'task_already_pinned', active, bucket, pinned)
        quota = self.runtime.admit_quota(
            trace,
            provider,
            model,
            input_reserve,
            quota_rule.reserved_output_tokens,
            quota_rule.rolling_tpm,
            quota_rule.window_seconds,
        )
        if not quota.allowed:
            return self._plan(
                'reject',
                quota.reason,
                active,
                bucket,
                'write',
                'Model hiện tại không còn đủ ngân sách token. Naota chưa gửi request nào.',
            )
        granted = self.executor.issue_lease(
            trace, actor_id, brain, capability, group, allow_write=True
        )
        if granted is None:
            self.runtime.release_quota(trace, quota.reservation_id, 'lease_issue_failed')
            return self._plan(
                'reject',
                'lease_issue_failed',
                active,
                bucket,
                'write',
                'Capability không đạt policy lease write. Naota chưa gọi model hoặc tool.',
            )
        payload = compilation.capsule.rendered_request
        first_tool = (payload.get('tools') or [None])[0]
        action_digest = hashlib.sha256(_fold(objective).encode('utf-8', errors='replace'))
        return WritePlan(
            'propose',
            'admitted',
            'write',
            bucket=bucket,
            messages=tuple(payload.get('messages') or []),
            tool_spec=first_tool,
            lease=granted,
            route_call=route_entry['call'],
            compile_request=compile_req,
            reservation_id=quota.reservation_id,
            estimated_input_tokens=input_estimate,
            reserved_input_tokens=input_reserve,
            reserved_output_tokens=quota_rule.reserved_output_tokens,
            policy_version=active.version,
            profile=dict(group),
            logical_action_id=action_digest.hexdigest()[:32],
        )

    def register_proposal(self, trace, plan: WritePlan, args: dict, session_id: str) -> dict:
        """Store the write intent as PREPARED before asking the user.

        Three guards against double execution are laid down here: the
        idempotency key, the resource lock and the confirmation code.
        """
        active = self.policy()
        grant = plan.lease
        lock_fields = tuple(
            str(f) for f in ((plan.profile or {}).get('resource_lock_fields') or [])
        )
        digest = arguments_hash(args)
        code = confirmation_code(trace.task_id, digest, active.salt)
        recorded = self.runtime.prepare_write_invocation(
            trace,
            grant.lease_id,
            grant.capability_id,
            grant.revision,
            grant.actor_hash,
            digest,
            idempotency_key(
                trace.task_id, plan.logical_action_id, grant.capability_id, grant.revision, args
            ),
            resource_lock_key(grant.capability_id, args, lock_fields),
            code,
            session_id,
            ttl_seconds=active.confirmation_ttl_seconds,
        )
        recorded['confirmation_code'] = code
        recorded['args_hash'] = digest
        return recorded

    # Turn two: the user confirmed -------------------------------------------

    def pending_for(self, session_id: str, message: str) -> WritePlan:
        """Match the user's reply to a waiting write intent, strictly by code."""
        active = self.policy()
        verdict, code = parse_confirmation(message)
        if verdict == 'cancel':
            return self._plan('not_applicable', 'cancel_without_code', active)
        if verdict != 'confirm':
            return self._plan('not_applicable', 'no_confirmation_token', active)
        waiting = self.runtime.find_pending_write(session_id, code)
        if not waiting:
            return self._plan('not_applicable', 'no_pending_write', active)
        return self._plan(
            'execute',
            'confirmed',
            active,
            path='write',
            invocation=waiting,
            confirmation_code=code,
        )

    async def execute_confirmed(
        self,
        trace,
        invocation: dict,
        route_call: Callable[[dict], Awaitable[Any]],
        args: dict,
        timeout_seconds: float,
        actor_hash: str,
    ) -> dict:
        """Run the write exactly once; a timeout or exception ends in UNKNOWN, never a retry."""
        call_id = str(invocation.get('id') or '')
        lease_id = str(invocation.get('lease_id') or '')

        def close(status: str, **fields) -> None:
            self.runtime.finish_write_invocation(trace, call_id, lease_id, status, **fields)

        if arguments_hash(args) != str(invocation.get('args_hash') or ''):
            # The arguments changed after approval, so the user approved something else.
            close('FAILED_VALIDATION', error_code='args_changed_after_confirmation')
            return {'status': 'FAILED_VALIDATION', 'error_code': 'args_changed_after_confirmation'}
        if not self.runtime.start_write_invocation(trace, call_id, actor_hash):
            return {'status': 'REJECTED', 'error_code': 'not_prepared_or_actor_mismatch'}

        limit = max(float(timeout_seconds or 30), 1.0)
        try:
            output = await asyncio.wait_for(route_call(args), timeout=limit)
        except (TimeoutError, asyncio.TimeoutError):
            close('UNKNOWN', error_code='write_timeout')
            return {'status': 'UNKNOWN', 'error_code': 'write_timeout', 'invocation_id': call_id}
        except asyncio.CancelledError:
            close('UNKNOWN', error_code='cancelled_in_flight')
            raise
        except Exception as err:
            # A client-side exception does not prove the server skipped the action.
            code = 'write_exception:' + _error_name(err)
            close('UNKNOWN', error_code=code)
            return {'status': 'UNKNOWN', 'error_code': code, 'invocation_id': call_id}

        text = str(output)
        if text.startswith('ERROR:'):
            # An explicit tool error is proof that nothing happened.
            close('FAILED_FINAL', error_code='tool_returned_error')
            return {
                'status': 'FAILED_FINAL',
                'error_code': 'tool_returned_error',
                'invocation_id': call_id,
                'result': text[:2000],
            }

        cap_id = invocation.get('capability_id')
        cap_rev = invocation.get('capability_revision')
        try:
            stored = self.executor.evidence_store.put(
                trace,
                'capability_write',
                f'{cap_id}:{cap_rev}',
                output,
                metadata={
                    'capability_id': cap_id,
                    'capability_revision': cap_rev,
                    'invocation_id': call_id,
                    'effect': 'write',
                },
            )
        except Exception as err:
            # The write already happened; only the evidence is lost. Treat it as
            # done so nothing runs it a second time.
            code = 'evidence_store_failed:' + _error_name(err)
            close('SUCCEEDED', error_code=code)
            return {'status': 'SUCCEEDED', 'invocation_id': call_id, 'error_code': code}
        close(
            'SUCCEEDED',
            evidence_id=stored.id,
            provider_request_id=str(cap_id or '')[:200],
        )
        return {'status': 'SUCCEEDED', 'invocation_id': call_id, 'evidence': stored}

    async def reconcile_unknown(self, trace, invocation: dict, brain: str, profile: dict) -> dict:
        """Settle an UNKNOWN write with a read, never by running the write again."""
        reader_id = str(profile.get('reconcile_capability_id') or '')
        call_id = str(invocation.get('id') or '')
        if not reader_id:
            return {'status': 'UNKNOWN', 'reason': 'no_reconcile_capability'}
        readers = self.registry.get_capabilities([reader_id], brain)
        if len(readers) != 1 or readers[0].get('side_effect') not in ('none', 'read'):
            return {'status': 'UNKNOWN', 'reason': 'reconcile_capability_unavailable'}
        try:
            _unused, routes = await self.discoverer('readonly', brain)
            reader_route = routes.get(readers[0]['name'])
            if not reader_route or not callable(reader_route.get('call')):
                return {'status': 'UNKNOWN', 'reason': 'reconcile_route_unavailable'}
            query = dict(profile.get('reconcile_arguments') or {})
            limit = max(_as_float(profile.get('timeout_seconds'), 30), 1.0)
            observed = await asyncio.wait_for(reader_route['call'](query), timeout=limit)
        except Exception as err:
            self.runtime.record_runtime_event(
                trace,
                'write.reconcile_failed',
                {'invocation_id': call_id, 'error_type': _error_name(err)},
            )
            return {'status': 'UNKNOWN', 'reason': 'reconcile_call_failed'}
        success_marker = str(profile.get('reconcile_success_marker') or '')
        if not success_marker:
            return {'status': 'UNKNOWN', 'reason': 'no_reconcile_marker'}
        landed = success_marker in str(observed)
        self.runtime.resolve_unknown_write(trace, call_id, landed)
        return {
            'status': 'SUCCEEDED' if landed else 'FAILED_FINAL',
            'reason': 'reconciled',
            'landed': landed,
        }
