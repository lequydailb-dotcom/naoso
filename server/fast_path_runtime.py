"""Fast path canary (phase 5): prepare ONE plain chat model call, or say why not.

This module discovers no tools, runs none, reads no memory or history and never replays on its
own. Every decision is pinned to the task. Without proof that the turn is safe, or without a
known hard quota, the turn goes back to the legacy path before any model call is made."""

from __future__ import annotations

import fnmatch
import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Callable, Optional

import capability_resolver
import context_compiler
import context_runtime
import lang as lang_mod
import lang_registry
import lexicon
import localefmt

CANARY_POLICY_VERSION = 'fast-path-canary-v1'


def _norm(value: str) -> str:
    """Casefold, strip diacritics and squeeze whitespace. NFKD leaves "đ" (U+0111) whole, so it is
    mapped by hand: otherwise no ASCII deny pattern with a "d" ("dinh kem", "dat lich", "dang
    bai") would ever match real Vietnamese, a classifier hole a test once proved."""
    plain = str(value or '').replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFKD', plain.casefold())
    stripped = ''.join(char for char in decomposed if not unicodedata.combining(char))
    return ' '.join(stripped.split())


def stable_bucket(session_id: str, salt: str, buckets: int = 10_000) -> int:
    """Deterministic bucket of a session in [0, buckets) for the canary allocation."""
    seed = f'{salt or CANARY_POLICY_VERSION}|{session_id or ""}'
    digest = hashlib.sha256(seed.encode('utf-8', errors='replace')).digest()
    return int.from_bytes(digest[:8], 'big') % max(1, int(buckets or 10_000))


# Pure small talk ("chào em", "cảm ơn em nhé", "hi Naota") takes the fast path on every engine at
# every saving level: a greeting costs ~48k tokens on Claude Code's full path and a few hundred
# here. The match is strict: EVERY word must be a greeting, a thanks or an address or particle
# word, so "chào em, doanh thu hôm nay?" or "ok làm đi" never qualifies. "ok" is left out because
# people use it to say "go ahead".
_GREETINGS = r'xin chao|chao|hello|helo|hi|hey|alo|good morning|good afternoon|good evening'
_THANKS = r'cam on|thanks|thank you|thank u|thank|thx|tks|many thanks'
_FILLERS = (
    r'em|anh|chi|ban|minh|naota|a|nhe|nha|nhieu|lam|oi|ha|ca nha|rat|very much|so much|'
    r'buoi sang|buoi chieu|buoi toi'
)
_ONLY_SMALL_TALK = re.compile(rf'^(?:(?:{_GREETINGS}|{_THANKS}|{_FILLERS})\b\s*)+$')
_HAS_GREETING_OR_THANKS = re.compile(rf'\b(?:{_GREETINGS}|{_THANKS})\b')
SMALL_TALK_MAX_CHARS = 60


def is_small_talk(text: str) -> bool:
    """True when the whole message is a greeting or a thanks and nothing else."""
    message = str(text or '').strip()
    if not message or len(message) > SMALL_TALK_MAX_CHARS:
        return False
    words = ' '.join(re.sub(r'[^a-z0-9\s]', ' ', _norm(message)).split())
    if not words:
        return False
    return bool(_ONLY_SMALL_TALK.match(words) and _HAS_GREETING_OR_THANKS.search(words))


@dataclass(frozen=True)
class IntentDecision:
    eligible: bool  # True only when the message may take the fast path
    intent_class: str  # which pattern family decided, or a fixed label such as "empty"
    reason: str  # short machine code recorded in the trace
    confidence: float  # how sure the gate is, from 0 to 1


