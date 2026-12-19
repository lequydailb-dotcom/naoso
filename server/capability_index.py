"""Hybrid retrieval helpers for the Capability Registry.

The resolver used to pick capabilities by lexical match alone (FTS5 plus keyword coverage). An
embedding hook existed, but only for observation: its result went into the report and nothing
else. That is fine for a few dozen capabilities, but the architecture promises that any number of
MCPs can be plugged in, and that is exactly where lexical matching fails silently: a user asks to
"chốt đơn cho khách" while the tool is called `create_invoice`, with no word in common.

Three pure functions, testable without building a registry:

1. `rrf_fuse` merges several rankings with Reciprocal Rank Fusion. Lexical scores and cosine
   scores live on different scales, so adding them lets the wider scale dominate, and there is no
   calibration data to normalise them properly. RRF only looks at ranks, so it is immune to that.
2. `needs_widening` decides whether to search wider from WEAK signals rather than a fixed count:
   no hard top_k, only "weak result, look further".
3. `source_affinity` is the cheapest real graph signal: capabilities from the same SOURCE as a
   strong hit get a small bonus. People rarely ask for something whose answer is spread over five
   sources; a question about the POS makes the other POS tools worth a look.

SAFETY: this module only changes ORDER and SUGGESTS extra candidates. It never bypasses the
resolver's `_hard_filter`: candidates added by widening still pass the same permission filter,
because filtering runs after the merge. Nothing here can widen permissions."""

from __future__ import annotations

# The usual RRF constant from the original paper. Larger values flatten the effect of the top
# ranks, smaller ones let rank 1 dominate.
RRF_K = 60

# The MOST the hybrid layer may move a final score; the key number of this module. Raw RRF scores
# are tiny (around 1/61) next to lexical scores in 0..1, so adding them as they are would change
# nothing: code that runs correctly and has no effect. They are scaled to 0..1 first and then
# multiplied by this factor. 0.15 sits between two opposite limits: big enough to flip a close
# pair (lexical gaps are usually under 0.10), small enough never to lift junk (0.05) above a strong
# match (0.90). The resolver's `_cut` still uses absolute scores, so the influence must be capped.
SEMANTIC_INFLUENCE = 0.15


def rrf_fuse(rank_lists, k: int = RRF_K, weights=None) -> dict:
    """Merge ranked id lists (each best first) into {id: fused score}."""
    # `weights` gives one weight per list (1.0 when missing; a list weighing <= 0 is skipped). An
    # id scores the sum of weight / (k + rank) over every list it appears in, so what lexical and
    # semantic agree on rises to the top without the two needing a common scale.
    constant = max(1, int(k or RRF_K))
    given = list(weights or [])
    scores: dict[str, float] = {}
    for position, ids in enumerate(list(rank_lists or [])):
        weight = float(given[position]) if position < len(given) else 1.0
        counted = (ids or []) if weight > 0 else []
        for rank, item in enumerate(counted, start=1):
            key = str(item)
            scores[key] = scores.get(key, 0.0) + weight / (constant + rank)
    return scores


def _score(item) -> float:
    return float(item.get('score') or 0.0)


def needs_widening(ranked, min_top_score: float, min_gap: float) -> str:
    """Why the search should go wider, or '' when the result is already solid."""
    # Three weak signals, none of them a count: no candidate at all, a best candidate still below
    # the trusted level, or a top two so close that the choice is ambiguous.
    best = _score(ranked[0]) if ranked else None
    if best is None:
        return 'no_candidate'
    if best < float(min_top_score or 0.0):
        return 'weak_top_score'
    close_call = len(ranked) > 1 and (best - _score(ranked[1])) < float(min_gap or 0.0)
    return 'ambiguous_top' if close_call else ''


def _source_of(item) -> str:
    return str(item.get('source_id') or item.get('source_type') or '')


def source_affinity(ranked, boost: float = 0.03, top_n: int = 3) -> dict:
    """{capability_id: bonus} for candidates sharing a source with the strongest results."""
    # The bonus is small and fixed: it is a context hint, not evidence. A big one would let a
    # source with many tools push itself up just for being crowded, the popularity bias the
    # deterministic resolver tries to avoid.
    leaders = (ranked or [])[: max(1, int(top_n or 3))]
    strong = {_source_of(item) for item in leaders} - {''}
    bonus = float(boost)
    return {
        str(item.get('capability_id')): bonus for item in ranked or [] if _source_of(item) in strong
    }


def apply_fusion(
    ranked,
    semantic_ids,
    semantic_weight: float = 0.6,
    affinity_boost: float = 0.03,
    influence: float = SEMANTIC_INFLUENCE,
) -> list:
    """Re-rank `ranked` by lexical score + semantic rank + source affinity, as a NEW list."""
    # Every field of every item is kept and `fused_score` is added so a trace can still explain
    # why the order changed. No item is added or dropped: adding candidates is widening's job, and
    # every candidate has passed the hard filter before it gets here.
    # Only signals OTHER than lexical are fused. The lexical score is already in `score`, so
    # feeding the lexical rank into RRF as well would count it twice and dilute the semantic part
    # until it could never flip a close pair (checked by hand and by test: at influence 0.15 that
    # approach falls 0.006 short of lifting the last lexical item to the top).
    semantic = [str(item) for item in semantic_ids] if semantic_ids else []
    fused = rrf_fuse([semantic], weights=[float(semantic_weight)]) if semantic else {}
    peak = max(fused.values(), default=0.0)
    bonus_by_id = source_affinity(ranked, boost=affinity_boost)

    def scored(item) -> dict:
        cid = str(item.get('capability_id'))
        lift = fused.get(cid, 0.0) / peak * float(influence) if peak > 0 else 0.0
        return {**item, 'fused_score': round(_score(item) + lift + bonus_by_id.get(cid, 0.0), 6)}

    rows = [scored(item) for item in ranked or []]
    rows.sort(key=lambda row: (-row['fused_score'], -_score(row), str(row.get('capability_id'))))
    return rows
