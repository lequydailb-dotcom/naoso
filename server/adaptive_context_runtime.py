"""Adaptive context sources for the API chat path (adaptive runtime, phase 8).

Three sources can each be switched on for a slice of sessions and each falls
back on its own: the structured conversation state, retrieved memory and a
lazily loaded skill. Whatever they contribute goes through ContextCompiler,
which does the final budgeting and records where every piece came from.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import context_compiler
import context_runtime
import limit_learner
import localefmt
import model_limits
from context_compiler import ContextItem, HeuristicTokenizer
from conversation_state import ConversationStateStore
from lazy_skill_runtime import LazySkillSource
from memory_index import MemoryIndex

PHASE8_POLICY_VERSION = 'adaptive-context-sources-v1'

# Settings key of each source, in the order the sources are tried.
_SOURCE_KEYS = (
    ('conversation_state', 'conversation_state_canary'),
    ('memory', 'memory_canary'),
    ('skill', 'lazy_skill_canary'),
)

# Settings field holding an API key, and the provider it unlocks.
_KEY_FIELDS = (
    ('openrouter_key', 'openrouter'),
    ('openai_api_key', 'openai'),
    ('gemini_api_key', 'gemini'),
    ('groq_api_key', 'groq'),
    ('deepseek_api_key', 'deepseek'),
    ('anthropic_api_key', 'anthropic'),
)

_TRANSCRIPT_CHARS = 1800


def stable_bucket(session_id: str, salt: str) -> int:
    seed = (salt + '|' + session_id).encode('utf-8', errors='replace')
    return int.from_bytes(hashlib.sha256(seed).digest()[:8], 'big') % 10_000


def _bounded(number, low, high):
    # Upper bound first, then lower: a NaN therefore ends up at `low`.
    return max(low, min(number, high))


@dataclass(frozen=True)
class FeaturePolicy:
    name: str
    version: str
    allocation_basis_points: int
    salt: str
    channels: tuple[str, ...]
    provider_kinds: tuple[str, ...]
    recent_messages: int = 6
    max_items: int = 6
    min_confidence: float = 0.38
    max_body_chars: int = 12000

    @classmethod
    def from_settings(cls, settings: dict, key: str) -> FeaturePolicy:
        # Operators edit these values by hand. A wrong type ("abc", "high") must
        # land on the safe default (allocation 0) instead of failing a chat turn.
        def whole(raw, fallback):
            try:
                return int(raw)
            except (TypeError, ValueError, OverflowError):
                return int(fallback)

        def real(raw, fallback):
            try:
                return float(raw)
            except (TypeError, ValueError, OverflowError):
                return float(fallback)

        section = (settings or {}).get('context_runtime') or {}
        if not isinstance(section, dict):
            section = {}
        cfg = section.get(key)
        if not isinstance(cfg, dict):
            cfg = {}
        default_tag = key + '-v1'
        share = whole(cfg.get('allocation_basis_points', 0) or 0, 0)
        return cls(
            name=key,
            version=str(cfg.get('policy_version') or default_tag),
            allocation_basis_points=_bounded(share, 0, 10_000),
            salt=str(cfg.get('salt') or default_tag),
            channels=tuple(map(str, cfg.get('channels') or ['dashboard'])),
            provider_kinds=tuple(map(str, cfg.get('provider_kinds') or ['api'])),
            recent_messages=_bounded(whole(cfg.get('recent_messages') or 6, 6), 2, 20),
            max_items=_bounded(whole(cfg.get('max_items') or 6, 6), 1, 12),
            min_confidence=_bounded(real(cfg.get('min_confidence') or 0.38, 0.38), 0.0, 1.0),
            max_body_chars=_bounded(whole(cfg.get('max_body_chars') or 12000, 12000), 1000, 40000),
        )

    def assigned(
        self, mode: str, session_id: str, channel: str, provider_kind: str
    ) -> tuple[bool, int, str]:
        slot = stable_bucket(session_id, self.salt)
        if mode not in ('canary', 'on'):
            why = 'mode_not_canary'
        elif slot >= self.allocation_basis_points:
            why = 'outside_allocation'
        elif channel not in self.channels:
            why = 'channel_not_allowed'
        elif provider_kind not in self.provider_kinds:
            why = 'provider_kind_not_allowed'
        else:
            return True, slot, 'assigned'
        return False, slot, why


@dataclass(frozen=True)
class AdaptiveContextPlan:
    action: str
    reason: str
    system_prompt: str = ''
    state_applied: bool = False
    memory_applied: bool = False
    skill_applied: bool = False
    feature_status: dict = field(default_factory=dict)
    compiler_report: dict = field(default_factory=dict)
    # What the user is told when action is "reject"; empty for every other action.
    rejection_message: str = ''
    # With `stable_system=True` the per-turn part (conversation state, recalled
    # memory, the chosen skill) is kept out of `system_prompt` and handed back
    # here, for the caller to put in front of the user message (#1329).
    turn_context: str = ''


def _declared_ceiling(cfg: dict, rule_id: str) -> dict | None:
    """Turn an operator-declared context ceiling into a soft compile budget."""
    try:
        reserve = max(int(cfg.get('reserved_output_tokens') or 0), 1)
        window = int(cfg.get('context_window') or 0)
        input_cap = int(cfg.get('max_input_tokens') or 0)
    except (TypeError, ValueError):
        return None
    if input_cap <= 0 and window > reserve:
        input_cap = window - reserve
    if input_cap <= 0:
        return None
    # rolling_tpm is set to the ceiling itself, so it never binds: the real
    # per-minute window of these plans is unknown and must not be guessed.
    return {
        'hard_input': input_cap,
        'rolling_tpm': input_cap + reserve,
        'reserved': reserve,
        'id': rule_id,
        'soft': True,
    }


class AdaptiveContextCanary:
    def __init__(
        self,
        state_dir: str | Path,
        registry,
        compiler,
        runtime: context_runtime.ObserveRuntime,
        settings_reader: Callable[[], dict],
    ):
        self.state = ConversationStateStore(state_dir)
        self.memory = MemoryIndex(state_dir)
        self.skills = LazySkillSource(registry)
        self.registry = registry
        self.compiler = compiler
        self.runtime = runtime
        self.settings_reader = settings_reader

    # Budgets ----------------------------------------------------------------

    @staticmethod
    def _subscription_quota(settings: dict) -> dict | None:
        """Compile budget for engines that run on a subscription (Claude Code, Codex).

        Subscriptions publish no tokens-per-minute figure, so `_quota` never
        finds one for them, and without this the whole phase would stay on the
        legacy path for anyone without an API key. Nothing commercial is
        inferred here: the ceiling comes only from what the operator declared in
        `context_runtime.subscription_context` (shipped with a default).
        """
        section = (settings or {}).get('context_runtime') or {}
        cfg = section.get('subscription_context')
        if not isinstance(cfg, dict):
            return None
        return _declared_ceiling(cfg, 'subscription-context')

    @staticmethod
    def _api_context_quota(settings: dict) -> dict | None:
        """Default compile budget for API-key engines when nothing else is known.

        `_quota` accepts only hand-declared limits and `model_limits.KNOWN_LIMITS`
        lists Groq alone, so OpenRouter, OpenAI, Gemini and Anthropic users who
        picked a saving level would otherwise stay on the full prompt while the
        page claims savings. The ceiling read from `context_runtime.api_context`
        is SOFT: going over it falls back to the old path and never rejects the
        user's turn on a number of our own.
        """
        section = (settings or {}).get('context_runtime') or {}
        cfg = section.get('api_context')
        if not isinstance(cfg, dict) or not cfg.get('enabled', True):
            return None
        return _declared_ceiling(cfg, 'api-context')

    @staticmethod
    def _learned_quota(settings: dict, provider: str, model: str) -> dict | None:
        """Budget built from a limit Naota learned from the provider's own errors.

        This is not a guess at commercial limits: it is the figure the provider
        just reported for this very account, which beats any lookup table. It
        exists because the old order was backwards: requiring a declared quota
        first meant savings switched off exactly when the account got throttled.
        Only limits usable as a per-request budget get here (tokens per minute,
        context window); `learned_token_limit` already drops request or daily caps.
        """
        section = (settings or {}).get('context_runtime') or {}
        cfg = section.get('learned_quota')
        if not isinstance(cfg, dict):
            cfg = {}
        if not cfg.get('enabled', True):
            return None
        learned = limit_learner.learned_token_limit(provider, model)
        if not learned:
            return None
        try:
            reserve = max(int(cfg.get('reserved_output_tokens') or 1200), 1)
            margin = float(cfg.get('safety_factor') or 0.85)
        except (TypeError, ValueError):
            return None
        margin = _bounded(margin, 0.1, 0.99)
        input_cap = int(learned.limit * margin) - reserve
        if input_cap <= 0:
            return None
        return {
            'hard_input': input_cap,
            'rolling_tpm': learned.limit,
            'reserved': reserve,
            'id': 'learned:' + str(learned.source),
        }

    @staticmethod
    def _quota(settings: dict, provider: str, model: str) -> dict | None:
        """Use the hard quota profiles the operator declared; never infer commercial limits."""
        section = (settings or {}).get('context_runtime') or {}
        declared = []
        for owner in ('context_sources', 'canary'):
            block = section.get(owner)
            if isinstance(block, dict):
                declared.extend(
                    p for p in (block.get('quota_profiles') or []) if isinstance(p, dict)
                )
        wanted_provider = str(provider or '').casefold()
        model_name = str(model or '')
        best_key = None
        best_rule = None
        for position, entry in enumerate(declared):
            if str(entry.get('provider') or '').casefold() != wanted_provider:
                continue
            glob = str(entry.get('model_pattern') or entry.get('model') or '')
            if not glob or not fnmatch.fnmatchcase(model_name, glob):
                continue
            try:
                reserve = max(int(entry.get('reserved_output_tokens') or 0), 1)
                input_cap = int(entry.get('max_input_tokens') or 0)
                window = int(entry.get('context_window') or 0)
                if input_cap <= 0 and window > reserve:
                    input_cap = window - reserve
                per_minute = int(entry.get('rolling_tpm') or 0)
            except (TypeError, ValueError):
                continue
            if input_cap <= 0 or per_minute <= 0:
                continue
            # Highest priority wins, then the longest pattern, then the earliest entry.
            rank = (int(entry.get('priority') or 0), len(glob), -position)
            if best_key is None or rank > best_key:
                best_key = rank
                best_rule = {
                    'hard_input': input_cap,
                    'rolling_tpm': per_minute,
                    'reserved': reserve,
                    'id': str(entry.get('id') or f'phase8-quota-{position + 1}'),
                }
        return best_rule

    def _pick_budget(self, settings: dict, provider: str, model: str, on_plan: bool):
        # Precedence: a hand-declared quota, then a limit learned from errors,
        # then our own declared ceilings. The operator's explicit choice comes
        # first; a learned figure is the provider talking about this account, so
        # it outranks any ceiling we wrote ourselves.
        budget = self._quota(settings, provider, model)
        if budget is None:
            budget = self._learned_quota(settings, provider, model)
        if budget is None and on_plan:
            budget = self._subscription_quota(settings)
        if budget is None and not on_plan:
            # Without this an API-key engine with no known limit would never
            # save anything. The default is soft: it shapes the compile only.
            budget = self._api_context_quota(settings)
        return budget

    def _configured_providers(self) -> tuple[str, ...]:
        """Providers the user has a key for, so the hint suggests real alternatives.

        Only whether a key exists is checked, never its value. The hint is an
        extra, so any failure quietly yields an empty tuple.
        """
        try:
            keys = (self.settings_reader() or {}).get('model') or {}
        except Exception:  # noqa: BLE001 - see docstring
            return ()
        return tuple(
            provider for slot, provider in _KEY_FIELDS if str(keys.get(slot) or '').strip()
        )

    # Context items ----------------------------------------------------------

    @staticmethod
    def _recent_item(session_id: str, messages: list[dict], count: int) -> ContextItem | None:
        window = [
            m for m in messages if m.get('role') in ('user', 'assistant') and m.get('content')
        ]
        # The current user message is already a required item of the compiler.
        if window and window[-1].get('role') == 'user':
            window.pop()
        window = window[-count:]
        if not window:
            return None
        rows = []
        for entry in window:
            rows.append(
                {
                    'role': str(entry['role']),
                    'content': str(entry['content'])[:_TRANSCRIPT_CHARS],
                    'source_ref': f'session:{session_id}:message:{int(entry.get("id") or 0)}',
                }
            )
        body = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        text = 'Recent transcript window:\n' + body
        fingerprint = hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest()
        return ContextItem(
            id='recent_transcript',
            kind='recent_transcript',
            content=text,
            source_ref=f'transcript:{session_id}:{fingerprint}',
            token_cost=HeuristicTokenizer('state', 'recent').count_text(text),
            relevance=1.0,
            confidence=1.0,
            authority=1.0,
            freshness=1.0,
            required=True,
            trust='transcript',
        )

    def _add_state(self, session_id, brain, messages, policy, items, info):
        """Project the conversation state.

        Returns `(snapshot, applied)`. The snapshot is kept even when a later
        step fails, so memory retrieval can still use its query terms.
        """
        snapshot = None
        try:
            snapshot = self.state.rebuild(session_id, brain, messages)
            items.append(snapshot.context_item())
            tail = self._recent_item(session_id, messages, policy.recent_messages)
            if tail:
                items.append(tail)
            info.update({'applied': True, 'reason': 'projected', 'revision': snapshot.revision})
        except Exception as exc:  # noqa: BLE001 - one source failing only drops that source
            info['reason'] = 'projection_error:' + type(exc).__name__
            return snapshot, False
        return snapshot, True

    def _add_memory(self, brain, objective, snapshot, policy, items, info) -> bool:
        try:
            terms = snapshot.query_terms() if snapshot else []
            hits = self.memory.retrieve(
                brain,
                objective,
                active_state=terms,
                limit=policy.max_items,
                min_confidence=policy.min_confidence,
            )
            info.update(
                {
                    'confidence': hits.confidence,
                    'coverage': hits.coverage,
                    'widened': hits.widened,
                    'stages': list(hits.stages),
                    'revision': hits.index_revision,
                    'record_count': len(hits.records),
                    'conflict_count': len(hits.conflicts),
                }
            )
            if hits.fallback_required:
                info['reason'] = hits.fallback_reason
                return False
            items.extend(hits.context_items())
            info.update({'applied': True, 'reason': 'retrieved'})
            return True
        except Exception as exc:  # noqa: BLE001 - one source failing only drops that source
            info['reason'] = 'retrieval_error:' + type(exc).__name__
            return False

    def _add_skill(self, brain, objective, session_id, policy, on_plan, items, info) -> bool:
        try:
            # The language comes from settings, not from the message just typed.
            # Skill scoring matches words, so descriptions should share the
            # question's language; but detecting it per turn would change the
            # manifest every message and keep rebuilding the cache and registry.
            # A wrong guess only scores the skill too low and falls back to the
            # full router: a few tokens lost, never a wrong answer.
            try:
                skill_lang = localefmt.ngon_ngu_tra_loi()
            except Exception:  # noqa: BLE001 - no language means the original descriptions
                skill_lang = ''
            # Owner-tuned routing descriptions are for API engines only. CLI
            # engines read .claude/skills themselves, and one turn must not see
            # two descriptions of the same skill.
            overlay = getattr(self, 'routing_descriptions', None)
            custom = overlay(brain) if overlay and not on_plan else None
            choice = self.skills.resolve(
                brain,
                objective,
                max_body_chars=policy.max_body_chars,
                lang=skill_lang,
                descriptions=custom,
                session_key=str(session_id or ''),
            )
            info.update(
                {
                    'reason': choice.reason,
                    'score': choice.score,
                    'runner_up_score': choice.runner_up_score,
                    'capability_id': choice.capability_id,
                    'slug': choice.slug,
                    'revision': choice.registry_revision,
                }
            )
            if choice.action not in ('load', 'none'):
                return False
            if choice.context_item:
                items.append(choice.context_item)
            info['applied'] = True
            return True
        except Exception as exc:  # noqa: BLE001 - one source failing only drops that source
            info['reason'] = 'skill_error:' + type(exc).__name__
            return False

    def _over_budget_plan(self, report, budget, on_plan, provider, model, status):
        """Decide what a capsule refused by the compiler turns into."""

        def fallback(why: str) -> AdaptiveContextPlan:
            return AdaptiveContextPlan('legacy', why, feature_status=status, compiler_report=report)

        # Falling back is the wrong way round when the cause is the budget: the
        # legacy path sends the whole CLAUDE.md plus MEMORY.md, bigger than what
        # was just refused, and the provider would answer with a confusing limit
        # error. This is the case that blocked Naota on a 12,000 TPM Groq plan
        # with a 21,446-token turn.
        quota_reason = context_compiler.quota_block_reason(report)
        if not quota_reason:
            return fallback('compiler_rejected')
        # A soft budget is our own number, not the provider's. Exceeding it sends
        # the turn down the old path; it is never grounds for refusing the user.
        if budget.get('soft') and not on_plan:
            return fallback('self_declared_soft_over_budget')
        if on_plan:
            # Same for subscription engines: the ceiling there is one we declared
            # in subscription_context. Refusing turns over it would let one low
            # setting silently kill the Claude Code path; only the provider may say no.
            return fallback('subscription_soft_over_budget')
        needed = int(report.get('estimated_input_tokens') or 0) + int(
            report.get('reserved_output_tokens') or 0
        )
        lead = localefmt.chu(
            'Naota chưa gửi request vì biết trước là sẽ vượt hạn mức. ',
            'Naota did not send the request because it would exceed the limit. ',
        )
        hint = model_limits.blocked_hint(provider, model, needed, self._configured_providers())
        return AdaptiveContextPlan(
            'reject',
            quota_reason,
            feature_status=status,
            compiler_report=report,
            rejection_message=lead + hint,
        )

    # Entry point ------------------------------------------------------------

    def prepare(
        self,
        trace: context_runtime.TurnTrace | None,
        objective: str,
        brain: str | Path,
        session_id: str,
        messages: list[dict],
        channel: str,
        provider: str,
        model: str,
        provider_kind: str,
        base_prompt_builder: Callable[[bool, bool], str],
        stable_system: bool = False,
        lang: str = '',
    ) -> AdaptiveContextPlan:
        """Build the compiled context for one turn, or say why the legacy path applies.

        `stable_system` (#1329): the lane sends the system prompt as one cached
        block, so `system_prompt` must stay identical across new chats and the
        changing part comes back in `turn_context`.

        `lang` (2026-11-15): a pinned reply language, "" to follow the person.
        The API lane's small base carries no language block, so without this a
        language chosen in Settings never reached a compiled capsule.
        """
        # Last line of defence: any error outside the per-source guards
        # (compile, settings, trace events...) yields legacy, never a broken turn.
        try:
            return self._prepare(
                trace,
                objective,
                brain,
                session_id,
                messages,
                channel,
                provider,
                model,
                provider_kind,
                base_prompt_builder,
                stable_system,
                lang,
            )
        except Exception as exc:  # noqa: BLE001 - every turn must be able to fall back
            return AdaptiveContextPlan('legacy', 'prepare_error:' + type(exc).__name__)

    def _prepare(
        self,
        trace: context_runtime.TurnTrace | None,
        objective: str,
        brain: str | Path,
        session_id: str,
        messages: list[dict],
        channel: str,
        provider: str,
        model: str,
        provider_kind: str,
        base_prompt_builder: Callable[[bool, bool], str],
        stable_system: bool = False,
        lang: str = '',
    ) -> AdaptiveContextPlan:
        try:
            conf = self.settings_reader() or {}
        except Exception:  # noqa: BLE001 - unreadable settings fall back to legacy
            conf = {}
        mode = str((conf.get('context_runtime') or {}).get('mode') or 'off').casefold()
        rules = {}
        per_source = {}
        wanted = {}
        for source, key in _SOURCE_KEYS:
            rule = FeaturePolicy.from_settings(conf, key)
            on, slot, why = rule.assigned(mode, session_id, channel, provider_kind)
            rules[source] = rule
            wanted[source] = on
            per_source[source] = {
                'assigned': on,
                'applied': False,
                'reason': why,
                'bucket': slot,
                'policy_version': rule.version,
            }
        if not any(wanted.values()):
            return AdaptiveContextPlan('legacy', 'no_phase8_assignment', feature_status=per_source)

        on_plan = str(provider_kind or '').strip().casefold() in ('cli', 'oauth')
        budget = self._pick_budget(conf, provider, model, on_plan)
        if budget is None:
            for info in per_source.values():
                if info['assigned']:
                    info['reason'] = 'hard_quota_unknown'
            return AdaptiveContextPlan('legacy', 'hard_quota_unknown', feature_status=per_source)

        brain = Path(brain).resolve()
        pieces: list[ContextItem] = []
        snapshot = None
        used_state = False
        if wanted['conversation_state']:
            snapshot, used_state = self._add_state(
                session_id,
                brain,
                messages,
                rules['conversation_state'],
                pieces,
                per_source['conversation_state'],
            )
        used_memory = wanted['memory'] and self._add_memory(
            brain, objective, snapshot, rules['memory'], pieces, per_source['memory']
        )
        used_skill = wanted['skill'] and self._add_skill(
            brain, objective, session_id, rules['skill'], on_plan, pieces, per_source['skill']
        )
        if not (used_state or used_memory or used_skill):
            return AdaptiveContextPlan(
                'legacy', 'all_assigned_sources_fell_back', feature_status=per_source
            )

        # Sources that were not applied stay in the legacy base on their own.
        # The skill router always stays in the base: it now only lists skill
        # names (a short, stable list), and the skill source merely preloads the
        # body of a skill it is sure about.
        memory_in_base = not used_memory
        base_text = base_prompt_builder(memory_in_base, True)
        base = ContextItem(
            id='source_fallback_contract',
            kind='source_fallback_contract',
            content=base_text,
            source_ref='naota:legacy-base:memory=' + str(memory_in_base).lower() + ':skills=true',
            token_cost=HeuristicTokenizer(provider, model).count_text(base_text),
            relevance=1.0,
            confidence=1.0,
            authority=1.0,
            freshness=1.0,
            required=True,
            trust='system',
        )
        if trace:
            task_id, step_id = trace.task_id, trace.step_id
        else:
            task_id = 'phase8-' + hashlib.sha256(session_id.encode()).hexdigest()[:16]
            step_id = 'context'
        request = context_compiler.CompileRequest(
            task_id=task_id,
            step_id=step_id,
            objective=objective,
            brain=str(brain),
            channel=channel,
            provider=provider,
            model=model,
            model_kind=provider_kind,
            rolling_tpm_remaining=budget['rolling_tpm'],
            hard_max_input_tokens=budget['hard_input'],
            reserved_output_tokens=budget['reserved'],
            execution_mode='canary',
            context_items=tuple([base, *pieces]),
            stable_system=bool(stable_system),
            stable_context_ids=(base.id,),
            lang=str(lang or ''),
        )
        no_tools = {'selected': [], 'selected_count': 0, 'candidate_count': 0, 'miss_class': ''}
        outcome = self.compiler.compile_canary(request, no_tools)
        report = outcome.trace_report

        def fallback(why: str) -> AdaptiveContextPlan:
            return AdaptiveContextPlan(
                'legacy', why, feature_status=per_source, compiler_report=report
            )

        if outcome.status != 'compiled' or outcome.capsule is None:
            return self._over_budget_plan(report, budget, on_plan, provider, model, per_source)

        must_have = {base.id}
        if used_state:
            must_have.add('conversation_state')
            if any(item.id == 'recent_transcript' for item in pieces):
                must_have.add('recent_transcript')
        if not must_have.issubset(set(report.get('selected_context_ids') or [])):
            return fallback('required_source_dropped')

        capsule = outcome.capsule
        system_text = ''
        for message in capsule.rendered_request.get('messages') or []:
            if message.get('role') == 'system':
                system_text = str(message.get('content') or '')
                break
        if not system_text:
            return fallback('compiled_system_missing')
        per_turn = ''
        if stable_system and capsule.stable_system:
            # #1329: return the part that stays the same across new chats; the
            # rest travels with the user message.
            system_text = capsule.stable_system
            per_turn = capsule.turn_context

        if trace:
            self._note_sources_path(trace, report, budget, used_state, used_memory, used_skill)
        return AdaptiveContextPlan(
            'use',
            'compiled',
            system_prompt=system_text,
            state_applied=used_state,
            memory_applied=used_memory,
            skill_applied=used_skill,
            feature_status=per_source,
            compiler_report=report,
            turn_context=per_turn,
        )

    def _note_sources_path(self, trace, report, budget, used_state, used_memory, used_skill):
        # Pin the path name. Unpinned, this turn would still count as "legacy"
        # and the token savings page could not tell a saving turn from one that
        # sent the whole CLAUDE.md, which is the one number users look at.
        try:
            self.runtime.pin_execution_path(
                trace, 'sources', None, PHASE8_POLICY_VERSION, 'context_sources'
            )
        except Exception:  # noqa: BLE001 - a failed pin must not break the chat turn
            pass
        self.runtime.record_runtime_event(
            trace,
            'context_sources.canary',
            {
                'policy_version': PHASE8_POLICY_VERSION,
                'state_applied': used_state,
                'memory_applied': used_memory,
                'skill_applied': used_skill,
                'estimated_input_tokens': int(report.get('estimated_input_tokens') or 0),
                'source_count': int(report.get('source_count') or 0),
                'quota_rule_id': budget['id'],
            },
        )