class FastIntentClassifier:
    """Deliberately conservative gate: a false negative only costs the legacy path, a false
    positive is the dangerous kind.

    The DENY and ALLOW patterns live in `server/lexicon/<code>.py`, one set per language. No copy
    is kept here: two copies of one safety rule drift apart, and the forgotten one lets things
    through without a sound."""

    def classify(
        self, objective: str, has_attachments: bool = False, max_chars: int = 12_000, lang: str = ''
    ) -> IntentDecision:
        message = str(objective or '').strip()
        if not message:
            return IntentDecision(False, 'empty', 'empty_objective', 1.0)
        if has_attachments:
            return IntentDecision(False, 'attachment', 'attachment_present', 1.0)
        if len(message) > max(1, int(max_chars or 12_000)):
            return IntentDecision(False, 'oversized', 'objective_too_large', 1.0)
        # The lexicon of the language the user WRITES in, not the one Naota answers in: this gate
        # reads the question. A `lang` from the caller (who knows the session) beats detection.
        code = lang_registry.chuan_hoa(lang) or lang_mod.detect(message)[0]
        words = lexicon.get(code)
        folded = _norm(message)
        if words is None:
            return self._unknown_language(folded, code)
        denied = next(((label, rx) for label, rx in words.DENY if rx.search(folded)), None)
        if denied:
            return IntentDecision(False, denied[0], f'requires_{denied[0]}', 0.98)
        allowed = next((label for label, rx in words.ALLOW if rx.search(folded)), None)
        if allowed:
            return IntentDecision(True, allowed, 'self_contained_chat', 0.92)
        return IntentDecision(False, 'uncertain', 'intent_uncertain', 0.65)

    @staticmethod
    def _unknown_language(folded: str, code: str) -> IntentDecision:
        """No lexicon for this text: a language without one ("สรุปยอดขายวันนี้"), or text too
        short to detect ("summarize my orders" has no stopword).

        Every lexicon's DENY still runs, since DENY is the safe direction: a false hit costs a full
        turn, a miss lets the model invent numbers, and a few dozen compiled patterns take
        microseconds. ALLOW never runs: letting a message through claims it is understood, which
        cannot be true while its language is unknown."""
        for lexicon_code in lexicon.ma_list():
            module = lexicon.get(lexicon_code)
            for label, rx in module.DENY if module else ():
                if rx.search(folded):
                    return IntentDecision(
                        False, label, f'requires_{label}_via_{lexicon_code}', 0.95
                    )
        return IntentDecision(False, 'lang_unknown', f'no_lexicon_for_{code or "undetected"}', 0.9)


@dataclass(frozen=True)
class QuotaRule:
    provider: str  # lowercase provider id, or "*" for the built-in rules
    model_pattern: str  # fnmatch pattern, matched casefolded
    rolling_tpm: int  # tokens allowed inside one rolling window
    hard_max_input_tokens: int  # input ceiling the capsule must fit under
    reserved_output_tokens: int  # output held back from the window for the answer
    window_seconds: int  # length of the rolling window, 1 to 3600
    priority: int  # higher wins when several rules match
    rule_id: str  # name shown in traces


# Budget of a small-talk capsule when the engine has no quota rule (a subscription without
# `subscription_context`). Generous on purpose: the capsule is about 1k tokens and the rule only
# keeps the compiler's preflight honest; it never turns a greeting away.
SMALL_TALK_RULE = QuotaRule(
    provider='*',
    model_pattern='*',
    rolling_tpm=1_000_000,
    hard_max_input_tokens=32_000,
    reserved_output_tokens=1_024,
    window_seconds=60,
    priority=-2,
    rule_id='small-talk',
)


def _clamp(value, low, high):
    return max(low, min(value, high))


def _input_ceiling(entry: dict, reserved: int) -> int:
    """`max_input_tokens`, else the context window minus the reserved output when that is larger."""
    ceiling = int(entry.get('max_input_tokens') or 0)
    window = int(entry.get('context_window') or 0)
    if ceiling <= 0 and window > reserved:
        return window - reserved
    return ceiling


