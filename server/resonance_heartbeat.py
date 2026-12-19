"""Adaptive heartbeat of Resonance (A2): the pure `heartbeat` policy.

No I/O and no reading of stores or files: facts come in, decisions go out. The store
(`resonance_store`) keeps the wake reasons and the schedule; `resonance.advance` gathers the
facts, calls into this module and writes the outcome. Design: resonance-a2-heartbeat, sections
3 and 4.

Three principles:
- Only a REASON may open a model turn: a first step not yet taken, a new message from the user,
  or an automatic retry still under its ceiling. A wake that only checks something (a review, a
  deadline, an unknown code) never calls the model.
- Every automatic retry follows one shared rule: keep a spare turn for when the user gives
  feedback, and respect its own ceiling.
- Parameters are versioned constants, not settings. Changing a default means bumping
  `POLICY_VERSION`.
"""

import contextlib
import dataclasses
from collections.abc import Iterable

# heartbeat.v2 (A3) added two event classes for the learning lane: FOLLOWUP (a product turn made
# the new way, spending a turn held in advance) and TRIAL (the M5 trial). Other parameters kept
# their v1 values.
# heartbeat.v3 (A5) added the codes of the work-and-review team: `review_due` (START, the first
# review of a pinned set), `review_retry` (AUTO, a retry after a temporary `unknown`) and
# `review_changes` (the new FIX class: a turn that applies review feedback, may use the doer's
# last turn, and is bounded by the number of rounds). Fixed errors gained `too_large` and
# `snapshot_mismatch`; unparking gained `review_recheck` and `prepare_recheck` (the prepare phase
# of a failed turn after its slot was reserved: the turn is refunded and code checks it again).
# The numeric parameters are unchanged.
POLICY_VERSION = 'heartbeat.v3'

POLICY = dict(
    RETRY_BASE_S=15 * 60,
    STALL_AFTER=2,
    AUTO_RESERVE_CALLS=1,
    ERROR_MAX_FAILS=3,
    ERROR_BACKOFF_S=(3600, 4 * 3600, 24 * 3600),
    REVIEW_MIN_S=6 * 3600,
    REVIEW_MAX_S=7 * 86400,
    CHECK_MIN_S=15 * 60,
    GUARD_OBSERVE_S=3600,
    DRIFT_RECHECK_MIN_S=3600,
    DRIFT_RECHECK_MAX_S=86400,
    HANDOFF_POLL_S=30,
)

# Class of each reason code (section 3). Any code missing here is CHECK: it checks and never
# calls the model.
START, NEW, AUTO, CHECK, OBSERVE = 'start', 'new', 'auto', 'check', 'observe'
FOLLOWUP, TRIAL = 'followup', 'trial'
FIX = 'fix'
_CODES_BY_CLASS = (
    (START, ('created', 'revised', 'assigned', 'review_due')),
    (NEW, ('feedback', 'user_schedule', 'user_retry')),
    (AUTO, ('retry_not_met', 'error_retry', 'recovery', 'review_retry')),
    (OBSERVE, ('guard_observe',)),
    (FOLLOWUP, ('method_followup',)),
    (TRIAL, ('method_trial',)),
    (FIX, ('review_changes',)),
)
CLASSES = {code: kind for kind, codes in _CODES_BY_CLASS for code in codes}

# Reasons that belong to the REVIEWER: only the team branch handles them
# (resonance._team_review); the doer's `decide` never acts on them.
REVIEW_CODES = ('review_due', 'review_retry')
# Ceiling on CHARGED attempts (charged=1) of one pinned review set (A5 sections 5.6 and 6.4);
# `seq` is kept for the record only.
REVIEW_MAX_CHARGED = 3

# Timer slots: a new timer only replaces an older one of the same slot.
RETRY_CODES = ('retry_not_met', 'error_retry', 'recovery')
_RECHECKED = ('agent', 'guard', 'drift')
UNPARK_CODES = (
    *(name + '_recheck' for name in _RECHECKED),
    'handoff_wait',
    *(name + '_recheck' for name in ('review', 'prepare')),
)
# Codes with a slot of their own. A3: a trial's reconciliation timer neither replaces nor is
# replaced by other checks. A5: re-checking the engine of a review turn, and the re-check after a
# failed turn's prepare phase (code review round 1, R1), each keep their own slot too.
_OWN_SLOTS = dict(
    guard_observe='observe',
    trial_recovery='trial',
    review_recheck='review',
    prepare_recheck='prepare',
)

