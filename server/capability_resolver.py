"""Shadow capability resolver (Adaptive Context Runtime, phase 3), fully deterministic.

It reads the Capability Registry and writes a report, nothing more: the tool list is never changed, no
tool is dispatched and no weight is learned at run time. The query lives only in memory; the report
carries its hash instead.
"""

from __future__ import annotations

import functools
import hashlib
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Protocol

import capability_index
from capability_registry import CapabilityRegistry, get_registry

RESOLVER_POLICY_VERSION = 'deterministic-shadow-v1'

_WORD = re.compile(r'[a-z0-9]{2,}')
# How much each permission level may do; an unknown required level counts as the strictest.
_LEVEL = {'suggest': 0, 'readonly': 0, 'safe': 1, 'full': 2}

# Weights of the lexical score. Plain term overlap carries most of it, name hits and phrase or exact
# matches add on top, a full-text hit is a small extra piece of evidence (never popularity or clicks).
_W_COVERAGE = 0.56
_W_NAME_COVERAGE = 0.24
_W_PHRASE = 0.14
_W_EXACT = 0.22
_W_FTS = 0.04
# The share of the top score a gap must reach before it counts as a natural cut.
_GAP_SHARE_OF_TOP = 0.14


def _fold(value: str) -> str:
    """Lowercase, accents stripped, only words of two or more ASCII letters or digits, space-joined."""
    decomposed = unicodedata.normalize('NFKD', str(value or '').casefold())
    bare = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ' '.join(_WORD.findall(bare))


def _words(value: str) -> set[str]:
    return set(_fold(value).split())


class EmbeddingAdapter(Protocol):
    def search(self, query: str, brain: str, limit: int) -> list[tuple[str, float]]: ...


@dataclass(frozen=True)
class ResolverPolicy:
    version: str = RESOLVER_POLICY_VERSION
    # A safety bound that is part of the versioned policy, not a user setting.
    candidate_limit: int = 120
    max_selected: int = 12
    min_score: float = 0.18
    near_top_band: float = 0.16
    meaningful_gap: float = 0.10
    # When the signal is weak (capability_index.needs_widening) the search fetches this many times more
    # candidates. The quality bar itself never drops: lowering it would only let noise in.
    widen_factor: int = 3


@dataclass(frozen=True)
class ActorPolicy:
    mode: str = 'full'
    channel: str = 'dashboard'
    allowed_effects: frozenset[str] = field(
        default_factory=lambda: frozenset({'none', 'read', 'write', 'danger'})
    )
    allowed_source_types: frozenset[str] | None = None


def _rank_key(row: dict) -> tuple:
    return (-row['score'], -row['coverage'], row['capability_id'])


def _report_row(item: dict, score: float, coverage: float) -> dict:
    """The part of a registry entry that the report and the later phases need."""
    row = {key: item[key] for key in ('capability_id', 'name')}
    for key in ('source_type', 'source_id', 'side_effect', 'required_mode'):
        row[key] = item.get(key)
    row['score'] = round(score, 6)
    row['coverage'] = round(coverage, 6)
    row['capability_revision'] = item.get('capability_revision')
    return row


def _miss_class(picked: list, rows: list, pool: list, drop_counts: dict, best_blocked: dict) -> str:
    """Why the owner might not get what was asked for; '' when something fitting was picked."""
    bar = picked[0]['score'] if picked else 0.0
    # A filtered-out capability that matched at least as well as the pick explains the miss best.
    strong_blocks = [(score, reason) for reason, score in best_blocked.items() if score >= bar]
    if strong_blocks:
        return min(strong_blocks, key=lambda pair: (-pair[0], pair[1]))[1]
    if picked:
        return ''
    if drop_counts and not rows:
        return min(drop_counts, key=lambda reason: (-drop_counts[reason], reason))
    return 'coverage' if pool else 'index_or_alias'