def _quota_rule_from(entry: dict, index: int) -> Optional[QuotaRule]:
    """One `quota_profiles` entry as a rule, None when it is malformed or incomplete."""
    try:
        reserved = max(1, int(entry.get('reserved_output_tokens') or 0))
        ceiling = _input_ceiling(entry, reserved)
        rolling = int(entry.get('rolling_tpm') or 0)
    except (TypeError, ValueError):
        return None
    provider = str(entry.get('provider') or '').strip().lower()
    pattern = str(entry.get('model_pattern') or entry.get('model') or '').strip()
    if not (provider and pattern) or rolling <= 0 or ceiling <= 0:
        return None
    return QuotaRule(
        provider=provider,
        model_pattern=pattern,
        rolling_tpm=rolling,
        hard_max_input_tokens=ceiling,
        reserved_output_tokens=reserved,
        window_seconds=_clamp(int(entry.get('window_seconds') or 60), 1, 3600),
        priority=int(entry.get('priority') or 0),
        rule_id=str(entry.get('id') or f'quota-rule-{index + 1}')[:120],
    )


@dataclass(frozen=True)
class CanaryPolicy:
    mode: str  # "canary" or "on" open the gates; anything else keeps them shut
    allocation_basis_points: int  # share of sessions let in, out of 10 000
    salt: str  # mixed into the session hash that picks the bucket
    channels: tuple[str, ...]  # channels allowed on the fast path
    provider_kinds: tuple[str, ...]  # engine kinds allowed ("api", "cli", "oauth")
    registry_max_age_seconds: int  # an older tool inventory sends the turn to legacy
    estimator_safety_factor: float  # multiplier on the token estimate, 1 to 3
    max_objective_chars: int  # longer messages never go fast
    min_resolver_score: float  # a capability scoring this high means the turn may need tools
    rules: tuple[QuotaRule, ...]  # quota rules from `quota_profiles`
    version: str  # policy version pinned into the trace

    @classmethod
    def from_settings(cls, settings: dict) -> 'CanaryPolicy':
        runtime = (settings or {}).get('context_runtime') or {}
        canary = runtime.get('canary')
        if not isinstance(canary, dict):
            canary = {}
        basis_points = canary.get('allocation_basis_points')
        if basis_points is None:
            try:
                basis_points = round(float(canary.get('percent') or 0) * 100)
            except (TypeError, ValueError):
                basis_points = 0
        parsed = []
        for index, entry in enumerate(canary.get('quota_profiles') or []):
            if isinstance(entry, dict):
                rule = _quota_rule_from(entry, index)
                if rule is not None:
                    parsed.append(rule)
        safety = float(canary.get('estimator_safety_factor') or 1.35)
        min_score = float(canary.get('min_resolver_score') or 0.45)
        return cls(
            mode=str(runtime.get('mode') or 'off').lower(),
            allocation_basis_points=_clamp(int(basis_points or 0), 0, 10_000),
            salt=str(canary.get('salt') or CANARY_POLICY_VERSION),
            channels=tuple(map(str, canary.get('channels') or ['dashboard'])),
            provider_kinds=tuple(map(str, canary.get('provider_kinds') or ['api'])),
            registry_max_age_seconds=max(1, int(canary.get('registry_max_age_seconds') or 900)),
            estimator_safety_factor=_clamp(safety, 1.0, 3.0),
            max_objective_chars=max(100, int(canary.get('max_objective_chars') or 12_000)),
            min_resolver_score=_clamp(min_score, 0.0, 1.0),
            rules=tuple(parsed),
            version=str(canary.get('policy_version') or CANARY_POLICY_VERSION),
        )

    @staticmethod
    def _subscription_rule(settings: dict) -> Optional[QuotaRule]:
        """Compile budget for subscription engines, read from `subscription_context`.

        Plans publish no token quota, so `quota_rule` is always None for them and the fast path
        would stay closed for good; that is why the top saving level was only a name for ChatGPT
        plan users. The number is a context ceiling the operator states, not a commercial quota,
        and nothing is refused with it: over the ceiling the compiler answers not-fast and the
        turn takes the normal path."""
        declared = ((settings or {}).get('context_runtime') or {}).get('subscription_context')
        if not isinstance(declared, dict):
            return None
        try:
            reserved = max(1, int(declared.get('reserved_output_tokens') or 0))
            window = int(declared.get('context_window') or 0)
            ceiling = int(declared.get('max_input_tokens') or 0)
        except (TypeError, ValueError):
            return None
        if ceiling <= 0 and window > reserved:
            ceiling = window - reserved
        if ceiling <= 0:
            return None
        return QuotaRule(
            provider='*',
            model_pattern='*',
            rolling_tpm=ceiling + reserved,
            hard_max_input_tokens=ceiling,
            reserved_output_tokens=reserved,
            window_seconds=60,
            priority=-1,
            rule_id='subscription-context',
        )

    def quota_rule(self, provider: str, model: str) -> Optional[QuotaRule]:
        # Both sides casefolded: "LLAMA-3" must hit a "llama-*" rule, not fall to a "*" catch-all
        # with a different quota.
        wanted_provider = str(provider or '').lower()
        model_name = str(model or '').casefold()
        fitting = [
            rule
            for rule in self.rules
            if rule.provider == wanted_provider
            and fnmatch.fnmatchcase(model_name, rule.model_pattern.casefold())
        ]
        if not fitting:
            return None
        return min(
            fitting, key=lambda rule: (-rule.priority, -len(rule.model_pattern), rule.rule_id)
        )


