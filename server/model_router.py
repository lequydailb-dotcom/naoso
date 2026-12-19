"""Adaptive Runtime, Phase 12: pick the model for each individual step.

This phase comes last in the spec because switching models multiplies what can go wrong when
debugging. Its most important rule (section 9.3) is also the easiest one to break:

    **Never switch models to save money if the switch loses a capability the step needs.**

So the router always works in two fixed stages: FILTER first, RANK second. A candidate that
lacks a required capability, or that the data policy forbids, is removed outright and no score
can bring it back. Being cheaper only decides between candidates that already qualify.

Capabilities are never guessed from a model's name. As with quotas in earlier phases, the
operator declares everything; with nothing declared there are no candidates and the model the
user picked stays. Guessing that "gpt-4 surely has vision" is how an image one day ends up at a
blind model.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable

ROUTER_POLICY_VERSION = 'model-router-canary-v1'

# Capabilities a step can require. A missing one disqualifies; it is never a score penalty.
CAPABILITY_FLAGS = ('tools', 'vision', 'reasoning', 'parallel_tools', 'prompt_cache')

_RISKY_STEPS = ('write', 'dangerous')
_ALLOCATION_MAX = 10_000
_PER_MILLION = 1_000_000

Flags = frozenset[str]
# Every record here is an immutable value object.
_record = dataclass(frozen=True)


_NOT_A_NUMBER = (TypeError, ValueError, OverflowError)


def _as_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except _NOT_A_NUMBER:
        number = int(default)
    return number


def _as_float(value: Any, default: float) -> float:
    """`value` as a finite float; NaN, infinities and junk fall back to `default`."""
    try:
        number = float(value)
    except _NOT_A_NUMBER:
        number = math.nan
    return number if math.isfinite(number) else float(default)


def _folded_set(values) -> set[str]:
    return {str(item).strip().casefold() for item in (values or [])}


def _clamp(value, low, high):
    return max(low, min(value, high))


@_record
class ModelCandidate:
    """A model the operator declared usable, with its real capabilities and prices."""

    id: str  # rule id, shown in decisions and rejection maps
    provider: str  # casefolded provider key
    model: str  # model name exactly as the provider expects it
    supports: Flags  # subset of CAPABILITY_FLAGS
    context_window: int  # total tokens (input plus output) the model accepts
    input_cost_per_million: float  # USD per million input tokens
    output_cost_per_million: float  # USD per million output tokens
    latency_hint_ms: int  # declared typical latency, 0 when unknown
    reliability: float  # declared success rate between 0 and 1
    data_classes: Flags  # sensitive data classes allowed; empty means ordinary data only
    priority: int  # higher ranks first among eligible models
    # Separate from `priority` on purpose: priority orders candidates, while this flag is a
    # safety rail that keeps risky steps off a lower-grade model.
    is_downgrade: bool  # True for a lower-grade model

    @classmethod
    def from_rule(cls, raw: dict, index: int) -> 'ModelCandidate | None':
        provider = str(raw.get('provider') or '').strip().casefold()
        model = str(raw.get('model') or '').strip()
        price_in = _as_float(raw.get('input_cost_per_million'), -1.0)
        price_out = _as_float(raw.get('output_cost_per_million'), -1.0)
        window = _as_int(raw.get('context_window'), 0)
        # A rule without provider and model names, prices or a context window cannot be
        # routed to or ranked, so it is dropped (fail closed).
        if not (provider and model) or min(price_in, price_out) < 0 or window <= 0:
            return None
        declared = _folded_set(raw.get('supports'))
        return cls(
            id=str(raw.get('id') or f'model-rule-{index + 1}')[:120],
            provider=provider,
            model=model,
            supports=frozenset(flag for flag in declared if flag in CAPABILITY_FLAGS),
            context_window=window,
            input_cost_per_million=price_in,
            output_cost_per_million=price_out,
            latency_hint_ms=max(0, _as_int(raw.get('latency_hint_ms'), 0)),
            reliability=_clamp(_as_float(raw.get('reliability'), 1.0), 0.0, 1.0),
            data_classes=frozenset(_folded_set(raw.get('data_classes'))),
            priority=_as_int(raw.get('priority'), 0),
            is_downgrade=bool(raw.get('downgrade', False)),
        )


@_record
class RoutingRequest:
    """What ONE step needs (not the whole task)."""

    step_kind: str = 'model_step'
    requires: Flags = frozenset()  # capabilities the step cannot do without
    estimated_input_tokens: int = 0  # prompt size estimate
    reserved_output_tokens: int = 0  # room kept for the answer
    data_class: str = ''  # sensitive class of the data sent, '' for ordinary data
    risk: str = 'none'  # 'write' and 'dangerous' block downgrades unless the policy allows
    max_cost_usd: float | None = None
    deadline_ms: int | None = None
    min_reliability: float = 0.0  # candidates declared below this are filtered out


@_record
class RoutingDecision:
    action: str  # 'route', 'keep' or 'reject'
    provider: str = ''  # provider to use (or kept)
    model: str = ''  # model to use (or kept)
    rule_id: str = ''  # id of the chosen candidate, '' when none
    reason: str = ''  # machine-readable reason code
    estimated_cost_usd: float = 0.0  # cost of the chosen model for this step
    rejected: dict[str, str] = field(default_factory=dict)  # candidate id -> rejection code
    considered: int = 0  # number of declared candidates
    policy_version: str = ROUTER_POLICY_VERSION  # version of the policy that decided


@_record
class RouterPolicy:
    mode: str  # 'off', 'canary' or 'on'
    allocation_basis_points: int  # share of sessions admitted, out of 10 000
    salt: str  # bucket salt, so canaries do not overlap
    candidates: tuple[ModelCandidate, ...]  # declared models that passed validation
    allow_downgrade_on_risk: bool  # let risky steps move to a downgrade model
    step_kinds: tuple[str, ...]  # step kinds the router may touch
    version: str  # policy version recorded on every decision

    @classmethod
    def from_settings(cls, settings: dict) -> 'RouterPolicy':
        runtime = (settings or {}).get('context_runtime') or {}
        if not isinstance(runtime, dict):
            runtime = {}
        section = runtime.get('model_router_canary')
        if not isinstance(section, dict):
            section = {}
        declared = []
        for index, rule in enumerate(section.get('models') or []):
            candidate = ModelCandidate.from_rule(rule, index) if isinstance(rule, dict) else None
            if candidate:
                declared.append(candidate)
        share = _clamp(_as_int(section.get('allocation_basis_points'), 0), 0, _ALLOCATION_MAX)
        kinds = section.get('step_kinds') or ['model_step']
        return cls(
            mode=str(section.get('mode', runtime.get('mode', 'off'))).casefold(),
            allocation_basis_points=share,
            salt=str(section.get('salt') or ROUTER_POLICY_VERSION),
            candidates=tuple(declared),
            # Risky steps are NOT moved to a cheaper model unless the operator says so.
            allow_downgrade_on_risk=bool(section.get('allow_downgrade_on_risk', False)),
            step_kinds=tuple(str(kind) for kind in kinds),
            version=str(section.get('policy_version') or ROUTER_POLICY_VERSION)[:120],
        )

    def admits(self, session_id: str) -> tuple[bool, int, str]:
        """(admitted, bucket, reason) for one session under this canary."""
        import fast_path_runtime

        bucket = fast_path_runtime.stable_bucket(session_id, self.salt)
        if self.mode not in ('canary', 'on'):
            verdict = 'mode_not_canary'
        elif bucket >= self.allocation_basis_points:
            verdict = 'outside_allocation'
        elif not self.candidates:
            verdict = 'no_model_rules_declared'
        else:
            return True, bucket, 'admitted'
        return False, bucket, verdict


def _tokens_needed(request: RoutingRequest) -> tuple[int, int]:
    return max(0, request.estimated_input_tokens), max(0, request.reserved_output_tokens)


def _step_cost(candidate: ModelCandidate, request: RoutingRequest) -> float:
    """USD this step would cost on `candidate`."""
    tokens_in, tokens_out = _tokens_needed(request)
    spend = (
        tokens_in * candidate.input_cost_per_million
        + tokens_out * candidate.output_cost_per_million
    )
    return spend / _PER_MILLION


class ModelRouter:
    """Filters on capability and policy FIRST, and only then ranks by cost."""

    def __init__(self, settings_reader: Callable[[], dict]):
        self.settings_reader = settings_reader

    def policy(self) -> RouterPolicy:
        try:
            current = self.settings_reader() or {}
            return RouterPolicy.from_settings(current)
        except Exception:
            return RouterPolicy.from_settings({})

    def _reject_reason(
        self, candidate: ModelCandidate, request: RoutingRequest, policy: RouterPolicy
    ) -> str:
        """Hard filter: a reason code when the candidate is out, '' when it may be ranked."""
        absent = sorted(request.requires - candidate.supports)
        if absent:
            # The core rule of section 9.3: a missing capability rules a model out, however cheap.
            return 'missing_capability:' + ','.join(absent)
        if sum(_tokens_needed(request)) > candidate.context_window:
            return 'context_window_too_small'
        wanted_class = request.data_class
        if wanted_class and wanted_class.casefold() not in candidate.data_classes:
            # Data policy: a model never receives a class it was not declared for, even when
            # it is the only candidate left.
            return 'data_class_not_allowed:' + wanted_class[:40]
        if candidate.reliability < request.min_reliability:
            return 'reliability_below_requirement'
        deadline = request.deadline_ms
        if (
            deadline is not None
            and candidate.latency_hint_ms
            and candidate.latency_hint_ms > deadline
        ):
            return 'latency_hint_exceeds_deadline'
        budget = request.max_cost_usd
        if budget is not None and _step_cost(candidate, request) > budget:
            return 'cost_above_step_budget'
        risky = request.risk in _RISKY_STEPS
        if risky and candidate.is_downgrade and not policy.allow_downgrade_on_risk:
            return 'downgrade_not_allowed_for_risky_step'
        return ''

    def _rank_key(self, request: RoutingRequest):
        # Among eligible models only: declared priority, then cheaper, faster, more reliable;
        # the id breaks ties so the choice is deterministic.
        def key(candidate: ModelCandidate):
            return (
                -candidate.priority,
                _step_cost(candidate, request),
                candidate.latency_hint_ms,
                -candidate.reliability,
                candidate.id,
            )

        return key

    def route(
        self,
        request: RoutingRequest,
        session_id: str,
        current_provider: str = '',
        current_model: str = '',
    ) -> RoutingDecision:
        active = self.policy()
        allowed, _bucket, admit_reason = active.admits(session_id)

        def stay(reason: str, **extra) -> RoutingDecision:
            return RoutingDecision(
                action='keep',
                provider=current_provider,
                model=current_model,
                reason=reason,
                policy_version=active.version,
                **extra,
            )

        if not allowed:
            return stay(admit_reason)
        if request.step_kind not in active.step_kinds:
            return stay('step_kind_not_routed')

        rejections: dict[str, str] = {}
        qualified: list[ModelCandidate] = []
        for candidate in active.candidates:
            code = self._reject_reason(candidate, request, active)
            if code:
                rejections[candidate.id] = code
            else:
                qualified.append(candidate)
        considered = len(active.candidates)

        if not qualified:
            # Nobody qualifies: keep the user's own model rather than lower the bar.
            return stay('no_eligible_model', rejected=rejections, considered=considered)

        best = min(qualified, key=self._rank_key(request))
        on_it_already = (
            best.provider == (current_provider or '').casefold() and best.model == current_model
        )
        return RoutingDecision(
            action='keep' if on_it_already else 'route',
            provider=best.provider,
            model=best.model,
            rule_id=best.id,
            reason='already_on_best_model' if on_it_already else 'best_eligible',
            estimated_cost_usd=_step_cost(best, request),
            rejected=rejections,
            considered=considered,
            policy_version=active.version,
        )


def requirements_for(
    step_kind: str,
    *,
    needs_tools: bool = False,
    needs_vision: bool = False,
    needs_reasoning: bool = False,
) -> frozenset[str]:
    """Required capabilities taken from what the step REALLY needs, never from a model name."""
    wanted = (('tools', needs_tools), ('vision', needs_vision), ('reasoning', needs_reasoning))
    return frozenset(flag for flag, needed in wanted if needed)