class DeterministicResolver:
    def __init__(
        self,
        registry: CapabilityRegistry | None = None,
        policy: ResolverPolicy | None = None,
        embedding: EmbeddingAdapter | None = None,
    ):
        self.registry = registry or get_registry()
        self.policy = policy or ResolverPolicy()
        self.embedding = embedding

    @staticmethod
    def _hard_filter(item: dict, actor: ActorPolicy) -> str:
        """The first rule that rules `item` out for this actor, or '' when it may be offered."""
        # Skill manifests sit in the same Registry since phase 8, but they are context sources and never
        # an executable tool schema; LazySkillResolver handles them.
        if str(item.get('kind') or 'tool') != 'tool':
            return 'capability_kind'
        if str(item.get('health') or 'healthy') != 'healthy':
            return 'health'
        sources = actor.allowed_source_types
        if sources is not None and item.get('source_type') not in sources:
            return 'source_type'
        if str(item.get('side_effect') or 'read') not in actor.allowed_effects:
            return 'side_effect'
        needed = _LEVEL.get(str(item.get('required_mode') or 'readonly'), 2)
        granted = _LEVEL.get(str(actor.mode or 'readonly'), 0)
        if granted < needed:
            return 'permission'
        only_on = (item.get('metadata') or {}).get('channels')
        if isinstance(only_on, list) and only_on and actor.channel not in only_on:
            return 'channel'
        return ''

    @staticmethod
    def _match(folded_query: str, query_words: set[str], item: dict) -> tuple[float, float]:
        """(score capped at 1.0, share of query words found anywhere in the entry)."""
        title = _fold(item.get('name') or '')
        alias_list = [_fold(alias) for alias in item.get('aliases') or []]
        blurb = _fold(item.get('summary') or '')
        title_words = _words(title + ' ' + ' '.join(alias_list))
        every_word = title_words | _words(blurb)
        asked = max(1, len(query_words))
        coverage = len(query_words & every_word) / asked
        title_coverage = len(query_words & title_words) / asked

        score = coverage * _W_COVERAGE + title_coverage * _W_NAME_COVERAGE
        if folded_query:
            in_text = folded_query in title or folded_query in blurb
            if in_text or any(folded_query in alias for alias in alias_list):
                score += _W_PHRASE
        if folded_query == title or folded_query in alias_list:
            score += _W_EXACT
        if item.get('fts_rank') is not None:
            score += _W_FTS
        return min(score, 1.0), coverage

    def _choose(self, rows: list[dict]) -> tuple[list[dict], float, str]:
        """Choose how many of the rows rows to keep: at the widest score gap, else a band under the top."""
        policy = self.policy
        passing = [row for row in rows if row['score'] >= policy.min_score]
        if not passing:
            return [], policy.min_score, 'below_min_score'
        best = passing[0]['score']
        window = passing[: policy.max_selected]
        widest, at = 0.0, 0
        # Strictly greater keeps the earliest of equal gaps.
        for position in range(len(window) - 1):
            gap = window[position]['score'] - window[position + 1]['score']
            if position == 0 or gap > widest:
                widest, at = gap, position
        if widest >= max(policy.meaningful_gap, best * _GAP_SHARE_OF_TOP):
            kept = window[: at + 1]
            return kept or [window[0]], kept[-1]['score'], 'largest_score_gap'
        floor = max(policy.min_score, best - policy.near_top_band)
        kept = [row for row in window if row['score'] >= floor]
        return kept or [window[0]], floor, 'near_top_band'

    def _embedding_ids(self, query: str, brain: str) -> tuple[list[str], str]:
        if self.embedding is None:
            return [], ''
        try:
            hits = self.embedding.search(query, brain, self.policy.candidate_limit)
            # Unpacked inside the guard too: a malformed answer is an embedding failure like any other.
            ids = [str(capability_id) for capability_id, _similarity in hits]
        except Exception as exc:
            return [], type(exc).__name__
        return ids, ''

    def _widen(self, query, brain, actor, folded_query, query_words, rows) -> None:
        """Fetch a wider candidate set and append the newcomers that pass the same hard filter."""
        limit = self.policy.candidate_limit * self.policy.widen_factor
        try:
            more = self.registry.search(query, brain, limit)
        except Exception:  # noqa: BLE001 - widening is a bonus; on failure the first result stands
            more = []
        known = {row['capability_id'] for row in rows}
        for entry in more:
            if entry['capability_id'] not in known and not self._hard_filter(entry, actor):
                rows.append(_report_row(entry, *self._match(folded_query, query_words, entry)))
        rows.sort(key=_rank_key)

    def resolve(self, query: str, brain: str, actor: ActorPolicy | None = None) -> dict:
        clock = time.perf_counter()
        actor = ActorPolicy() if actor is None else actor
        policy = self.policy
        folded_query = _fold(query)
        query_words = set(folded_query.split())
        digest = hashlib.sha256(str(query or '').encode('utf-8', errors='replace')).hexdigest()

        pool = []
        if query_words:
            pool = self.registry.search(query, brain, policy.candidate_limit)
        drop_counts: dict[str, int] = {}
        best_blocked: dict[str, float] = {}
        rows = []
        for entry in pool:
            # Scored before filtering, so a blocked capability still reports how well it matched.
            fit, share = self._match(folded_query, query_words, entry)
            blocked_by = self._hard_filter(entry, actor)
            if not blocked_by:
                rows.append(_report_row(entry, fit, share))
                continue
            drop_counts[blocked_by] = drop_counts.get(blocked_by, 0) + 1
            best_blocked[blocked_by] = max(best_blocked.get(blocked_by, 0.0), fit)
        rows.sort(key=_rank_key)

        embedding_ids, embedding_error = self._embedding_ids(query, brain)

        # Widen on a WEAK signal rather than below a fixed count. Every extra candidate goes through
        # the very same _hard_filter, so widening never widens permissions.
        weak_signal = capability_index.needs_widening(rows, policy.min_score, policy.meaningful_gap)
        if weak_signal and query_words:
            self._widen(query, brain, actor, folded_query, query_words, rows)

        # Lexical, semantic and source affinity fused: this only REORDERS rows that already passed.
        rows = capability_index.apply_fusion(rows, embedding_ids) or rows
        picked, cutoff, cutoff_reason = self._choose(rows)

        if len(rows) > 1:
            top_gap = rows[0]['score'] - rows[1]['score']
        else:
            top_gap = rows[0]['score'] if rows else 0.0
        embedded = set(embedding_ids)
        lexical_ids = {row['capability_id'] for row in rows}
        selected_ids = {row['capability_id'] for row in picked}
        return {
            'policy_version': policy.version,
            'registry_revision': self.registry.revision(brain),
            'query_hash': digest,
            'query_term_count': len(query_words),
            'candidate_count': len(pool),
            'ranked_count': len(rows),
            # The in-memory phase 7 consumer plans from these manifest ids. The reporter that persists
            # keeps only counts and hashes, so the list neither bloats a trace nor leaks the query.
            'ranked': rows[: policy.max_selected],
            'selected': picked,
            'selected_count': len(picked),
            'cutoff': round(float(cutoff), 6),
            'cutoff_reason': cutoff_reason,
            'top_score_gap': round(float(top_gap), 6),
            'filtered': drop_counts,
            # The best score among what the hard filter removed, per reason; `filtered` only counts,
            # and a count cannot say whether something matched by its exact name. Skills and
            # workflows never reach `ranked` (they are not tool schemas), so the owner naming one of
            # their own workflows would leave no trace for the gates reading `ranked`. The token-saving
            # shortcut reads this field to hand over to the full path, where the skill router and the
            # workflow runner can actually run what was named.
            'blocked_best': {
                reason: round(float(best), 6) for reason, best in sorted(best_blocked.items())
            },
            'miss_class': _miss_class(picked, rows, pool, drop_counts, best_blocked),
            'embedding_candidate_count': len(embedding_ids),
            'embedding_lexical_overlap': len(embedded & lexical_ids),
            'embedding_selected_overlap': len(embedded & selected_ids),
            'embedding_error': embedding_error,
            # Set when the signal was too weak and the search had to widen. The Diagnostics page reads
            # it to see that the registry lacks good descriptions, rather than blame the resolver.
            'widen_reason': weak_signal,
            'latency_ms': round((time.perf_counter() - clock) * 1000, 3),
        }


@functools.cache
def get_resolver() -> DeterministicResolver:
    """The process-wide resolver over the default registry, built on first use."""
    return DeterministicResolver()