@dataclass(frozen=True)
class FastPathPlan:
    action: str  # "execute", "legacy" or "reject"
    reason: str  # machine code of the decision
    execution_path: str  # path pinned on the task: "fast" or "legacy"
    bucket: Optional[int] = None  # canary bucket of the session, when known
    messages: tuple[dict, ...] = ()  # the capsule's messages, only for "execute"
    reservation_id: str = ''  # quota reservation to settle after the call
    capsule_hash: str = ''  # identity of the compiled capsule
    estimated_input_tokens: int = 0  # compiler's estimate
    reserved_input_tokens: int = 0  # the estimate after the safety factor
    reserved_output_tokens: int = 0  # output held back by the quota rule
    policy_version: str = CANARY_POLICY_VERSION  # policy that made the decision
    rejection_message: str = ''  # what the user sees on "reject", in their language


_OVER_CONTEXT = (
    'Request này vượt ngân sách context đã xác minh của model hiện tại. '
    'Naota chưa gửi request; bạn hãy rút gọn nội dung hoặc đổi model/provider.',
    'This request exceeds the verified context budget of the current model. '
    'Naota did not send it; shorten the content or switch model/provider.',
)
_NEAR_LIMIT = (
    'Request này quá sát hard limit của model sau khi cộng biên an toàn. '
    'Naota chưa gửi request; bạn hãy rút gọn nội dung hoặc đổi model/provider.',
    "This request is too close to the model's hard limit once the safety margin is added. "
    'Naota did not send it; shorten the content or switch model/provider.',
)
_QUOTA_SPENT = (
    'Model hiện tại đã hết ngân sách token trong cửa sổ quota. '
    'Naota chưa gửi request; bạn chờ hết cửa sổ hoặc đổi model/provider.',
    'The current model has used up its token budget for this quota window. '
    'Naota did not send the request; wait for the window to reset or switch model/provider.',
)

_GATED_MODES = ('canary', 'on')
_PLAN_KINDS = ('cli', 'oauth')


def _float_or_zero(value) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _top_score(ranked) -> float:
    """Highest score among the ranked candidates, 0.0 when none or when a score is unreadable."""
    try:
        return max((float(item.get('score') or 0.0) for item in ranked), default=0.0)
    except (TypeError, ValueError):
        return 0.0


