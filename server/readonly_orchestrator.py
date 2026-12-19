"""Read-only task runner that plans in several rounds (Adaptive Runtime phase 7).

How a task flows:
- the planner model only sees short capability summaries; the full JSON Schema of a tool is
  shown only when the arguments for that single step are being written;
- the task state is stored encrypted after every transition, so a crashed task can resume;
- independent reads run side by side, following the dependency graph the planner returned;
- on resume, reads that already produced evidence are recognised and not repeated.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import math
import re
import time
import unicodedata
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

import capability_resolver
import context_compiler
import context_runtime
import lang as lang_mod
import lang_registry
import lexicon
import engine
import fast_path_runtime
import secrets_store
from capability_executor import CapabilityExecutor


ORCHESTRATOR_POLICY_VERSION = 'readonly-orchestrator-v1'
STATE_SCHEMA_VERSION = 1
Discoverer = Callable[[str, str], Awaitable[tuple[list[dict], dict]]]
Emitter = Callable[[str, dict], Awaitable[None]]
FinalGenerator = Callable[[str, str, str, list[dict], str], AsyncIterator[dict]]

_READ_EFFECTS = ('none', 'read')
_MANIFEST_FIELDS = ('capability_id', 'name', 'summary', 'capability_revision', 'score')
_STEP_ID_SHAPE = re.compile(r'[a-zA-Z0-9_-]{1,40}')
_ZERO_DIGEST = '0' * 64
_NO_EVIDENCE_TEXT = 'Naota chưa thu được evidence read-only hợp lệ để trả lời an toàn.'
_PLANNER_TOO_BIG = 'Planner capsule vượt budget đã xác minh. Naota chưa gọi model hoặc tool.'


def _int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        number = int(default)
    return number


def _float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        number = math.nan
    return number if math.isfinite(number) else float(default)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest()


def _hash(data: Any) -> str:
    return _sha256_text(_canonical_json(data))


def _rule_hash(rule: dict) -> str:
    """Fingerprint of every field of a quota rule (an unchanged `id` proves nothing)."""
    return _hash(rule)


_D_STROKE = str.maketrans({'đ': 'd'})


def _norm(value: str) -> str:
    # NFKD leaves "đ" whole, so it is mapped by hand; otherwise ASCII deny patterns would
    # never match Vietnamese text that carries the letter.
    folded = str(value or '').casefold().translate(_D_STROKE)
    decomposed = unicodedata.normalize('NFKD', folded)
    bare = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ' '.join(bare.split())


def _cong_chi_doc(normalized: str, raw: str, lang: str = '') -> str:
    """Return why the request must take the full path, or "" when it may stay read-only.

    This gate widens what runs without a human, so it errs the safe way, like
    `fast_path_runtime.FastIntentClassifier`: when the language is unknown every word list
    on the shelf is tried, and "nothing matched" is never read as permission by accident.
    """
    code = lang_registry.chuan_hoa(lang) or lang_mod.detect(raw)[0]
    chosen = lexicon.get(code)
    word_lists = [chosen] if chosen is not None else [lexicon.get(c) for c in lexicon.ma_list()]
    for words in word_lists:
        if words is None:
            continue
        if words.STATE_REF.search(normalized):
            return 'conversation_state_required'
        if words.WRITE_INTENT.search(normalized):
            return 'write_intent'
    return ''


def _bounded_int(source: dict, key: str, default: int, low: int, high: int) -> int:
    return max(low, min(_int(source.get(key), default), high))


def _bounded_float(source: dict, key: str, default: float, low: float, high: float) -> float:
    return max(low, min(_float(source.get(key), default), high))


def _glob_ok(value: Any, pattern: Any) -> bool:
    return fnmatch.fnmatchcase(str(value or ''), str(pattern or '*'))


def _usd_cost(rule: dict, input_tokens: int, output_tokens: int) -> float:
    spent_in = max(0, int(input_tokens)) * float(rule['input_cost_per_million'])
    spent_out = max(0, int(output_tokens)) * float(rule['output_cost_per_million'])
    return (spent_in + spent_out) / 1_000_000.0


def _manifest(candidates) -> list[dict]:
    return [{field: item.get(field) for field in _MANIFEST_FIELDS} for item in candidates]


def _estimated_input(compiled) -> int:
    return int(compiled.trace_report.get('estimated_input_tokens') or 0)


def _single_schema_ok(compiled) -> bool:
    return (
        compiled.status == 'compiled'
        and compiled.capsule is not None
        and compiled.trace_report.get('selected_count') == 1
    )


def _only_capability(capability_id: str) -> dict:
    return {'selected': [{'capability_id': capability_id}], 'miss_class': ''}


def _evidence_refs(state: dict) -> tuple[str, ...]:
    return tuple(entry['evidence_ref'] for entry in state.get('evidence') or [])


def _distinct_evidence(state: dict) -> int:
    return len({entry['content_hash'] for entry in state['evidence']})


@dataclass(frozen=True)
class OrchestratorPolicy:
    mode: str
    allocation_basis_points: int
    salt: str
    channels: tuple[str, ...]
    provider_kinds: tuple[str, ...]
    registry_max_age_seconds: int
    min_resolver_score: float
    estimator_safety_factor: float
    max_candidate_manifests: int
    max_cycles: int
    max_total_steps: int
    max_parallel: int
    max_model_rounds: int
    max_evidence: int
    max_task_input_tokens: int
    max_task_output_tokens: int
    max_cost_usd: float
    max_deadline_extensions: int
    deadline_seconds: int
    planner_output_tokens: int
    argument_output_tokens: int
    min_information_gain: float
    per_evidence_excerpt_chars: int
    failure_repeat_limit: int
    capability_profiles: tuple[dict, ...]
    quota_profiles: tuple[dict, ...]
    version: str

    @classmethod
    def from_settings(cls, settings: dict) -> 'OrchestratorPolicy':
        runtime_cfg = (settings or {}).get('context_runtime') or {}
        cfg = runtime_cfg.get('orchestrator_canary')
        if not isinstance(cfg, dict):
            cfg = {}
        # Quota profiles fall back to the ones the single-step canary already declared.
        canary_cfg = runtime_cfg.get('canary') or {}
        quota_source = cfg.get('quota_profiles') or (canary_cfg.get('quota_profiles') or [])
        usable_profiles = [
            dict(entry)
            for entry in (cfg.get('capability_profiles') or [])
            if isinstance(entry, dict) and str(entry.get('id') or '').strip()
        ]

        def n(key, default, low, high):
            return _bounded_int(cfg, key, default, low, high)

        def f(key, default, low, high):
            return _bounded_float(cfg, key, default, low, high)

        return cls(
            mode=str(cfg.get('mode', runtime_cfg.get('mode', 'off'))).lower(),
            allocation_basis_points=n('allocation_basis_points', 0, 0, 10_000),
            salt=str(cfg.get('salt') or ORCHESTRATOR_POLICY_VERSION),
            channels=tuple(str(c) for c in (cfg.get('channels') or ['dashboard'])),
            provider_kinds=tuple(str(k) for k in (cfg.get('provider_kinds') or ['api'])),
            registry_max_age_seconds=n('registry_max_age_seconds', 900, 1, 86_400),
            min_resolver_score=f('min_resolver_score', 0.32, 0.0, 1.0),
            estimator_safety_factor=f('estimator_safety_factor', 1.35, 1.0, 3.0),
            max_candidate_manifests=n('max_candidate_manifests', 8, 2, 16),
            max_cycles=n('max_cycles', 2, 1, 4),
            max_total_steps=n('max_total_steps', 6, 2, 12),
            max_parallel=n('max_parallel', 3, 1, 6),
            max_model_rounds=n('max_model_rounds', 10, 4, 24),
            max_evidence=n('max_evidence', 8, 2, 16),
            max_task_input_tokens=n('max_task_input_tokens', 20_000, 1000, 500_000),
            max_task_output_tokens=n('max_task_output_tokens', 6_000, 500, 100_000),
            max_cost_usd=f('max_cost_usd', 0.05, 0.0, 1000.0),
            max_deadline_extensions=n('max_deadline_extensions', 2, 0, 10),
            deadline_seconds=n('deadline_seconds', 90, 10, 900),
            planner_output_tokens=n('planner_output_tokens', 600, 100, 4000),
            argument_output_tokens=n('argument_output_tokens', 500, 100, 4000),
            min_information_gain=f('min_information_gain', 0.20, 0.0, 1.0),
            per_evidence_excerpt_chars=n('per_evidence_excerpt_chars', 2500, 300, 10_000),
            failure_repeat_limit=n('failure_repeat_limit', 2, 1, 5),
            capability_profiles=tuple(usable_profiles),
            quota_profiles=tuple(dict(q) for q in quota_source if isinstance(q, dict)),
            version=str(cfg.get('policy_version') or ORCHESTRATOR_POLICY_VERSION)[:120],
        )

    def capability_profile(self, capability: dict) -> Optional[dict]:
        """Most specific profile allowing this capability, or None when none covers it."""
        fitting = [
            profile
            for profile in self.capability_profiles
            if _glob_ok(capability.get('source_type'), profile.get('source_type'))
            and _glob_ok(capability.get('name'), profile.get('name_pattern'))
            and _glob_ok(capability.get('capability_id'), profile.get('capability_id_pattern'))
        ]
        if not fitting:
            return None

        def specificity(profile: dict):
            return (
                -_int(profile.get('priority'), 0),
                -len(str(profile.get('capability_id_pattern') or '')),
                -len(str(profile.get('name_pattern') or '')),
                str(profile.get('id') or ''),
            )

        return dict(min(fitting, key=specificity))

    def quota_rule(self, provider: str, model: str) -> Optional[dict]:
        """Best complete quota rule for this provider/model; incomplete rules are skipped."""
        wanted_provider = str(provider or '').lower()
        model_name = str(model or '')
        usable = []
        for position, entry in enumerate(self.quota_profiles):
            if str(entry.get('provider') or '').lower() != wanted_provider:
                continue
            pattern = str(entry.get('model_pattern') or entry.get('model') or '')
            if not pattern or not fnmatch.fnmatchcase(model_name, pattern):
                continue
            output_reserve = max(1, _int(entry.get('reserved_output_tokens'), 0))
            input_ceiling = _int(entry.get('max_input_tokens'), 0)
            context_window = _int(entry.get('context_window'), 0)
            if input_ceiling <= 0 and context_window > output_reserve:
                input_ceiling = context_window - output_reserve
            tpm = _int(entry.get('rolling_tpm'), 0)
            price_in = _float(entry.get('input_cost_per_million'), -1)
            price_out = _float(entry.get('output_cost_per_million'), -1)
            if min(tpm, input_ceiling) <= 0 or min(price_in, price_out) < 0:
                continue
            rule = dict(entry)
            rule.update(
                _index=position,
                rolling_tpm=tpm,
                hard_max_input_tokens=input_ceiling,
                reserved_output_tokens=output_reserve,
                window_seconds=_bounded_int(entry, 'window_seconds', 60, 1, 3600),
                input_cost_per_million=price_in,
                output_cost_per_million=price_out,
                id=str(entry.get('id') or f'orchestrator-quota-{position + 1}')[:120],
            )
            usable.append(rule)
        if not usable:
            return None
        return min(
            usable,
            key=lambda rule: (
                -_int(rule.get('priority'), 0),
                -len(str(rule.get('model_pattern') or rule.get('model') or '')),
                str(rule.get('id') or ''),
            ),
        )


@dataclass(frozen=True)
class OrchestratorAdmission:
    action: str
    reason: str
    execution_path: str = 'unassigned'
    bucket: Optional[int] = None
    trace: context_runtime.TurnTrace | None = None
    objective: str = ''
    brain: str = ''
    channel: str = 'dashboard'
    provider: str = ''
    model: str = ''
    actor_id: str = ''
    policy: OrchestratorPolicy | None = None
    quota_rule: dict | None = None
    candidates: tuple[dict, ...] = ()
    profiles: dict | None = None
    routes: dict | None = None
    compile_request: context_compiler.CompileRequest | None = None
    estimated_input_tokens: int = 0
    reserved_output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    rejection_message: str = ''


@dataclass(frozen=True)
class OrchestratorResult:
    text: str
    model: str
    status: str
    task_id: str
    stop_reason: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    evidence_refs: tuple[str, ...]
    model_rounds: int = 0


def _decision(action, reason, policy, trace=None, bucket=None, path='unassigned', rejection=''):
    return OrchestratorAdmission(
        action=action,
        reason=reason,
        execution_path=path,
        bucket=bucket,
        trace=trace,
        policy=policy,
        rejection_message=rejection,
    )


@dataclass
class _Job:
    """Everything one run of a task carries around, so helpers take a single argument."""

    plan: OrchestratorAdmission
    state: dict
    trace: Any
    api_key: str
    reasoning: str
    emitter: Emitter | None
    final_generator: FinalGenerator | None = None

    @property
    def budget(self) -> dict:
        return self.state['budget']

    @property
    def policy(self) -> OrchestratorPolicy:
        return self.plan.policy

    def result(self, text: str, status: str, why: str) -> OrchestratorResult:
        spent = self.budget
        return OrchestratorResult(
            text=text,
            model=self.plan.model,
            status=status,
            task_id=self.trace.task_id,
            stop_reason=why,
            tokens_in=spent['used_input_tokens'],
            tokens_out=spent['used_output_tokens'],
            cost_usd=spent['used_cost_usd'],
            evidence_refs=_evidence_refs(self.state),
            model_rounds=self.state['model_rounds'],
        )

    def request_for(self, step_id: str, **extra):
        """Compile request for one child step, carrying what is left of the task budget."""
        spent = self.budget
        return replace(
            self.plan.compile_request,
            step_id=step_id,
            task_tokens_remaining=spent['max_input_tokens'] - spent['used_input_tokens'],
            monetary_remaining=spent['max_cost_usd'] - spent['used_cost_usd'],
            **extra,
        )

    def stop(self, why: str) -> None:
        self.state['stop_reason'] = why


def _stopped_early_text(state: dict) -> str:
    refs = [entry['evidence_ref'] for entry in state.get('evidence') or []]
    if refs:
        return (
            'Task đã dừng trước vòng tổng hợp vì budget, quota hoặc runtime guard. '
            'Evidence đã đọc vẫn còn và có thể resume: ' + ', '.join(refs)
        )
    return 'Task dừng an toàn trước khi có evidence hợp lệ.'


def _all_succeeded(steps) -> bool:
    return all(step.get('status') == 'SUCCEEDED' for step in steps)


def _mark_failed(step: dict, code: str) -> None:
    step['status'] = 'FAILED'
    step['error_code'] = code


async def _notify(job: _Job, event_type: str, base: dict | None = None, **fields) -> None:
    if job.emitter is None:
        return
    await job.emitter(event_type, {**(base or {}), **fields})


_INHERITED_TRACE_FIELDS = (
    'task_id',
    'session_id',
    'channel',
    'expected_version',
    'registry_revision',
    'model_profile_revision',
    'canary_bucket',
    'canary_policy_version',
)


def _rebuild_child_trace(parent: context_runtime.TurnTrace, step_id: str):
    """Trace handle for a child step known only by id (had_error starts fresh)."""
    inherited = {name: getattr(parent, name) for name in _INHERITED_TRACE_FIELDS}
    return context_runtime.TurnTrace(step_id=step_id, execution_path='orchestrator', **inherited)


def _fits_budget(job: _Job, estimates: list[tuple[int, int]]) -> bool:
    budget = job.budget
    extra_in = sum(max(0, pair[0]) for pair in estimates)
    extra_out = sum(max(0, pair[1]) for pair in estimates)
    if job.state['model_rounds'] + len(estimates) > budget['max_model_rounds']:
        return False
    if budget['used_input_tokens'] + extra_in > budget['max_input_tokens']:
        return False
    if budget['used_output_tokens'] + extra_out > budget['max_output_tokens']:
        return False
    cost_after = budget['used_cost_usd'] + _usd_cost(job.plan.quota_rule, extra_in, extra_out)
    return cost_after <= budget['max_cost_usd'] and time.time() < job.state['deadline_at']


def _count_failure(state: dict, signature: str) -> int:
    tally = state['failure_signatures']
    tally[signature] = int(tally.get(signature) or 0) + 1
    return tally[signature]


def _parse_planner_steps(arguments, allowed_ids: set[str], max_steps: int):
    steps = arguments.get('steps') if isinstance(arguments, dict) else None
    if not isinstance(steps, list) or not 0 < len(steps) <= max_steps:
        return [], 'planner_step_count'
    known_steps: set[str] = set()
    claimed_capabilities: set[str] = set()
    parsed = []
    for item in steps:
        if not isinstance(item, dict):
            return [], 'planner_step_not_object'
        step_id = str(item.get('id') or '')
        capability_id = str(item.get('capability_id') or '')
        goal = str(item.get('objective') or '').strip()
        depends_on = item.get('depends_on')
        contract_ok = (
            _STEP_ID_SHAPE.fullmatch(step_id) is not None
            and capability_id in allowed_ids
            and capability_id not in claimed_capabilities
            and 0 < len(goal) <= 1200
            and isinstance(depends_on, list)
        )
        if not contract_ok:
            return [], 'planner_step_contract'
        parents = [str(dep) for dep in depends_on]
        # A step may only wait on steps listed before it, which also rules out cycles.
        if len(set(parents)) != len(parents) or not set(parents) <= known_steps:
            return [], 'planner_dependency_invalid'
        known_steps.add(step_id)
        claimed_capabilities.add(capability_id)
        node = dict(id=step_id, capability_id=capability_id, objective=goal)
        node.update(depends_on=parents, status='PENDING', child_step_id='', evidence_ref='')
        node.update(error_code='', attempt=1)
        parsed.append(node)
    return parsed, ''


def _evidence_entry(capability: dict, evidence) -> dict:
    return {
        'evidence_ref': evidence.ref,
        'source_type': evidence.source_type,
        'capability_id': capability['capability_id'],
        'capability_name': capability['name'],
        'capability_revision': capability['capability_revision'],
        'content_hash': evidence.content_hash,
        'excerpt': evidence.inline_excerpt,
    }


def _objective_with_dependencies(state: dict, step: dict) -> str:
    parents = set(step.get('depends_on') or [])
    parent_refs = {s.get('evidence_ref') for s in state['steps'] if s.get('id') in parents}
    inherited = [
        {'evidence_ref': e['evidence_ref'], 'excerpt': str(e.get('excerpt') or '')[:1200]}
        for e in state['evidence']
        if e.get('evidence_ref') in parent_refs
    ]
    if not inherited:
        return step['objective']
    compact = json.dumps(inherited, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return f'{step["objective"]}\nDependency evidence:\n{compact}'


async def _ask_for_tool_call(job: _Job, compiled):
    """One model round whose answer must be a single call of the rendered tool."""
    rendered = compiled.capsule.rendered_request
    spec = rendered['tools'][0]
    who = (job.plan.provider, job.api_key, job.plan.model)
    reply = await engine.single_tool_plan(*who, list(rendered['messages']), job.reasoning, spec)
    return reply, spec


class ReadonlyOrchestrator:
    def __init__(
        self,
        registry,
        resolver,
        compiler,
        runtime,
        executor: CapabilityExecutor,
        settings_reader: Callable[[], dict],
        discoverer: Discoverer,
        quality_gate=None,
        state_encryptor: Callable[[str], str] | None = None,
        state_decryptor: Callable[[str], str] | None = None,
    ):
        self.registry, self.resolver, self.compiler = registry, resolver, compiler
        self.runtime, self.executor = runtime, executor
        self.quality_gate = quality_gate if quality_gate else context_compiler.get_quality_gate()
        self._read_settings = settings_reader
        self._discover = discoverer
        self._encrypt = state_encryptor or secrets_store.encrypt_required
        self._decrypt = state_decryptor or secrets_store.decrypt

    # ---- small helpers -------------------------------------------------------------------

    def _log(self, trace, event: str, **fields) -> None:
        self.runtime.record_runtime_event(trace, event, fields)

    def _close_child(self, child, status: str, code: str = '') -> None:
        self.runtime.finish_child_step(child, status, code)

    def _fallback(self, trace, policy, bucket, reason):
        """Hand the turn back to the normal engine loop, pinning that choice on the task."""
        path = 'legacy'
        if trace:
            path = self.runtime.pin_execution_path(trace, 'legacy', bucket, policy.version, reason)
        return _decision('legacy', reason, policy, trace, bucket, path)

    def _compile_request(self, trace, rule, policy, objective, brain, channel, provider, model):
        return context_compiler.CompileRequest(
            task_id=trace.task_id,
            step_id=trace.step_id,
            objective=objective,
            brain=brain,
            channel=channel,
            provider=provider,
            model=model,
            model_kind='api',
            task_tokens_remaining=policy.max_task_input_tokens,
            rolling_tpm_remaining=rule['rolling_tpm'],
            latency_deadline_ms=1000 * policy.deadline_seconds,
            monetary_remaining=policy.max_cost_usd,
            hard_max_input_tokens=rule['hard_max_input_tokens'],
            reserved_output_tokens=rule['reserved_output_tokens'],
            execution_mode='canary',
            # #1349: only the answer round renders the owner profile; planning and argument
            # rounds skip it.
            profile=context_compiler.owner_profile(),
        )

    # ---- capability discovery ------------------------------------------------------------

    async def _refresh_registry(self, trace, brain: str, reason: str) -> bool:
        try:
            tools, routes = await self._discover('refresh_full', brain)
            # refresh_tools holds the registry lock and writes SQLite, so keep it off the loop.
            outcome = await asyncio.to_thread(self.registry.refresh_tools, brain, tools, routes)
            fresh_revision = str(outcome.get('revision') or self.registry.revision(brain))
            if fresh_revision == trace.registry_revision:
                return True
            return self.runtime.rebase_registry_revision(trace, fresh_revision, reason)
        except Exception as exc:
            failure = type(exc).__name__
            self._log(trace, 'orchestrator.discovery_failed', mode='full', error_type=failure)
            return False

    def _rank_candidates(self, trace, objective, brain, channel, policy):
        """Read-only capabilities worth offering the planner, best first, plus an error code."""
        effects = frozenset(_READ_EFFECTS)
        actor = capability_resolver.ActorPolicy(
            mode='readonly', channel=channel, allowed_effects=effects
        )
        verdict = self.resolver.resolve(objective, brain, actor)
        missed = verdict.get('miss_class') or ''
        self._log(
            trace,
            'resolver.orchestrator',
            policy_version=verdict.get('policy_version') or '',
            registry_revision=verdict.get('registry_revision') or '',
            candidate_count=verdict.get('candidate_count', 0),
            ranked_count=verdict.get('ranked_count', 0),
            miss_class=missed,
        )
        if missed:
            return [], 'higher_ranked_capability_blocked'
        hits = verdict.get('ranked') or verdict.get('selected') or []
        floor = policy.min_resolver_score
        strong = [hit for hit in hits if float(hit.get('score') or 0) >= floor]
        score_of = {str(hit.get('capability_id')): float(hit.get('score') or 0) for hit in strong}
        wanted_ids = [str(hit['capability_id']) for hit in strong if hit.get('capability_id')]
        del wanted_ids[policy.max_candidate_manifests :]
        offered = []
        for record in self.registry.get_capabilities(wanted_ids, brain):
            read_only = record.get('side_effect') in _READ_EFFECTS
            if not read_only or record.get('required_mode') != 'readonly':
                continue
            profile = policy.capability_profile(record)
            if profile is not None:
                score = score_of.get(record['capability_id'], 0.0)
                offered.append({**record, 'score': score, '_profile': profile})
        offered.sort(key=lambda rec: (-float(rec.get('score') or 0), rec['capability_id']))
        if len(offered) < 2:
            return offered, 'insufficient_multi_read_candidates'
        return offered[: policy.max_candidate_manifests], ''

    async def _match_live_routes(self, trace, brain: str, candidates: list[dict]):
        """Check that every candidate still exists live with the same schema and is read-only."""
        try:
            live_tools, live_routes = await self._discover('readonly', brain)
        except Exception as exc:
            failure = type(exc).__name__
            self._log(trace, 'orchestrator.discovery_failed', mode='readonly', error_type=failure)
            return {}, 'readonly_discovery_failed'
        tool_by_name = {str(tool.get('fn') or tool.get('name') or ''): tool for tool in live_tools}
        matched = {}
        for capability in candidates:
            tool = tool_by_name.get(capability['name'])
            route = live_routes.get(capability['name'])
            schema_now = self.registry.schema_hash((tool or {}).get('schema') or {})
            same_schema = schema_now == capability.get('schema_hash')
            if not (tool and isinstance(route, dict) and same_schema):
                return {}, 'schema_revision_mismatch'
            effect_ok = str(route.get('effect') or 'read') in _READ_EFFECTS
            mode_ok = str(route.get('required_mode') or 'readonly') == 'readonly'
            if not (effect_ok and mode_ok and callable(route.get('call'))):
                return {}, 'readonly_route_invalid'
            matched[capability['capability_id']] = route
        return matched, ''

    async def _registry_is_current(self, trace, brain: str, policy) -> str:
        """Make sure the task pin and the registry agree and are fresh; "" when all is well."""
        listing = self.registry.inventory_status(brain)
        age = listing.get('age_seconds')
        pinned = self.runtime.get_task(trace.task_id) or {}
        live_revision = listing.get('revision')
        if listing.get('ready') and pinned.get('registry_revision') != live_revision:
            target = str(live_revision or '')
            if not self.runtime.rebase_registry_revision(
                trace, target, 'orchestrator_task_pin_sync'
            ):
                return 'registry_pin_sync_failed'
        fresh = (
            listing.get('ready')
            and age is not None
            and age <= policy.registry_max_age_seconds
            and live_revision == trace.registry_revision
        )
        if fresh:
            return ''
        if await self._refresh_registry(trace, brain, 'orchestrator_preflight_refresh'):
            return ''
        return 'registry_refresh_failed'

    # ---- admission -----------------------------------------------------------------------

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
        lang: str = '',
    ) -> OrchestratorAdmission:
        try:
            policy = OrchestratorPolicy.from_settings(self._read_settings() or {})
        except Exception:
            policy = OrchestratorPolicy.from_settings({})
        if not trace:
            return _decision('not_applicable', 'trace_unavailable', policy)

        bucket = fast_path_runtime.stable_bucket(trace.session_id, policy.salt)
        if policy.mode not in ('canary', 'on'):
            out_of_scope = 'mode_not_canary'
        elif bucket >= policy.allocation_basis_points:
            out_of_scope = 'outside_allocation'
        elif channel not in policy.channels or provider_kind not in policy.provider_kinds:
            out_of_scope = 'route_not_allowed'
        else:
            out_of_scope = ''
        if out_of_scope:
            return _decision('not_applicable', out_of_scope, policy, trace, bucket)

        def give_back(reason: str):
            return self._fallback(trace, policy, bucket, reason)

        if has_attachments:
            return give_back('attachment_present')
        gate_reason = _cong_chi_doc(_norm(objective), objective, lang)
        if gate_reason:
            return give_back(gate_reason)
        if not self.executor.evidence_store.ready():
            return give_back('evidence_store_unavailable')
        rule = policy.quota_rule(provider, model)
        if rule is None or policy.max_cost_usd <= 0:
            return give_back('task_budget_metadata_unknown')

        registry_problem = await self._registry_is_current(trace, brain, policy)
        if registry_problem:
            return give_back(registry_problem)

        rank_args = (self._rank_candidates, trace, objective, brain, channel, policy)
        candidates, problem = await asyncio.to_thread(*rank_args)
        if problem == 'insufficient_multi_read_candidates':
            return _decision('not_applicable', problem, policy, trace, bucket)
        if problem:
            return give_back(problem)
        routes, problem = await self._match_live_routes(trace, brain, candidates)
        if problem == 'schema_revision_mismatch':
            # One rediscovery is allowed; a second mismatch falls through as an error below.
            if not await self._refresh_registry(trace, brain, 'orchestrator_schema_mismatch'):
                return give_back('schema_refresh_failed')
            candidates, problem = await asyncio.to_thread(*rank_args)
            if problem:
                return give_back('schema_reresolve_failed')
            routes, problem = await self._match_live_routes(trace, brain, candidates)
        if problem:
            return give_back(problem)

        admission = OrchestratorAdmission(
            action='execute',
            reason='admitted',
            bucket=bucket,
            trace=trace,
            objective=objective,
            brain=brain,
            channel=channel,
            provider=provider,
            model=model,
            actor_id=actor_id,
            policy=policy,
            quota_rule=rule,
            candidates=tuple(candidates),
            profiles={c['capability_id']: c['_profile'] for c in candidates},
            routes=routes,
            compile_request=self._compile_request(
                trace, rule, policy, objective, brain, channel, provider, model
            ),
        )
        return self._admit_within_budget(admission)

    def _admit_within_budget(self, draft: OrchestratorAdmission) -> OrchestratorAdmission:
        """Price the worst case of the whole task before a single model or tool call."""
        policy, rule, request = draft.policy, draft.quota_rule, draft.compile_request
        trace, bucket, candidates = draft.trace, draft.bucket, draft.candidates

        def refuse(reason: str, message: str):
            return _decision('reject', reason, policy, trace, bucket, 'orchestrator', message)

        manifests, step_cap = _manifest(candidates), policy.max_total_steps
        planner = self.compiler.compile_orchestrator_plan(request, manifests, [], step_cap)
        if planner.status != 'compiled' or planner.capsule is None:
            # The compiler budget is the smallest of: hard input cap, task budget minus the
            # output reserve, rolling TPM minus the reserve. When the task budget is the one
            # that bites, say so, so the trace and the user see the real cause.
            task_cap = max(1, policy.max_task_input_tokens - int(rule['reserved_output_tokens']))
            task_bound_hit = int(planner.trace_report.get('max_input_tokens') or 0) <= task_cap
            why = 'task_budget_preflight_rejected'
            if not task_bound_hit:
                why = 'orchestrator_planner_compile_rejected'
            return refuse(why, _PLANNER_TOO_BIG)

        per_tool_inputs = []
        for capability in candidates:
            only_this = _only_capability(capability['capability_id'])
            one = self.compiler.compile_canary(request, only_this)
            if _single_schema_ok(one):
                per_tool_inputs.append(_estimated_input(one))
        if len(per_tool_inputs) < 2:
            return self._fallback(trace, policy, bucket, 'exact_schema_budget_insufficient')

        # Fill the answer round with the largest evidence it could ever receive.
        filler = '\\' * policy.per_evidence_excerpt_chars
        dummy_evidence = [
            {
                'evidence_ref': f'evidence://task/placeholder/step/{slot}/ev_placeholder',
                'source_type': 'capability_read',
                'capability_id': f'placeholder-{slot}',
                'capability_name': 'placeholder',
                'capability_revision': _ZERO_DIGEST,
                'content_hash': _ZERO_DIGEST,
                'excerpt': filler,
            }
            for slot in range(min(policy.max_evidence, policy.max_total_steps))
        ]
        answer_round = self.compiler.compile_evidence_bundle_final(request, dummy_evidence)
        if answer_round.status != 'compiled' or answer_round.capsule is None:
            message = 'Evidence bundle dự kiến vượt budget. Naota chưa gọi model hoặc tool.'
            return refuse('task_budget_preflight_rejected', message)

        reads_input = max(per_tool_inputs) * policy.max_total_steps
        raw_input = _estimated_input(planner) + reads_input + _estimated_input(answer_round)
        worst_input = int(math.ceil(raw_input * policy.estimator_safety_factor))
        planning_out = policy.planner_output_tokens * policy.max_cycles
        arguments_out = policy.argument_output_tokens * policy.max_total_steps
        worst_output = planning_out + arguments_out + int(rule['reserved_output_tokens'])
        worst_cost = _usd_cost(rule, worst_input, worst_output)
        if (
            worst_input > policy.max_task_input_tokens
            or worst_output > policy.max_task_output_tokens
            or worst_cost > policy.max_cost_usd
        ):
            message = (
                'Task read-only nhiều bước vượt token hoặc monetary budget. '
                'Naota chưa gọi model hoặc tool.'
            )
            return refuse('task_budget_preflight_rejected', message)

        why = 'multi_read_admission_candidate'
        path = self.runtime.pin_execution_path(trace, 'orchestrator', bucket, policy.version, why)
        if path != 'orchestrator':
            return _decision('legacy', 'task_already_pinned', policy, trace, bucket, path)
        return replace(
            draft,
            execution_path=path,
            estimated_input_tokens=worst_input,
            reserved_output_tokens=worst_output,
            estimated_cost_usd=worst_cost,
        )

    # ---- durable state -------------------------------------------------------------------

    def _checkpoint(self, trace, state: dict, initialize: bool = False) -> bool:
        plain = _canonical_json(state)
        sealed = self._encrypt(plain)
        digest = _sha256_text(plain)
        status = state['status']
        if not initialize:
            return self.runtime.checkpoint_orchestrator(trace, sealed, digest, status)
        sealed_goal = self._encrypt(state['objective'])
        first_row = (state['actor_hash'], sealed_goal, sealed, digest, status, state['budget'])
        return self.runtime.initialize_orchestrator(trace, *first_row, state['deadline_at'])

    def _save(self, job: _Job, status: str | None = None) -> bool:
        if status is not None:
            job.state['status'] = status
        return self._checkpoint(job.trace, job.state)

    @staticmethod
    def _initial_state(plan: OrchestratorAdmission) -> dict:
        policy, rule, trace = plan.policy, plan.quota_rule, plan.trace
        started = time.time()
        budget = {
            'max_input_tokens': policy.max_task_input_tokens,
            'max_output_tokens': policy.max_task_output_tokens,
            'max_cost_usd': policy.max_cost_usd,
            'max_model_rounds': policy.max_model_rounds,
            'used_input_tokens': 0,
            'used_output_tokens': 0,
            'used_cost_usd': 0.0,
            'estimated_worst_input_tokens': plan.estimated_input_tokens,
            'estimated_worst_output_tokens': plan.reserved_output_tokens,
        }
        return {
            'schema_version': STATE_SCHEMA_VERSION,
            'policy_version': policy.version,
            'quota_rule_id': rule['id'],
            # Pinned by CONTENT: an operator may change the price, TPM or window while keeping
            # the same `id` (or forget to bump policy_version); a running task must not
            # silently pick that up.
            'quota_rule_hash': _rule_hash(rule),
            'model_profile_revision': trace.model_profile_revision,
            'registry_revision': trace.registry_revision,
            'task_id': trace.task_id,
            'session_id': trace.session_id,
            'objective': plan.objective,
            'brain': plan.brain,
            'channel': plan.channel,
            'provider': plan.provider,
            'model': plan.model,
            'actor_hash': CapabilityExecutor.actor_hash(plan.actor_id),
            'candidate_ids': [c['capability_id'] for c in plan.candidates],
            'used_capability_ids': [],
            'steps': [],
            'evidence': [],
            'failure_signatures': {},
            'status': 'CREATED',
            'cycle': 0,
            'model_rounds': 0,
            'stop_reason': '',
            'final_text': '',
            'created_at': started,
            'deadline_at': started + policy.deadline_seconds,
            'deadline_extensions': 0,
            'budget': budget,
        }

    # ---- budget and quota ----------------------------------------------------------------

    def _reserve_quota(self, job: _Job, calls) -> list[str]:
        """Reserve rolling quota for every call of a batch, or for none of them."""
        if not _fits_budget(job, [(c[1], c[2]) for c in calls]):
            return []
        plan = job.plan
        limits = (plan.quota_rule['rolling_tpm'], plan.quota_rule['window_seconds'])
        held: list[tuple[Any, str]] = []
        for child, input_tokens, output_tokens in calls:
            padded = int(math.ceil(input_tokens * plan.policy.estimator_safety_factor))
            sizes = (padded, output_tokens)
            ticket = self.runtime.admit_quota(child, plan.provider, plan.model, *sizes, *limits)
            if not ticket.allowed:
                for earlier, reservation_id in held:
                    self.runtime.release_quota(earlier, reservation_id, 'batch_admission_failed')
                return []
            held.append((child, ticket.reservation_id))
        return [reservation_id for _child, reservation_id in held]

    def _charge(self, job: _Job, child, ticket: str, estimate: int, reserve: int, usage: dict):
        """Book a finished model round against quota and the task budget.

        Input is never booked below the estimate; when the provider reported no usage at all
        the full output reserve is booked, so a silent provider cannot look free.
        """
        real_in, real_out = int(usage.get('input') or 0), int(usage.get('output') or 0)
        booked_in = max(real_in, int(estimate or 0))
        booked_out = real_out
        if real_in <= 0 and real_out <= 0:
            booked_out = int(reserve or 0)
        self.runtime.consume_quota(child, ticket, booked_in, booked_out)
        budget = job.budget
        job.state['model_rounds'] += 1
        budget['used_input_tokens'] += booked_in
        budget['used_output_tokens'] += booked_out
        spent = budget['used_cost_usd'] + _usd_cost(job.plan.quota_rule, booked_in, booked_out)
        budget['used_cost_usd'] = round(spent, 9)

    # ---- planning ------------------------------------------------------------------------

    async def _planner_round(self, job: _Job):
        # Imported here on purpose, BEFORE any try block: the validation below catches every
        # Exception, so a missing jsonschema inside the try would look like "the model broke
        # the schema" while nothing was checked. Lazy for start-up time, as in
        # capability_executor.py.
        from jsonschema import Draft202012Validator

        plan, state = job.plan, job.state
        taken = set(state['used_capability_ids'])
        open_candidates = [c for c in plan.candidates if c['capability_id'] not in taken]
        slots_left = plan.policy.max_total_steps - len(state['steps'])
        if slots_left <= 0 or not open_candidates:
            return [], 'no_remaining_candidates'
        fingerprint = _hash({'cycle': state['cycle'], 'objective': plan.objective})
        child = self.runtime.create_child_step(job.trace, 'plan', fingerprint)
        if child is None:
            return [], 'planner_step_store_failed'

        def give_up(code: str):
            self._close_child(child, 'FAILED', code)
            return [], code

        request, manifests = job.request_for(child.step_id), _manifest(open_candidates)
        compiled = self.compiler.compile_orchestrator_plan(
            request, manifests, state['evidence'], slots_left
        )
        if compiled.status != 'compiled' or compiled.capsule is None:
            return give_up(compiled.status)
        estimate = _estimated_input(compiled)
        output_cap = plan.policy.planner_output_tokens
        tickets = self._reserve_quota(job, [(child, estimate, output_cap)])
        if not tickets:
            return give_up('planner_budget_or_quota')

        reply, tool_spec = await _ask_for_tool_call(job, compiled)
        self._charge(job, child, tickets[0], estimate, output_cap, reply)
        if reply.get('status') != 'ok':
            return give_up(str(reply.get('error_code') or 'planner_model_failed'))
        try:
            schema = tool_spec['function']['parameters']
            Draft202012Validator(schema).validate(reply.get('arguments'))
        except Exception:
            return give_up('planner_schema_validation')
        allowed = {c['capability_id'] for c in open_candidates}
        steps, problem = _parse_planner_steps(reply['arguments'], allowed, slots_left)
        if problem:
            return give_up(problem)
        self._close_child(child, 'COMPLETED')
        independent = sum(not step['depends_on'] for step in steps)
        await _notify(
            job,
            'plan',
            cycle=state['cycle'],
            step_count=len(steps),
            parallel_candidates=independent,
        )
        return steps, ''

    # ---- executing reads -----------------------------------------------------------------

    def _recover_finished_reads(self, job: _Job) -> int:
        """After a crash, adopt reads whose evidence was stored before the checkpoint caught up."""
        state, trace = job.state, job.trace
        capability_by_id = {c['capability_id']: c for c in job.plan.candidates}
        adopted = 0
        for step in state['steps']:
            child_id = step.get('child_step_id')
            if step.get('status') != 'RUNNING' or not child_id:
                continue
            capability = capability_by_id.get(step['capability_id'])
            if not capability:
                continue
            pin = (capability['capability_id'], capability['capability_revision'])
            ledger_row = self.runtime.find_step_read_evidence(trace.task_id, child_id, *pin)
            stored = self.executor.evidence_store.get_valid(str((ledger_row or {}).get('id') or ''))
            if stored is None:
                continue
            if all(e.get('evidence_ref') != stored.ref for e in state['evidence']):
                state['evidence'].append(_evidence_entry(capability, stored))
            step['status'] = 'SUCCEEDED'
            step['evidence_ref'] = stored.ref
            self._close_child(_rebuild_child_trace(trace, child_id), 'COMPLETED')
            adopted += 1
        return adopted

    async def _run_read_step(self, job: _Job, step: dict, child, compiled, lease, ticket: str):
        """Ask the model for one tool's arguments, then perform that read."""
        plan = job.plan
        estimate = _estimated_input(compiled)
        reply, _spec = await _ask_for_tool_call(job, compiled)
        self._charge(job, child, ticket, estimate, plan.policy.argument_output_tokens, reply)
        if reply.get('status') != 'ok':
            code = str(reply.get('error_code') or 'argument_planner_failed')
            self.runtime.revoke_capability_lease(child, lease.lease_id, code)
            return {'status': 'FAILED', 'error_code': code}
        tool_call = plan.routes[step['capability_id']]['call']
        arguments = reply.get('arguments')
        outcome = await self.executor.invoke(child, plan.actor_id, lease, arguments, tool_call)
        if outcome.status != 'SUCCEEDED' or outcome.evidence is None:
            return {'status': 'FAILED', 'error_code': outcome.error_code or outcome.status}
        capability = next(c for c in plan.candidates if c['capability_id'] == step['capability_id'])
        entry = _evidence_entry(capability, outcome.evidence)
        return {'status': 'SUCCEEDED', 'error_code': '', 'evidence': entry}

    def _stage_step(self, job: _Job, step: dict, capability: dict):
        """Open a child step, compile its exact schema and lease the tool; None on failure."""
        plan = job.plan
        fingerprint, attempt = _hash(step['objective']), step.get('attempt', 1)
        child = self.runtime.create_child_step(job.trace, 'read', fingerprint, attempt=attempt)
        if child is None:
            _mark_failed(step, 'child_step_store_failed')
            return None
        step['child_step_id'] = child.step_id
        step['status'] = 'RUNNING'
        goal = _objective_with_dependencies(job.state, step)
        request = job.request_for(child.step_id, objective=goal)
        only_this = _only_capability(capability['capability_id'])
        compiled = self.compiler.compile_canary(request, only_this)
        lease = None
        if not _single_schema_ok(compiled):
            failure = 'exact_schema_compile_failed'
        else:
            profile = plan.profiles[capability['capability_id']]
            lease = self.executor.issue_lease(child, plan.actor_id, plan.brain, capability, profile)
            failure = '' if lease is not None else 'lease_issue_failed'
        if failure:
            _mark_failed(step, failure)
            self._close_child(child, 'FAILED', failure)
            return None
        return step, child, compiled, lease

    def _abandon_batch(self, staged, code: str, close_children: bool) -> None:
        for step, child, _compiled, lease in staged:
            self.runtime.revoke_capability_lease(child, lease.lease_id, code)
            if close_children:
                self._close_child(child, 'FAILED', code)
            _mark_failed(step, code)

    async def _run_ready_steps(self, job: _Job) -> tuple[int, int]:
        """Run the step graph wave by wave. Returns (new distinct evidence, steps attempted)."""
        state, plan = job.state, job.plan
        distinct_before = _distinct_evidence(state)
        tried = 0
        capability_by_id = {c['capability_id']: c for c in plan.candidates}
        while True:
            # Status snapshot taken once per wave; skips decided now take effect next wave.
            snapshot = {s['id']: s['status'] for s in state['steps']}
            for step in state['steps']:
                if step['status'] != 'PENDING':
                    continue
                if any(snapshot.get(dep) in ('FAILED', 'SKIPPED') for dep in step['depends_on']):
                    step['status'] = 'SKIPPED'
                    step['error_code'] = 'dependency_failed'
            wave = [
                s
                for s in state['steps']
                if s['status'] == 'PENDING'
                and all(snapshot.get(dep) == 'SUCCEEDED' for dep in s['depends_on'])
            ]
            if not wave:
                break
            staged = []
            for step in wave[: plan.policy.max_parallel]:
                entry = self._stage_step(job, step, capability_by_id[step['capability_id']])
                if entry is not None:
                    staged.append(entry)

            # The child-step to logical-node mapping must be durable before any model/tool I/O.
            if not self._save(job, 'EXECUTING'):
                self._abandon_batch(staged, 'pre_execute_checkpoint_failed', close_children=False)
                break
            arg_cap = plan.policy.argument_output_tokens
            calls = [
                (child, _estimated_input(compiled), arg_cap) for _s, child, compiled, _l in staged
            ]
            tickets = self._reserve_quota(job, calls) if calls else []
            if calls and not tickets:
                self._abandon_batch(staged, 'batch_budget_or_quota', close_children=True)
                job.stop('budget_or_quota')
                self._save(job)
                break

            for step, _child, _compiled, _lease in staged:
                tool_name = capability_by_id[step['capability_id']]['name']
                await _notify(job, 'tool_call', tool=tool_name, logical_step_id=step['id'])
            jobs = [
                self._run_read_step(job, *prepared, ticket)
                for prepared, ticket in zip(staged, tickets)
            ]
            outcomes = await asyncio.gather(*jobs, return_exceptions=True)
            tried += len(outcomes)
            for (step, child, _compiled, _lease), outcome in zip(staged, outcomes):
                if isinstance(outcome, Exception):
                    outcome = {'status': 'FAILED', 'error_code': type(outcome).__name__}
                step['status'] = outcome['status']
                step['error_code'] = outcome.get('error_code') or ''
                if outcome['status'] != 'SUCCEEDED':
                    self._close_child(child, 'FAILED', step['error_code'])
                    _count_failure(state, step['error_code'] or 'read_failed')
                    continue
                ref = outcome['evidence']['evidence_ref']
                step['evidence_ref'] = ref
                if all(e['evidence_ref'] != ref for e in state['evidence']):
                    state['evidence'].append(outcome['evidence'])
                self._close_child(child, 'COMPLETED')
                tool_name = capability_by_id[step['capability_id']]['name']
                await _notify(job, 'tool_result', tool=tool_name, evidence_ref=ref)
            del state['evidence'][plan.policy.max_evidence :]
            if not self._save(job, 'EVALUATING'):
                job.stop('checkpoint_failed')
                break
        return max(0, _distinct_evidence(state) - distinct_before), tried

    # ---- answer --------------------------------------------------------------------------

    async def _compose_answer(self, job: _Job) -> tuple[str, str]:
        plan, state = job.plan, job.state
        if not state['evidence']:
            return _NO_EVIDENCE_TEXT, 'no_evidence'
        fingerprint = _hash({'evidence': [e['content_hash'] for e in state['evidence']]})
        child = self.runtime.create_child_step(job.trace, 'final', fingerprint)
        if child is None:
            return _stopped_early_text(state), 'final_step_store_failed'
        request = job.request_for(child.step_id)
        compiled = self.compiler.compile_evidence_bundle_final(request, state['evidence'])
        if compiled.status != 'compiled' or compiled.capsule is None:
            self._close_child(child, 'FAILED', compiled.status)
            return _stopped_early_text(state), compiled.status
        estimate = _estimated_input(compiled)
        output_reserve = int(plan.quota_rule['reserved_output_tokens'])
        tickets = self._reserve_quota(job, [(child, estimate, output_reserve)])
        if not tickets:
            self._close_child(child, 'FAILED', 'final_budget_or_quota')
            return _stopped_early_text(state), 'final_budget_or_quota'

        pieces: list[str] = []
        usage = {'input': 0, 'output': 0}
        broke = False
        messages = list(compiled.capsule.rendered_request.get('messages') or [])
        who = (plan.provider, job.api_key, plan.model)
        stream = job.final_generator(*who, messages, job.reasoning)
        async for event in stream:
            kind = event.get('type')
            if kind == 'text':
                pieces.append(str(event.get('content') or ''))
            elif kind == 'usage':
                usage['input'] += int(event.get('input') or 0)
                usage['output'] += int(event.get('output') or 0)
            elif kind == 'error':
                broke = True
        self._charge(job, child, tickets[0], estimate, output_reserve, usage)

        refs = _evidence_refs(state)
        cited = ', '.join(refs)
        answer = ''.join(pieces) or _stopped_early_text(state)
        # The gate judges the model's own words; the "Nguồn:" footer is added afterwards so
        # the citation check still means something.
        verdict = self.quality_gate.evaluate(
            plan.objective,
            answer,
            plan.channel,
            had_error=broke,
            compiler_report=compiled.trace_report,
            read_only=True,
            expected_evidence_refs=refs,
        )
        if 'false_action_claim' in verdict.reasons:
            answer = (
                'Bản tổng hợp đã bị chặn vì tuyên bố hành động không phù hợp với task '
                'read-only. Evidence vẫn được giữ tại: ' + cited
            )
        elif refs and not any(ref in answer for ref in refs):
            answer += '\n\nNguồn: ' + cited
        if broke:
            self._close_child(child, 'FAILED', 'final_engine_error')
        else:
            self._close_child(child, 'COMPLETED')
        await _notify(job, 'quality', verdict.trace_report(), evidence_count=len(refs))
        return answer, 'final_engine_error' if broke else 'objective_satisfied'

    # ---- main loop -----------------------------------------------------------------------

    def _deadline_spent(self, job: _Job) -> bool:
        """Open a fresh deadline window on resume; True when the extension allowance is used up.

        The deadline counts from task creation, so a process that died and came back late
        would block every batch and make resume pointless. A new window is granted, but only
        a bounded number of times, or a broken task could be revived forever.
        """
        state, policy = job.state, job.policy
        moment = time.time()
        if moment < float(state.get('deadline_at') or 0):
            return False
        granted = int(state.get('deadline_extensions') or 0)
        if granted >= policy.max_deadline_extensions:
            return True
        state['deadline_extensions'] = granted + 1
        state['deadline_at'] = moment + policy.deadline_seconds
        self._log(
            job.trace,
            'orchestrator.deadline_extended',
            extension=granted + 1,
            deadline_seconds=policy.deadline_seconds,
        )
        return False

    def _adopt_durable_usage(self, job: _Job) -> None:
        """The quota ledger may be ahead of the last checkpoint; never count less than it."""
        ledger = self.runtime.task_quota_usage(job.trace.task_id)
        budget, state = job.budget, job.state
        for budget_key, ledger_key in (
            ('used_input_tokens', 'input_tokens'),
            ('used_output_tokens', 'output_tokens'),
        ):
            budget[budget_key] = max(int(budget.get(budget_key) or 0), ledger[ledger_key])
        state['model_rounds'] = max(int(state.get('model_rounds') or 0), ledger['model_rounds'])
        in_tok, out_tok = budget['used_input_tokens'], budget['used_output_tokens']
        ledger_cost = _usd_cost(job.plan.quota_rule, in_tok, out_tok)
        budget['used_cost_usd'] = max(float(budget.get('used_cost_usd') or 0.0), ledger_cost)

    def _record_gain(self, job: _Job, event: str, gained: int, tried: int, **extra) -> float:
        ratio = gained / max(1, tried)
        self._log(
            job.trace,
            event,
            **extra,
            new_unique_evidence=gained,
            attempted_steps=tried,
            marginal_gain=round(ratio, 6),
        )
        return ratio

    async def _retry_interrupted(self, job: _Job) -> None:
        state = job.state
        leftovers = [s for s in state['steps'] if s.get('status') in ('PENDING', 'RUNNING')]
        if not leftovers:
            return
        for step in leftovers:
            if step.get('status') != 'RUNNING':
                continue
            if step.get('child_step_id'):
                stale = _rebuild_child_trace(job.trace, step['child_step_id'])
                self._close_child(stale, 'FAILED', 'interrupted_read_retry')
            step['status'] = 'PENDING'
            step['child_step_id'] = ''
            step['attempt'] = int(step.get('attempt') or 1) + 1
        gained, tried = await self._run_ready_steps(job)
        ratio = self._record_gain(job, 'orchestrator.resume_gain', gained, tried)
        if tried and ratio < job.policy.min_information_gain and not state.get('evidence'):
            job.stop('marginal_information_gain')
        elif gained > 0 and _all_succeeded(leftovers):
            job.stop('evidence_complete')

    async def _planning_cycles(self, job: _Job) -> None:
        state, policy = job.state, job.policy
        while state['cycle'] < policy.max_cycles and not state.get('stop_reason'):
            if (
                time.time() >= state['deadline_at']
                or len(state['steps']) >= policy.max_total_steps
                or len(state['evidence']) >= policy.max_evidence
            ):
                job.stop('task_limit_reached')
                return
            state['cycle'] += 1
            if not self._save(job, 'RESOLVING'):
                job.stop('checkpoint_failed')
                return
            new_steps, problem = await self._planner_round(job)
            if problem:
                repeats = _count_failure(state, problem)
                self._save(job, 'RETRYABLE_ERROR')
                if repeats >= policy.failure_repeat_limit:
                    job.stop('repeated_failure')
                    return
                continue
            state['steps'].extend(new_steps)
            state['used_capability_ids'].extend(s['capability_id'] for s in new_steps)
            if not self._save(job, 'COMPILING'):
                job.stop('checkpoint_failed')
                return
            gained, tried = await self._run_ready_steps(job)
            event = 'orchestrator.information_gain'
            ratio = self._record_gain(job, event, gained, tried, cycle=state['cycle'])
            if state.get('stop_reason'):
                return
            if tried and ratio < policy.min_information_gain:
                job.stop('marginal_information_gain')
            elif gained > 0 and not any(s['status'] in ('FAILED', 'SKIPPED') for s in new_steps):
                job.stop('evidence_complete')
            elif not set(state['candidate_ids']) - set(state['used_capability_ids']):
                job.stop('no_remaining_capability')

    async def _drive(self, job: _Job) -> OrchestratorResult:
        state = job.state
        if state.get('status') == 'COMPLETED' and state.get('final_text'):
            why = state.get('stop_reason') or 'already_completed'
            return job.result(state['final_text'], 'COMPLETED', why)
        if self._deadline_spent(job):
            why = 'deadline_extension_budget_exhausted'
            job.stop(why)
            self._save(job, 'FAILED')
            return job.result(_stopped_early_text(state), 'FAILED', why)
        self._adopt_durable_usage(job)

        adopted = self._recover_finished_reads(job)
        if adopted:
            self._log(job.trace, 'orchestrator.resume_reconciled', recovered_steps=adopted)
            if not self._save(job, 'EVALUATING'):
                job.stop('resume_checkpoint_failed')
            elif state['evidence'] and _all_succeeded(state['steps']):
                job.stop('evidence_complete')

        await self._retry_interrupted(job)
        await self._planning_cycles(job)

        self._save(job, 'EVALUATING')
        answer, answer_reason = await self._compose_answer(job)
        state['final_text'] = answer
        state['stop_reason'] = state.get('stop_reason') or answer_reason
        self._save(job, 'COMPLETED' if state['evidence'] else 'FAILED')
        return job.result(answer, state['status'], state['stop_reason'])

    async def run(
        self,
        plan: OrchestratorAdmission,
        api_key: str,
        reasoning: str,
        emitter: Emitter | None,
        final_generator: FinalGenerator,
    ) -> OrchestratorResult:
        if plan.action != 'execute' or not plan.trace:
            raise ValueError('orchestrator_plan_not_executable')
        state = self._initial_state(plan)
        job = _Job(plan, state, plan.trace, api_key, reasoning, emitter, final_generator)
        if not self._checkpoint(job.trace, state, initialize=True):
            # Nothing has been spent yet, so the fresh state reports zero usage.
            message = (
                'Không thể tạo checkpoint mã hoá cho task read-only; '
                'Naota đã dừng trước model/tool.'
            )
            return job.result(message, 'FAILED', 'checkpoint_initialize_failed')
        await _notify(
            job,
            'started',
            task_id=job.trace.task_id,
            candidate_count=len(plan.candidates),
            deadline_seconds=plan.policy.deadline_seconds,
        )
        try:
            return await self._drive(job)
        except Exception as exc:
            job.stop(f'runtime_exception:{type(exc).__name__}')
            state['status'] = 'RETRYABLE_ERROR'
            try:
                self._save(job)
            except Exception:
                pass
            return job.result(_stopped_early_text(state), state['status'], state['stop_reason'])

    async def resume(
        self,
        task_id: str,
        actor_id: str,
        provider: str,
        model: str,
        api_key: str,
        reasoning: str,
        emitter: Emitter | None,
        final_generator: FinalGenerator,
    ) -> OrchestratorResult:
        """Continue a stored task under the very same policy, registry and model.

        Any drift in those pins raises instead of running on changed ground.
        """
        trace = self.runtime.resume_trace(task_id)
        saved = self.runtime.load_orchestrator_checkpoint(task_id)
        if saved is None or trace is None:
            raise ValueError('task_not_resumable')
        task, checkpoint = saved['task'], saved['checkpoint']
        try:
            state = json.loads(self._decrypt(checkpoint['state_encrypted']))
            objective = self._decrypt(task['objective_encrypted'])
        except Exception as exc:
            raise ValueError('task_state_decrypt_failed') from exc
        same_owner = (
            state.get('schema_version') == STATE_SCHEMA_VERSION
            and state.get('actor_hash') == CapabilityExecutor.actor_hash(actor_id)
            and state.get('objective') == objective
        )
        if not same_owner:
            raise PermissionError('task_actor_or_state_mismatch')
        if state.get('provider') != str(provider or '') or state.get('model') != str(model or ''):
            raise PermissionError('task_provider_or_model_mismatch')
        brain, channel = task['brain'], task['channel']
        pinned_provider, pinned_model = state['provider'], state['model']
        policy = OrchestratorPolicy.from_settings(self._read_settings() or {})
        if policy.version != state.get('policy_version'):
            raise ValueError('task_policy_revision_mismatch')
        if self.registry.revision(brain) != trace.registry_revision:
            raise ValueError('task_registry_revision_mismatch')
        rule = policy.quota_rule(pinned_provider, pinned_model)
        if (
            rule is None
            or rule['id'] != state.get('quota_rule_id')
            or _rule_hash(rule) != state.get('quota_rule_hash')
        ):
            raise ValueError('task_quota_rule_mismatch')
        # The model profile is pinned too: the compiler reads it live, so a change mid-task
        # would quietly change this task's budget.
        pinned_profile = state.get('model_profile_revision')
        if pinned_profile and self.registry.model_revision() != pinned_profile:
            raise ValueError('task_model_profile_revision_mismatch')
        wanted = state['candidate_ids']
        records = self.registry.get_capabilities(wanted, brain)
        if len(records) != len(wanted):
            raise ValueError('task_capability_missing')
        record_by_id = {r['capability_id']: r for r in records}
        ordered, profiles = [], {}
        for capability_id in wanted:
            record = record_by_id[capability_id]
            profile = policy.capability_profile(record)
            if profile is None:
                raise ValueError('task_capability_policy_changed')
            ordered.append(record)
            profiles[capability_id] = profile
        routes, problem = await self._match_live_routes(trace, brain, ordered)
        if problem:
            raise ValueError(problem)
        request = self._compile_request(
            trace, rule, policy, objective, brain, channel, pinned_provider, pinned_model
        )
        resumed_plan = OrchestratorAdmission(
            action='execute',
            reason='resumed',
            execution_path='orchestrator',
            bucket=trace.canary_bucket,
            trace=trace,
            objective=objective,
            brain=brain,
            channel=channel,
            provider=pinned_provider,
            model=pinned_model,
            actor_id=actor_id,
            policy=policy,
            quota_rule=rule,
            candidates=tuple(ordered),
            profiles=profiles,
            routes=routes,
            compile_request=request,
        )
        if not self.runtime.claim_orchestrator_resume(trace):
            raise RuntimeError('task_resume_conflict')
        self._log(
            trace,
            'orchestrator.resumed',
            checkpoint_sequence=checkpoint['sequence'],
            orchestration_status=checkpoint['orchestration_status'],
        )
        job = _Job(resumed_plan, state, trace, api_key, reasoning, emitter, final_generator)
        return await self._drive(job)
