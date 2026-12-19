"""Checked learning for Resonance (A3): the pure `learning.v2` policy (v2 adds a wait after Revoke).

No I/O here: facts in, decisions out. `resonance_store` keeps reactions, lessons and the holdout
ledger; `resonance` builds the notices and runs trials. Design: resonance-a3-feedback-learning.

Two separate lanes:
- Lane P (presentation): reactions on host notices only PROPOSE how to report; the owner previews
  and applies the change. It costs no model call.
- Lane M (method): an objective dead end opens an M5 trial, provided the whole cycle fits the
  budget and a held-out case exists.

The parameters are versioned constants, not settings. Changing a default means a new
`POLICY_VERSION`.
"""

from __future__ import annotations

from typing import Iterable, List, Optional, Tuple

POLICY_VERSION = 'learning.v2'

_DAY = 86400
POLICY = {
    'P_WINDOW_S': 30 * _DAY,
    'P_MIN_MESSAGES': 2,
    'P_REVERT_MIN_MESSAGES': 1,
    'P_PROPOSAL_TTL_S': 14 * _DAY,
    'P_DISMISS_COOLDOWN_S': 14 * _DAY,
    # Added in learning.v2 after the A3 pilot: a Revoke waits like a Dismiss, so old feedback
    # cannot re-propose the very change the owner just took back. Only the same (assistant, key,
    # value) is held; other changes, other assistants and the method lane are unaffected.
    'P_REVOKE_COOLDOWN_S': 14 * _DAY,
    'M_HOLDOUT_MAX': 1,
    'M_HOLDOUT_SCAN': 5,
}

# The one candidate on a dead end: effective method -> method to try. No entry, no proposal.
METHOD_CANDIDATES = {'work.v1': 'work.checklist.v1'}
FOLLOWUP_CALLS = 1

REACTION_VALUES = ('up', 'down', 'none')
REACTION_REASONS = ('too_long', 'too_often', 'unclear')

# Declared presentation options. `kinds` lists the notice kinds a key may change; every other
# kind keeps the default.
PRESENTATION = {
    'notice_detail': {
        'default': 'full',
        'values': ('full', 'brief'),
        'kinds': ('goal.succeeded', 'goal.maintained'),
    },
    'notice_ping': {'default': 'ping', 'values': ('ping', 'quiet'), 'kinds': ('goal.maintained',)},
}
# Mandatory notices are always full and always ring; lane P never touches them (design 5.1). A
# test pins this list.
MANDATORY_KINDS = (
    'goal.guard',
    'goal.monitoring_lost',
    'goal.deadline_passed',
    'goal.publish_conflict',
    'goal.failed',
    'goal.blocked',
    'goal.waiting_human',
    'goal.stalled',
    'goal.discovery_done',
    'goal.method_changed',
)

# Lesson states. Waiting: at most one per key and scope; in use: at most one (two separate indexes).
PENDING_STATUSES = ('proposed', 'trial_pending', 'trialing')
LESSON_STATUSES = PENDING_STATUSES + (
    'active',
    'superseded',
    'revoked',
    'dismissed',
    'expired',
    'stale',
    'skipped',
    'rejected',
    'unknown',
    'out_of_scope',
)

# Which feedback backs each lane P change: (reason, presentation shown, policy threshold key).
_EVIDENCE_RULES = {
    ('notice_detail', 'brief'): ('too_long', None, 'P_MIN_MESSAGES'),
    ('notice_detail', 'full'): ('unclear', 'brief', 'P_REVERT_MIN_MESSAGES'),
    ('notice_ping', 'quiet'): ('too_often', None, 'P_MIN_MESSAGES'),
}


def default_presentation() -> dict:
    return dict((name, spec['default']) for name, spec in PRESENTATION.items())


def _effective(active: Optional[dict], only_known: bool) -> dict:
    chosen = dict(active or {})
    if only_known:
        chosen = {name: value for name, value in chosen.items() if name in PRESENTATION}
    merged = default_presentation()
    merged.update(chosen)
    return merged


def presentation_for(kind: str, active: Optional[dict]) -> dict:
    """How to build ONE notice: {"detail": full|brief, "quiet": bool}. Mandatory kinds are
    always full and never quiet."""
    current = _effective(active, only_known=True)
    if kind in MANDATORY_KINDS:
        return {'detail': 'full', 'quiet': False}
    detail_spec = PRESENTATION['notice_detail']
    detail = current['notice_detail'] if kind in detail_spec['kinds'] else 'full'
    if detail not in detail_spec['values']:
        detail = 'full'
    silenced = kind in PRESENTATION['notice_ping']['kinds'] and current['notice_ping'] == 'quiet'
    return {'detail': detail, 'quiet': bool(silenced)}