class FastPathCanary:
    def __init__(
        self,
        registry,
        resolver,
        compiler,
        runtime,
        settings_reader: Callable[[], dict],
        classifier: FastIntentClassifier | None = None,
    ):
        self.registry = registry
        self.resolver = resolver
        self.compiler = compiler
        self.runtime = runtime
        self.settings_reader = settings_reader
        self.classifier = classifier or FastIntentClassifier()

    def _legacy(
        self,
        trace: context_runtime.TurnTrace | None,
        policy: CanaryPolicy,
        bucket: Optional[int],
        reason: str,
    ) -> FastPathPlan:
        path = 'legacy'
        if trace:
            path = self.runtime.pin_execution_path(trace, 'legacy', bucket, policy.version, reason)
        return FastPathPlan('legacy', reason, path, bucket=bucket, policy_version=policy.version)

    def _policy(self) -> CanaryPolicy:
        try:
            return CanaryPolicy.from_settings(self.settings_reader() or {})
        except Exception:
            return CanaryPolicy.from_settings({})

    @staticmethod
    def _gate_refusal(policy: CanaryPolicy, bucket: int, channel: str, provider_kind: str) -> str:
        """Why the saving-level gates keep this turn off the fast path, "" when they let it on."""
        gates = (
            (policy.mode in _GATED_MODES, 'mode_not_canary'),
            (bucket < policy.allocation_basis_points, 'outside_allocation'),
            (channel in policy.channels, 'channel_not_allowed'),
            (provider_kind in policy.provider_kinds, 'provider_kind_not_allowed'),
        )
        return next((reason for opened, reason in gates if not opened), '')

    def _rule_for(self, policy, provider, model, provider_kind, small_talk) -> Optional[QuotaRule]:
        found = policy.quota_rule(provider, model)
        if found is None and str(provider_kind or '') in _PLAN_KINDS:
            found = policy._subscription_rule(self.settings_reader() or {})
        if found is None and small_talk:
            return SMALL_TALK_RULE
        return found

    def prepare(
        self,
        trace: context_runtime.TurnTrace | None,
        objective: str,
        brain: str,
        channel: str,
        provider: str,
        model: str,
        provider_kind: str,
        has_attachments: bool = False,
        lang: str = '',
        lang_tra_loi: str = '',
    ) -> FastPathPlan:
        """Plan one turn. `lang` is the language of the QUESTION (it picks the gate's lexicon);
        `lang_tra_loi` is the language Naota must ANSWER in (it goes into the output contract).
        They differ when the user pins a reply language, and mixing them up was a measured bug:
        a Vietnamese question scored with the English lexicon."""
        policy = self._policy()
        if not trace:
            return FastPathPlan('legacy', 'trace_unavailable', 'legacy')
        bucket = stable_bucket(trace.session_id, policy.salt)
        # Small talk skips the saving-level gates, the language-based intent classifier (a short
        # greeting is too short to detect) and the capability resolver (a greeting needs no tool).
        # The quota and the compiler's preflight still apply.
        small_talk = is_small_talk(objective) and not has_attachments
        if not small_talk:
            refusal = self._gate_refusal(policy, bucket, channel, provider_kind)
            if refusal:
                return self._legacy(trace, policy, bucket, refusal)
        quota = self._rule_for(policy, provider, model, provider_kind, small_talk)
        if quota is None:
            return self._legacy(trace, policy, bucket, 'hard_quota_unknown')
        turn = _Turn(
            trace,
            policy,
            bucket,
            quota,
            objective,
            brain,
            channel,
            provider,
            model,
            provider_kind,
            lang_tra_loi,
        )
        if small_talk:
            self.runtime.record_runtime_event(
                trace, 'fast_path.small_talk', {'chars': len(objective)}
            )
            return self._admit_capsule(turn, dict(_NO_CAPABILITY))

        limit = policy.max_objective_chars
        verdict = self.classifier.classify(
            objective, has_attachments=has_attachments, max_chars=limit, lang=lang
        )
        if not verdict.eligible:
            return self._legacy(trace, policy, bucket, verdict.reason)
        stale = self._registry_refusal(trace, policy, brain)
        if stale:
            return self._legacy(trace, policy, bucket, stale)
        actor = capability_resolver.ActorPolicy(mode='full', channel=channel)
        matches = self.resolver.resolve(objective, brain, actor)
        refusal = self._capability_refusal(trace, policy, matches, verdict)
        if refusal:
            return self._legacy(trace, policy, bucket, refusal)
        return self._admit_capsule(turn, matches)

    def _registry_refusal(self, trace, policy: CanaryPolicy, brain: str) -> str:
        status = self.registry.inventory_status(brain)
        age = status.get('age_seconds')
        if not status.get('ready') or age is None or age > policy.registry_max_age_seconds:
            return 'registry_stale'
        if status.get('revision') != trace.registry_revision:
            return 'registry_revision_changed'
        return ''

    def _capability_refusal(self, trace, policy: CanaryPolicy, matches: dict, verdict) -> str:
        """Why the resolver's answer sends the turn to the full path, "" when it may go fast.

        The test is the HIGHEST SCORE after ranking and filtering, not `candidate_count`. That count
        is text hits before scoring and permission filters; with a few hundred MCP tools (Gmail,
        Drive, Calendar, ads...) nearly every Vietnamese sentence hits one through a common word,
        so the top saving level never ran the more sources were connected (it never once showed
        "Tức thì"), while dev machines with empty tool stores stayed green. A near miss yields to
        the full path; a stray word hit is no reason to. Filtered capabilities are ignored too: the
        full path could not call them either.

        Skills and workflows are not tool schemas, so the resolver drops them from `ranked` by KIND;
        their best such score is checked separately, or naming one's own workflow ("dùng workflow
        viết bài chuyên sâu") went fast, where neither the skill router nor the workflow runner
        exists. Other block reasons (permission, health, side effect) are left out on purpose."""
        best = _top_score(matches.get('ranked') or [])
        kind_blocked = _float_or_zero((matches.get('blocked_best') or {}).get('capability_kind'))
        event = {
            'policy_version': matches.get('policy_version') or '',
            'registry_revision': matches.get('registry_revision') or '',
            'candidate_count': matches.get('candidate_count', 0),
            'selected_count': matches.get('selected_count', 0),
            'top_score': round(best, 6),
            'blocked_kind_score': round(kind_blocked, 6),
            'min_resolver_score': policy.min_resolver_score,
            'miss_class': matches.get('miss_class') or '',
            'intent_class': verdict.intent_class,
            'intent_confidence': verdict.confidence,
        }
        self.runtime.record_runtime_event(trace, 'resolver.canary', event)
        if int(matches.get('selected_count') or 0) > 0:
            return 'capability_selected'
        if best >= policy.min_resolver_score:
            return 'capability_ambiguous'
        if kind_blocked >= policy.min_resolver_score:
            return 'capability_kind_blocked'
        return ''

    def _compile(self, turn: '_Turn', matches: dict):
        quota = turn.quota
        request = context_compiler.CompileRequest(
            lang=turn.reply_lang,
            task_id=turn.trace.task_id,
            step_id=turn.trace.step_id,
            objective=turn.objective,
            brain=turn.brain,
            channel=turn.channel,
            provider=turn.provider,
            model=turn.model,
            model_kind=turn.provider_kind,
            rolling_tpm_remaining=quota.rolling_tpm,
            hard_max_input_tokens=quota.hard_max_input_tokens,
            reserved_output_tokens=quota.reserved_output_tokens,
            execution_mode='canary',
            # #1349: the capsule replaces the whole regular prompt, so the owner's profile rides
            # along. Only owner lanes get here; a customer-facing bot never reaches the fast path.
            profile=context_compiler.owner_profile(),
        )
        # A resolver miss of "index_or_alias" means no capability matched, not that a plain chat
        # failed; the conservative classifier above is what decides on the fast path.
        return self.compiler.compile_canary(request, {**matches, 'miss_class': ''})

    def _admit_capsule(self, turn: '_Turn', matches: dict) -> FastPathPlan:
        """Compile the capsule, then check it against the quota rule and reserve its tokens."""
        trace, policy, bucket, quota = turn.trace, turn.policy, turn.bucket, turn.quota
        built = self._compile(turn, matches)
        facts = built.trace_report
        self.runtime.record_runtime_event(trace, 'compiler.canary', _compiler_event(facts, built))
        if built.status != 'compiled' or built.capsule is None:
            self.runtime.pin_execution_path(
                trace, 'fast', bucket, policy.version, 'compile_rejected'
            )
            return turn.reject('compile_rejected', _OVER_CONTEXT)
        if facts.get('path') != 'fast' or facts.get('preflight_decision') != 'would_allow':
            return self._legacy(trace, policy, bucket, 'compiler_not_fast')

        estimated = max(1, int(facts.get('estimated_input_tokens') or 0))
        input_reserve = int(math.ceil(estimated * policy.estimator_safety_factor))
        sizes = {
            'estimated_input_tokens': estimated,
            'reserved_input_tokens': input_reserve,
            'reserved_output_tokens': quota.reserved_output_tokens,
        }
        claimed = self.runtime.pin_execution_path(
            trace, 'fast', bucket, policy.version, 'admission_candidate'
        )
        if claimed != 'fast':
            return FastPathPlan(
                'legacy',
                'task_already_pinned',
                claimed,
                bucket=bucket,
                policy_version=policy.version,
            )
        if input_reserve > quota.hard_max_input_tokens:
            over = {
                'reason': 'input_safety_margin',
                'requested_tokens': input_reserve,
                'limit_tokens': quota.hard_max_input_tokens,
            }
            self.runtime.record_runtime_event(trace, 'quota.rejected', over)
            return turn.reject('input_safety_margin', _NEAR_LIMIT, **sizes)
        grant = self.runtime.admit_quota(
            trace,
            turn.provider,
            turn.model,
            input_reserve,
            quota.reserved_output_tokens,
            quota.rolling_tpm,
            quota.window_seconds,
        )
        if not grant.allowed:
            return turn.reject(grant.reason, _QUOTA_SPENT, **sizes)
        return FastPathPlan(
            'execute',
            'admitted',
            'fast',
            bucket=bucket,
            messages=tuple(built.capsule.rendered_request.get('messages') or []),
            reservation_id=grant.reservation_id,
            capsule_hash=built.capsule.capsule_hash,
            policy_version=policy.version,
            **sizes,
        )