# Fixed errors: an automatic retry cannot help (section 4). Unknown codes count as temporary
# and stay under the ceiling.
_ENGINE_ERRORS = {'engine_build', 'engine_blocked', 'budget_exhausted'}
_OUTPUT_ERRORS = {'output_scope', 'invalid_action_id', 'too_large', 'snapshot_mismatch'}
FIXED_ERRORS = frozenset(_ENGINE_ERRORS | _OUTPUT_ERRORS)


def _text(raw) -> str:
    return str(raw or '')


def classify(code: str) -> str:
    return CLASSES.get(_text(code), CHECK)


def slot_of(code: str) -> str:
    name = _text(code)
    return 'retry' if name in RETRY_CODES else _OWN_SLOTS.get(name, 'check')


def is_fixed_error(code: str) -> bool:
    return _text(code) in FIXED_ERRORS


@dataclasses.dataclass(frozen=True)
class Chain:
    """The attempts of the current revision, counted from the latest new message (or from the
    start of the revision).

    `best`: the highest number of criteria met so far (-1 before any successful attempt).
    `stall`: successful attempts in a row that did not beat `best`. `fails`: failed attempts.
    `last_error`: the error code of the last attempt when that attempt failed."""

    best: int = -1
    stall: int = 0
    fails: int = 0
    last_error: str = ''


def chain_from(attempts: Iterable[dict]) -> Chain:
    """Build the chain from attempts in time order, each {"met_count": int | None, "error": str}.

    A None met_count is a failed attempt. Dropping and then climbing back to an old mark is not
    progress, so swinging up and down does not reset the chain."""
    best, stall, fails, last_error = -1, 0, 0, ''
    for attempt in attempts:
        met = attempt.get('met_count')
        error = _text(attempt.get('error'))
        if met is not None:
            improved = int(met) > best
            stall = 0 if improved else stall + 1
            best = max(best, int(met))
            last_error = ''
        elif error != 'held':
            fails, last_error = fails + 1, error or 'failed'
        # 'held': the output was stopped right before posting. Its result is unknown, so it is
        # neither a failure nor progress.
    return Chain(best=best, stall=stall, fails=fails, last_error=last_error)


def budget_left(budget_calls: int, calls_used: int) -> int:
    remaining = int(budget_calls or 0) - int(calls_used or 0)
    return remaining if remaining > 0 else 0


def auto_allowed(code: str, chain: Chain, left: int, policy: dict = POLICY) -> tuple[bool, str]:
    """The one rule for every automatic retry: (allowed, reason when not)."""
    if left <= int(policy['AUTO_RESERVE_CALLS']):
        verdict = (False, 'reserve')
    elif code == 'retry_not_met':
        verdict = (chain.stall < int(policy['STALL_AFTER']), 'stalled')
    elif chain.last_error and is_fixed_error(chain.last_error):
        verdict = (False, 'fixed_error')
    else:
        verdict = (chain.fails < int(policy['ERROR_MAX_FAILS']), 'error_cap')
    return verdict


@dataclasses.dataclass(frozen=True)
class Decision:
    action: str  # one of: work, trial, evaluate, budget
    why: str
    trigger: str = ''  # the reason code that opened the turn


def _first(codes, classes, kind, skip=()):
    return next((c for c in codes if classes[c] == kind and c not in skip), '')


def _spend(left: int, also_ok: bool = False) -> str:
    """Work when a turn is left (or another permission applies), otherwise report the budget."""
    return 'work' if left > 0 or also_ok else 'budget'