def _live(reactions: Iterable[dict], now: float, policy: dict) -> list:
    """Reactions still attached to a notice and updated inside the policy window."""
    oldest = float(now) - float(policy['P_WINDOW_S'])
    fresh = []
    for reaction in reactions:
        if reaction.get('alive') and float(reaction.get('updated_at') or 0) >= oldest:
            fresh.append(reaction)
    return fresh


def _complaints(rows: list, reason: str, kinds: tuple, detail: Optional[str] = None) -> list:
    """One entry per MESSAGE whose current value is `down` with `reason`: several presses on the
    same message still count once."""
    per_message: dict = {}
    for row in rows:
        matches = (
            row.get('value') == 'down'
            and row.get('reason') == reason
            and row.get('notice_kind') in kinds
            and (detail is None or row.get('presentation') == detail)
        )
        if matches and row['message'] not in per_message:
            per_message[row['message']] = row
    return list(per_message.values())


def _evidence(rows: list, key: str, to_value: str, policy: dict) -> Tuple[list, bool]:
    reason, shown, threshold = _EVIDENCE_RULES[(key, to_value)]
    hits = _complaints(rows, reason, PRESENTATION[key]['kinds'], detail=shown)
    return hits, len(hits) >= int(policy[threshold])


def _cooldown(decision: dict, policy: dict) -> float:
    if decision.get('status') == 'revoked':
        name = 'P_REVOKE_COOLDOWN_S'
    else:
        name = 'P_DISMISS_COOLDOWN_S'
    return float(policy.get(name, policy['P_DISMISS_COOLDOWN_S']))


def propose(
    reactions: Iterable[dict],
    active: dict,
    pending_keys: Iterable[str],
    dismissed: Iterable[dict],
    now: float,
    policy: dict = POLICY,
) -> Optional[dict]:
    """Lane P learner. Inputs:
    - `reactions`: each person's CURRENT reaction on each notice of one assistant, as {message,
      notice_kind, presentation, value, reason, alive, updated_at, ref}. `alive` False marks an
      orphan (notice deleted or changed) and is not counted.
    - `active`: {key: value} in force; a missing key means its default.
    - `pending_keys`: keys that already have a proposal waiting.
    - `dismissed`: lessons the owner dismissed or revoked, {key, to_value, decided_at, status}.
      A `status='revoked'` one waits `P_REVOKE_COOLDOWN_S`, the rest `P_DISMISS_COOLDOWN_S`;
      afterwards it is proposed again only if live feedback in the window still backs it, and
      then only as a proposal.
    Returns {key, from_value, to_value, evidence} or None. Never applies anything itself, and
    silence is never a signal."""
    rows = _live(reactions, now, policy)
    current = _effective(active, only_known=False)
    waiting = set(pending_keys or ())
    held_back = set()
    for decision in dismissed or ():
        if float(decision.get('decided_at') or 0) >= float(now) - _cooldown(decision, policy):
            held_back.add((decision.get('key'), decision.get('to_value')))

    # Brief notices can go back to full; anything else may become brief. Pings may go quiet.
    wanted: List[Tuple[str, str]] = [
        ('notice_detail', 'full' if current['notice_detail'] == 'brief' else 'brief')
    ]
    if current['notice_ping'] == 'ping':
        wanted.append(('notice_ping', 'quiet'))
    for key, to_value in wanted:
        hits, enough = _evidence(rows, key, to_value, policy)
        if not enough:
            continue
        if key in waiting or (key, to_value) in held_back or current[key] == to_value:
            continue
        return {
            'key': key,
            'from_value': current[key],
            'to_value': to_value,
            'evidence': sorted(hit.get('ref') or '' for hit in hits),
        }
    return None


def still_supported(
    lesson: dict, reactions: Iterable[dict], now: float, policy: dict = POLICY
) -> bool:
    """Does a lane P proposal still have enough messages behind it (after deleted notices or
    withdrawn reactions)? A change with no evidence rule is always supported."""
    change = (lesson.get('key'), lesson.get('to_value'))
    if change not in _EVIDENCE_RULES:
        return True
    _, enough = _evidence(_live(reactions, now, policy), change[0], change[1], policy)
    return enough


# Lane M.


def method_candidate(effective_ref: str) -> str:
    return METHOD_CANDIDATES.get(str(effective_ref or ''), '')


def trial_cost(n_cases: int) -> int:
    # Each held-out case runs twice: once with the current method, once with the candidate.
    return max(0, int(n_cases)) * 2


def full_cycle(
    budget_calls: int, calls_used: int, explore_used: int, cost: int, explore_cap: int, reserve: int
) -> tuple:
    """Budget for a whole cycle (design 6.3): the trial must fit the exploration share, plus one
    kept product turn, plus the reserve. Returns (allowed, reason)."""
    trial = int(cost)
    fits_exploration = int(explore_used) + trial <= int(explore_cap)
    needed = int(calls_used) + trial + FOLLOWUP_CALLS + int(reserve)
    if fits_exploration and needed <= int(budget_calls):
        return True, ''
    return False, 'budget'