# What the compiler sees for small talk: the resolver was skipped, so nothing matched.
_NO_CAPABILITY = {'ranked': [], 'selected': [], 'selected_count': 0, 'candidate_count': 0}

# Fields of the `compiler.canary` event in order, with how a missing one is filled: text becomes
# "", a count keeps the report's value or 0, a flag becomes a bool.
_COMPILER_EVENT_FIELDS = (
    ('path', 'text'),
    ('policy_version', 'text'),
    ('capsule_hash', 'text'),
    ('estimated_input_tokens', 'count'),
    ('max_input_tokens', 'count'),
    ('reserved_output_tokens', 'count'),
    ('hard_context_known', 'flag'),
    ('preflight_decision', 'text'),
    ('quota_known', 'flag'),
)


def _compiler_event(facts: dict, built) -> dict:
    """The `compiler.canary` trace event: the compiler's report, with its status falling back to
    the compile result's own."""
    event = {'status': facts.get('status') or built.status}
    for field, kind in _COMPILER_EVENT_FIELDS:
        if kind == 'text':
            event[field] = facts.get(field) or ''
        elif kind == 'count':
            event[field] = facts.get(field, 0)
        else:
            event[field] = bool(facts.get(field, False))
    return event


@dataclass(frozen=True)
class _Turn:
    """Everything about one turn that the admission steps share."""

    trace: context_runtime.TurnTrace
    policy: CanaryPolicy
    bucket: int
    quota: QuotaRule
    objective: str
    brain: str
    channel: str
    provider: str
    model: str
    provider_kind: str
    reply_lang: str

    def reject(self, reason: str, message: tuple, **sizes) -> FastPathPlan:
        """A refusal on the fast path, with the user-facing message in their language."""
        return FastPathPlan(
            'reject',
            reason,
            'fast',
            bucket=self.bucket,
            policy_version=self.policy.version,
            rejection_message=localefmt.chu(*message),
            **sizes,
        )