def decide(
    snapshot: Iterable[dict],
    *,
    attempted: bool,
    outcome: str,
    left: int,
    chain: Chain,
    policy: dict = POLICY,
    hold_ok: bool = False,
    trial_ok: bool = False,
) -> Decision:
    """The decision order (section 4, steps 4 to 9), applied AFTER the gate let the wake through
    and no outside edit put it on hold.

    `snapshot`: the reasons now due, each with a "code". `attempted`: the current revision already
    has an attempt or a hand-over from chat. `outcome`: met, human_only, not_met or unknown (judged
    by code at wake time).

    A3: `hold_ok` means a held turn is still valid for this exact revision (a new message takes it
    over and a FOLLOWUP turn spends it, with no need for a margin over the spare turn); `trial_ok`
    means the trial can afford a full round. Order: new message, first step, product turn made the
    new way, trial, automatic retry."""
    codes = [_text(reason.get('code')) for reason in snapshot]
    classes = {code: classify(code) for code in codes}
    if outcome in ('met', 'human_only'):
        return Decision('evaluate', 'đã đạt hay chỉ còn chờ người dùng')
    message = _first(codes, classes, NEW)
    if message:
        return Decision(_spend(left, hold_ok), 'có tin mới từ người dùng', message)
    # A5: a turn applying review feedback. Like a new message it may use the doer's last turn
    # (the spare turn does not block it); the store already bounded the rounds when it added the
    # reason (sections 5.4 and 6.4).
    feedback = _first(codes, classes, FIX)
    if feedback:
        return Decision(_spend(left), 'sửa theo góp ý của người review', feedback)
    opening = _first(codes, classes, START, REVIEW_CODES)
    if opening and not attempted:
        return Decision(_spend(left), 'bước đầu của revision', opening)
    follow = _first(codes, classes, FOLLOWUP) if hold_ok else ''
    if follow:
        return Decision('work', 'làm sản phẩm bằng cách làm vừa học, dùng lượt đã giữ', follow)
    trial = _first(codes, classes, TRIAL) if trial_ok else ''
    if trial:
        return Decision('trial', 'thử một cách làm khác khi bế tắc, đủ ngân sách trọn vòng', trial)
    retries = (c for c in codes if classes[c] == AUTO and c not in REVIEW_CODES)
    allowed = next((c for c in retries if auto_allowed(c, chain, left, policy)[0]), '')
    if allowed:
        return Decision('work', 'thử lại tự động trong trần', allowed)
    return Decision('evaluate', 'không có lý do mở lượt model')


def retry_due(chain: Chain, now: float, policy: dict = POLICY) -> float:
    factor = 2 ** max(0, int(chain.stall))
    return float(now) + float(policy['RETRY_BASE_S']) * factor


_RESET_GRACE_S = 60.0


def error_due(fails: int, now: float, reset_at: float = 0.0, policy: dict = POLICY) -> float:
    if reset_at and float(reset_at) > now:
        # Wait for the provider's own reset, plus a minute.
        return float(reset_at) + _RESET_GRACE_S
    ladder = policy['ERROR_BACKOFF_S']
    step = min(max(0, int(fails) - 1), len(ladder) - 1)
    return float(now) + float(ladder[step])


def next_interval(prev: float | None, changed: bool, lo: float, hi: float) -> float:
    """A widening interval: `lo` the first time or after a change, otherwise double the last one,
    never above `hi`."""
    fresh = changed or not prev or prev < lo
    return float(lo) if fresh else float(min(float(hi), float(prev) * 2))


def _deadline_at(horizon) -> float | None:
    """The deadline of a horizon as a number, 0.0 when it is not a deadline, None when bad."""
    fields = dict(horizon or {})
    if fields.get('kind') != 'deadline':
        return 0.0
    parsed = None
    with contextlib.suppress(TypeError, ValueError):
        parsed = float(fields.get('at') or 0)
    return parsed


def check_due(
    now: float, review_interval: float, horizon: dict | None, policy: dict = POLICY
) -> tuple:
    """The next check (slot `check`) as (time, code); a close deadline wins, per section 4.

    - More than 2 x CHECK_MIN_S left: the earlier of the review schedule and half the time left.
    - Between 0 and 2 x CHECK_MIN_S left: one check right at the deadline.
    - Past the deadline: the usual review schedule (the caller reports the miss once)."""
    scheduled = float(now) + float(review_interval)
    deadline = _deadline_at(horizon) or 0.0
    if deadline <= now:
        return scheduled, 'review'
    remaining = deadline - now
    if remaining <= 2 * float(policy['CHECK_MIN_S']):
        return deadline, 'deadline'
    halfway = float(now) + remaining / 2
    return (halfway, 'deadline') if halfway < scheduled else (scheduled, 'review')


def deadline_passed(now: float, horizon: dict | None) -> bool:
    deadline = _deadline_at(horizon)
    return bool(deadline) and 0 < deadline <= now
