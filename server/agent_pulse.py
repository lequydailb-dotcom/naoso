"""Adaptive rhythm of an agent, layer 3 (T3), policy `pulse.v1`.

Design: team-adaptive sections 5 (rhythm), 6 (usefulness estimate), 9 (`max_tier`) and 12
(migration); the contract between the three T3 parts is team-chat-t3-contract section 1; the
user-facing notes are team-chat-t3-pulse.

The module has two layers:
- Pure functions, with no store and no real clock: `compute_k`, `reaction_signal`, `score`, `decide`,
  `attribute`, `effective_due`, `state_for_tier`. The number vectors of section 5.3 are checked
  against these with a fake clock.
- Store operations on `resonance.sqlite3` (a `resonance_store.GoalStore`). `ensure` creates the
  tables owned here (events, signals, contributions, seen messages, opportunities, proactive
  messages, policy changes, proposals, follow-ups, meta) and adds columns to `agent_pulse`, which
  belongs to T2. Every write runs inside `GoalStore._Tx` (BEGIN IMMEDIATE).

Three guarantees: obligations (accepted work, deadlines, goals, direct calls) never read these
tables, so nothing here can slow them down; an agent's own reaction never becomes a signal; and no
context ever runs faster than the `max_tier` the owner set (a team lead, even with full rights,
cannot raise it).
"""

from __future__ import annotations

import json
import math
import time
from contextlib import closing
from typing import Any, Callable, Iterable, Optional

POLICY_VERSION = 'pulse.v1'

_MINUTE = 60
_HOUR = 60 * _MINUTE
_DAY_S = 24 * _HOUR

# Tier ladder (5.2): B0 is 15 minutes up to B7 at a month. Tier 8 is hibernation, with no
# proactive schedule at all.
TIERS = (
    15 * _MINUTE,
    _HOUR,
    4 * _HOUR,
    _DAY_S,
    3 * _DAY_S,
    7 * _DAY_S,
    14 * _DAY_S,
    30 * _DAY_S,
)
HIBERNATE = 8
INIT_TIER = 3
DEFAULT_MAX_TIER = 1
DAY = 86400.0
HALF_LIFE_DAYS = 21.0
PRIOR_MASS = 2.0  # estimate = sum(w * v * decay) / (sum(w * decay) + PRIOR_MASS)
CONF_MASS = 4.0  # confidence = n_eff / (n_eff + CONF_MASS)
UP_U = 0.25
DOWN_U = -0.25
NEW_MIN = 1.0
BUSY_DEFER_S = 60.0  # a busy agent's due time moves 60 s later (3.3)
# Claim lease (3.4): longer than one scan may take (9 minutes) and than the turn-ledger
# reconciliation mark (10 minutes).
CLAIM_S = 900.0
SCAN_EVERY = 3  # a bounded scan every third wake while active or awake
SCAN_MIN_GAP_S = DAY  # at most one bounded scan per context per day
SEEN_WAIT_S = DAY  # a proactive message seen and left alone for a day counts as ignored
WAITING_REMIND_S = DAY  # waiting for the owner: one reminder after a day
LONG_QUIET_S = 3 * DAY  # low_demand rule (B): quiet for longer than max(4 x interval, 3 days)
LONG_QUIET_X = 4
CONTEXT_INIT_FACTOR = 0.5
POLICY_WINDOW_S = 14 * DAY

STATES = ('active', 'awake', 'slowed', 'hibernating', 'waiting_owner', 'paused', 'off')
SCHEDULED = ('active', 'awake', 'slowed')
TIER_STATES = ('active', 'awake', 'slowed', 'hibernating')

# Signal table 6.1, the starting hypothesis of `pulse.v1`: (value v0, source weight w).
EMOJI_SIGNAL = {
    'love': (0.8, 1.0),
    'wow': (0.6, 1.0),
    'like': (0.4, 1.0),
    'haha': (0.2, 0.5),
    'sad': (-0.2, 0.4),
    'angry': (-0.4, 0.4),
}
REASON_VALUE = {
    'on_point': 0.8,
    'too_long': -0.3,
    'wrong_facts': -0.6,
    'missing': -0.6,
    'unclear': -0.6,
    'off_topic': -0.6,
}
_GOOD_OUTCOME = (0.6, 0.8)
_BAD_OUTCOME = (-0.4, 0.8)
HOST_EVENT = {
    'accept': _GOOD_OUTCOME,
    'decision': _GOOD_OUTCOME,
    'result_used': _GOOD_OUTCOME,
    'revise': _BAD_OUTCOME,
    'cancel': _BAD_OUTCOME,
    'reject': _BAD_OUTCOME,
    'revoke': _BAD_OUTCOME,
    'objective_pass': (0.5, 0.8),
    'objective_fail': (-0.5, 0.8),
}
SEEN_IGNORED = (-0.15, 0.6)
SIGNAL_KINDS = ('reaction', 'reaction_reason', 'host_event', 'seen_ignored', 'context_init')
# A context's starting value is not new evidence: it neither moves a tier nor blocks low_demand.
_SEED_KINDS = ('context_init',)
# Neither is an ignored proactive message an interaction; it is a sign of low demand.
_NON_ENGAGEMENT_KINDS = ('context_init', 'seen_ignored')

# Personalisation constants of compute_k (6.3).
_K_SMOOTH_ADD = 3.0
_K_SMOOTH_N = 18.0
_K_PBAR = 1.0 / 6.0
_K_GAIN = 0.3
_K_N0 = 20.0
K_MIN, K_MAX = 0.75, 1.25

# Contribution split (6.5).
CONTRIB_INPUTS = 0.8
CONTRIB_SYNTH = 0.2
CONTRIB_CAP = 0.6

_REVERTERS_BY_KIND: dict = {}


def _now(at: Optional[float]) -> float:
    if at is None:
        return time.time()
    return float(at)


def _j(v: Any) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False)


def _jl(s: Any, default: Any) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:  # noqa: BLE001
        return default


def _max_tier_of(row: dict) -> int:
    ceiling = row.get('max_tier')
    return int(DEFAULT_MAX_TIER if ceiling is None else ceiling)


# ================================== pure functions ==================================


def interval(tier: int) -> Optional[float]:
    """Seconds between proactive looks at this tier; None while hibernating."""
    level = int(tier)
    if level < 0 or level >= len(TIERS):
        return None
    return float(TIERS[level])


def state_for_tier(tier: int) -> str:
    level = int(tier)
    if level >= HIBERNATE:
        return 'hibernating'
    if level > 4:
        return 'slowed'
    return 'active' if level <= 2 else 'awake'


def ctx_kind(context_ref: str) -> str:
    ref = str(context_ref or '')
    for prefix, kind in (('team:', 'team'), ('dm:', 'dm')):
        if ref.startswith(prefix):
            return kind
    return ''


def decay(age_s: float) -> float:
    """Weight left after age_s seconds with a 21 day half-life; a negative age (clock skew) is 0."""
    half_lives = max(0.0, float(age_s)) / DAY / HALF_LIFE_DAYS
    return 0.5**half_lives


def compute_k(n: int, count_e: int) -> float:
    """Per-reactor, per-context-kind scaling of a reaction WITHOUT reasons (6.3):
    p_s(e) = (count_e + 3) / (n + 18) and k = 1 + 0.3 * (p_bar - p_s) / p_bar * n / (n + 20),
    clamped to [0.75, 1.25]. Someone who rarely picks this emoji makes it count for more."""
    total = max(0, int(n))
    picked = max(0, int(count_e))
    share_of_emoji = (picked + _K_SMOOTH_ADD) / (total + _K_SMOOTH_N)
    trust = total / (total + _K_N0)
    k = 1.0 + _K_GAIN * (_K_PBAR - share_of_emoji) / _K_PBAR * trust
    return max(K_MIN, min(K_MAX, k))


def reaction_signal(value: Optional[str], reasons: Iterable[str] = ()) -> Optional[tuple]:
    """(kind, v0, w, personalize) for one reaction by the OWNER, or None when it makes no signal
    (only the speak/quiet axis, only a written remark, or everything cleared). Quality reasons
    beat the emoji and are not personalised; several reasons average their values."""
    known = [reason for reason in (reasons or []) if reason in REASON_VALUE]
    if known:
        average = sum(REASON_VALUE[reason] for reason in known) / len(known)
        return 'reaction_reason', average, 1.0, False
    if value not in EMOJI_SIGNAL:
        return None
    v0, weight = EMOJI_SIGNAL[value]
    return 'reaction', v0, weight, True


def score(
    signals: Iterable[dict],
    now: float,
    k_of: Optional[Callable[[dict], float]] = None,
    since: float = 0.0,
) -> dict:
    """Usefulness estimate (6.3) from the LIVE signals of one context.

    Each signal carries value, w, share, at, kind and personalize; `k_of(signal)` gives its k,
    recomputed every period. `since` marks where "new evidence" starts (max of last_change_at
    and resumed_at). Returns estimate, confidence, n_eff, u, new, engagement_new and
    last_engagement_at.
    """
    weighted_sum = 0.0
    weight_sum = 0.0
    new_weight = 0.0
    new_engagements = 0
    last_engagement = None
    for signal in signals:
        share = signal.get('share')
        weight = float(signal.get('w') or 0) * float(1.0 if share is None else share)
        value = float(signal.get('value') or 0)
        if k_of is not None and signal.get('personalize'):
            value *= float(k_of(signal))
        fading = decay(now - float(signal.get('at') or 0))
        weighted_sum += weight * value * fading
        weight_sum += weight * fading
        kind = signal.get('kind')
        at = float(signal.get('at') or 0)
        engages = kind not in _NON_ENGAGEMENT_KINDS
        if at > since and kind not in _SEED_KINDS:
            new_weight += weight * fading
            if engages:
                new_engagements += 1
        if engages:
            last_engagement = at if last_engagement is None else max(last_engagement, at)
    estimate = weighted_sum / (weight_sum + PRIOR_MASS)
    confidence = weight_sum / (weight_sum + CONF_MASS)
    return {
        'estimate': estimate,
        'confidence': confidence,
        'n_eff': weight_sum,
        'u': estimate * confidence,
        'new': new_weight,
        'engagement_new': new_engagements,
        'last_engagement_at': last_engagement,
    }


def _verdict(tier: int, direction: int, reason: str) -> dict:
    return {'tier': tier, 'dir': direction, 'reason': reason}


def _wanted_move(
    row: dict, sc: dict, now: float, tier: int, gap: float, changed_at: float, has_opportunity: bool
) -> tuple:
    """(direction, reason) before hysteresis: +1 faster, -1 slower, 0 stay."""
    usefulness = float(sc.get('u') or 0)
    fresh = float(sc.get('new') or 0)
    reason = 'hold'
    if usefulness >= UP_U and fresh >= NEW_MIN:
        if tier > _max_tier_of(row):
            return 1, 'helpful'
        # Already at the owner's ceiling: no speeding up, but the slowing rules still apply.
        reason = 'max_tier'
    if usefulness <= DOWN_U and fresh >= NEW_MIN and tier < 7:
        return -1, 'unhelpful'
    if has_opportunity:
        return 0, reason
    baseline = max(changed_at, float(row.get('resumed_at') or 0))
    last_opportunity = float(row.get('last_opp_at') or 0)
    # (A) No new engagement since the last tier change and no opportunity for two intervals.
    no_engagement = int(sc.get('engagement_new') or 0) == 0
    quiet_short = no_engagement and now - max(baseline, last_opportunity) >= 2 * gap
    # (B) Long quiet: the latest engagement (even one before the last change) and the latest
    # opportunity are both older than max(4 x interval, 3 days). Without (B) one reaction right
    # after a change would keep a fast tier forever.
    last_engagement = float(sc.get('last_engagement_at') or 0)
    quiet_for = now - max(baseline, last_opportunity, last_engagement)
    quiet_long = quiet_for >= max(LONG_QUIET_X * gap, LONG_QUIET_S)
    if quiet_short or quiet_long:
        return -1, 'low_demand'
    return 0, reason


def decide(row: dict, sc: dict, now: float, has_opportunity: bool = False) -> dict:
    """One tier review (5.3). `row` has tier, max_tier, last_change_at, last_change_dir, holds,
    resumed_at, last_opp_at; `has_opportunity` says an unconsumed opportunity (or a waiting
    reason) exists right now. Returns {tier, dir, reason}.

    Order: dwell, then faster (u >= +0.25 with new >= 1.0, never past max_tier), then slower as
    `unhelpful` (u <= -0.25 with new >= 1.0), then slower as `low_demand` (no new engagement
    since the last change and no opportunity for two intervals), else hold. Hysteresis: turning
    around needs at least one held review first. From B7 only `low_demand` leads to hibernation.
    """
    tier = int(row.get('tier', INIT_TIER))
    if tier >= HIBERNATE:
        return _verdict(tier, 0, 'hibernating')
    gap = float(TIERS[tier])
    changed_at = float(row.get('last_change_at') or row.get('resumed_at') or 0.0)
    if now - changed_at < max(2 * gap, DAY):
        return _verdict(tier, 0, 'dwell')
    direction, reason = _wanted_move(row, sc, now, tier, gap, changed_at, has_opportunity)
    if direction == 0:
        return _verdict(tier, 0, reason)
    previous = int(row.get('last_change_dir') or 0)
    if previous and direction != previous and int(row.get('holds') or 0) < 1:
        return _verdict(tier, 0, 'hysteresis')
    return _verdict(tier - direction, direction, reason)


def effective_due(
    next_due_at: Optional[float], pending_reason_at: Optional[float], busy: bool, now: float
) -> Optional[float]:
    """Merge the proactive schedule with a waiting layer-3 reason (5.1). An agent holding the busy
    lock (an A2 turn or a team turn) moves 60 s later. None: nothing is due (hibernating, no
    reason)."""
    candidates = [when for when in (next_due_at, pending_reason_at) if when is not None]
    if not candidates:
        return None
    soonest = min(candidates)
    if soonest <= now and busy:
        return now + BUSY_DEFER_S
    return soonest


def attribute(synth: str, inputs: Iterable[str]) -> dict:
    """Split one owner reaction on a synthesis across the agents behind it (6.5).

    `inputs` lists the agent of each item in the INPUT SET the host gave the synthesis step (one
    entry per step, agents may repeat). 0.8 is shared evenly over that set with a 0.6 cap per
    agent; the excess flows to whoever is still under the cap, and reaches the synthesis author
    only when everyone is capped. The author also gets 0.2, or 1.0 when the set is empty; an
    agent that both did a step and synthesised gets both parts. The total is always 1.
    """
    contributors = [str(agent) for agent in (inputs or []) if agent]
    author = str(synth or '')
    if not contributors:
        return {author: 1.0}
    slice_each = CONTRIB_INPUTS / len(contributors)
    earned: dict = {}
    for agent in contributors:
        earned[agent] = earned.get(agent, 0.0) + slice_each
    shares = {agent: min(amount, CONTRIB_CAP) for agent, amount in earned.items()}
    spill = sum(max(0.0, amount - CONTRIB_CAP) for amount in earned.values())
    to_author = 0.0
    # Pour the excess into agents still under the cap; every pass caps someone or empties it.
    while spill > 1e-12:
        open_agents = [agent for agent in shares if shares[agent] < CONTRIB_CAP - 1e-12]
        if not open_agents:
            to_author += spill
            break
        portion = spill / len(open_agents)
        spill = 0.0
        for agent in open_agents:
            taken = min(portion, CONTRIB_CAP - shares[agent])
            shares[agent] += taken
            spill += portion - taken
    shares[author] = shares.get(author, 0.0) + CONTRIB_SYNTH + to_author
    total = sum(shares.values())
    if abs(total - 1.0) > 1e-9:
        shares[author] += 1.0 - total
    return shares


# ================================== store ==================================

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pulse_meta(
  name TEXT PRIMARY KEY,
  value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS agent_pulse_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  kind TEXT NOT NULL,
  before_json TEXT NOT NULL DEFAULT '{}',
  after_json TEXT NOT NULL DEFAULT '{}',
  source TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  u REAL,
  new REAL,
  policy_version TEXT NOT NULL DEFAULT 'pulse.v1',
  payload_json TEXT NOT NULL DEFAULT '{}',
  reverted_by INTEGER,
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS agent_pulse_events_agent
  ON agent_pulse_events(agent_key, context_ref, id);
CREATE TABLE IF NOT EXISTS pulse_signals(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_ref TEXT NOT NULL,
  agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  ctx_kind TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  value REAL NOT NULL,
  w REAL NOT NULL,
  share REAL NOT NULL DEFAULT 1.0,
  reactor TEXT NOT NULL DEFAULT '',
  emoji TEXT NOT NULL DEFAULT '',
  reasons_json TEXT NOT NULL DEFAULT '[]',
  personalize INTEGER NOT NULL DEFAULT 0,
  subject_ref TEXT NOT NULL DEFAULT '',
  at REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'live',
  superseded_by TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(source_ref, agent_key),
  CHECK (status IN ('live','superseded','void')));
CREATE INDEX IF NOT EXISTS pulse_signals_ctx
  ON pulse_signals(agent_key, context_ref, status, at);
CREATE INDEX IF NOT EXISTS pulse_signals_reactor
  ON pulse_signals(reactor, ctx_kind, status);
CREATE INDEX IF NOT EXISTS pulse_signals_subject
  ON pulse_signals(subject_ref);
CREATE TABLE IF NOT EXISTS pulse_contrib(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_ref TEXT NOT NULL,
  result_ref TEXT NOT NULL DEFAULT '',
  agent_key TEXT NOT NULL,
  share REAL NOT NULL,
  role TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'live',
  inputs_json TEXT NOT NULL DEFAULT '[]',
  created_at REAL NOT NULL,
  superseded_at REAL,
  CHECK (status IN ('live','superseded','void')));
CREATE INDEX IF NOT EXISTS pulse_contrib_source
  ON pulse_contrib(source_ref, status);
CREATE TABLE IF NOT EXISTS message_seen(
  context_ref TEXT NOT NULL,
  message_id INTEGER NOT NULL,
  agent_key TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '',
  seen_at REAL NOT NULL,
  PRIMARY KEY(context_ref, message_id));
CREATE TABLE IF NOT EXISTS pulse_opportunities(
  agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  source_ref TEXT NOT NULL,
  version TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  first_seen_at REAL NOT NULL,
  consumed_at REAL,
  consumed_by TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(agent_key, context_ref, source_ref, version));
CREATE TABLE IF NOT EXISTS pulse_proactive(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  message_id INTEGER NOT NULL,
  said_at REAL NOT NULL,
  seen_at REAL,
  outcome TEXT NOT NULL DEFAULT '',
  signal_ref TEXT NOT NULL DEFAULT '',
  UNIQUE(context_ref, message_id));
CREATE TABLE IF NOT EXISTS pulse_policy_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  kind TEXT NOT NULL,
  before_json TEXT NOT NULL DEFAULT '{}',
  after_json TEXT NOT NULL DEFAULT '{}',
  source TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'observing',
  policy_version TEXT NOT NULL DEFAULT 'pulse.v1',
  base_estimate REAL NOT NULL DEFAULT 0,
  base_conf REAL NOT NULL DEFAULT 0,
  base_error REAL,
  labels INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  window_until REAL NOT NULL,
  decided_at REAL,
  decided_reason TEXT NOT NULL DEFAULT '',
  CHECK (status IN ('observing','kept','reverted')));
CREATE INDEX IF NOT EXISTS pulse_policy_changes_open
  ON pulse_policy_changes(status, agent_key);
CREATE TABLE IF NOT EXISTS pulse_proposals(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  source_ref TEXT NOT NULL,
  version TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  brief TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '',
  message_id INTEGER,
  status TEXT NOT NULL DEFAULT 'pending',
  task_id TEXT NOT NULL DEFAULT '',
  decided_by TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  decided_at REAL,
  CHECK (status IN ('pending','accepted','rejected')));
CREATE INDEX IF NOT EXISTS pulse_proposals_src
  ON pulse_proposals(agent_key, context_ref, source_ref, version);
CREATE INDEX IF NOT EXISTS pulse_proposals_msg
  ON pulse_proposals(context_ref, message_id);
CREATE TABLE IF NOT EXISTS pulse_followups(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  due_at REAL NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  created_at REAL NOT NULL,
  created_by TEXT NOT NULL DEFAULT '',
  fired_at REAL,
  closed_at REAL,
  closed_by TEXT NOT NULL DEFAULT '',
  CHECK (status IN ('pending','done','cancelled')));
CREATE INDEX IF NOT EXISTS pulse_followups_due
  ON pulse_followups(status, due_at);
CREATE INDEX IF NOT EXISTS pulse_followups_ctx
  ON pulse_followups(agent_key, context_ref, status, due_at);
"""

# Columns added to T2's `agent_pulse` (its 5.4 columns already exist). Additive with defaults
# only, so an older build still reads and writes the table.
_PULSE_COLS = (
    ('holds', 'INTEGER NOT NULL DEFAULT 0'),
    ('last_opp_at', 'REAL'),
    ('last_u', 'REAL NOT NULL DEFAULT 0'),
    ('last_new', 'REAL NOT NULL DEFAULT 0'),
    ('waiting_since', 'REAL'),
    ('reminded_at', 'REAL'),
    ('last_scan_at', 'REAL'),
    ('wake_count', 'INTEGER NOT NULL DEFAULT 0'),
    ('last_wake_why', "TEXT NOT NULL DEFAULT ''"),
    ('last_wake_at', 'REAL'),
    ('claim_token', "TEXT NOT NULL DEFAULT ''"),
    ('claim_until', 'REAL'),
    ('quota_wait', 'INTEGER NOT NULL DEFAULT 0'),
)
UPGRADE_MARK = 'pulse_v1_upgraded_at'
T3_TABLES = (
    'pulse_meta',
    'agent_pulse_events',
    'pulse_signals',
    'pulse_contrib',
    'message_seen',
    'pulse_opportunities',
    'pulse_proactive',
    'pulse_policy_changes',
    'pulse_proposals',
    'pulse_followups',
)
_PREPARED_STORES: set = set()


def _store_is_current(store) -> bool:
    """Read-only check that every table, column and the upgrade mark are already there."""
    with closing(store._conn()) as c:
        tables = {
            r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        columns = {r[1] for r in c.execute('PRAGMA table_info(agent_pulse)').fetchall()}
        upgraded = None
        if 'pulse_meta' in tables:
            upgraded = c.execute(
                'SELECT value FROM pulse_meta WHERE name=?', (UPGRADE_MARK,)
            ).fetchone()
    has_columns = all(name in columns for name, _decl in _PULSE_COLS)
    return set(T3_TABLES) <= tables and has_columns and upgraded is not None


def _migrate_agent(c, agent, now: float) -> None:
    """First upgrade of one agent (12): a running agent restarts at B3 with resumed_at = now, an
    agent with Resonance switched off is `off`. Old reactions are not backfilled as signals."""
    running = bool(agent['enabled']) and agent['status'] == 'active'
    c.execute(
        'INSERT OR IGNORE INTO agent_pulse(agent_key, context_ref, state, updated_at) '
        'VALUES(?,?,?,?)',
        (agent['agent_key'], '*', 'awake' if running else 'off', now),
    )
    if not running:
        c.execute(
            """UPDATE agent_pulse
                  SET tier=?, state='off', next_due_at=NULL, updated_at=?
                WHERE agent_key=?""",
            (INIT_TIER, now, agent['agent_key']),
        )
        return
    c.execute(
        """UPDATE agent_pulse
              SET tier=?,
                  state=CASE WHEN state IN ('paused','waiting_owner') THEN state ELSE 'awake' END,
                  resumed_at=?, last_change_at=?, last_change_dir=0, holds=0,
                  next_due_at=CASE WHEN context_ref='*' THEN NULL ELSE ? END,
                  updated_at=?
            WHERE agent_key=?""",
        (INIT_TIER, now, now, now + TIERS[INIT_TIER], now, agent['agent_key']),
    )


def _create_and_upgrade(c) -> None:
    for statement in _SCHEMA.split(';'):
        if statement.strip():
            c.execute(statement.strip())
    present = {r[1] for r in c.execute('PRAGMA table_info(agent_pulse)').fetchall()}
    for name, declaration in _PULSE_COLS:
        if name not in present:
            c.execute(f'ALTER TABLE agent_pulse ADD COLUMN {name} {declaration}')
    if c.execute('SELECT 1 FROM pulse_meta WHERE name=?', (UPGRADE_MARK,)).fetchone() is not None:
        return
    now = time.time()
    for agent in c.execute('SELECT agent_key, enabled, status FROM resonance_agents').fetchall():
        _migrate_agent(c, agent, now)
    c.execute('INSERT INTO pulse_meta(name, value) VALUES(?, ?)', (UPGRADE_MARK, str(now)))


def ensure(store, force: bool = False) -> None:
    """Create the rhythm tables (once per store per process) and run the first upgrade (12)."""
    marker = str(getattr(store, 'path', id(store)))
    if not force and marker in _PREPARED_STORES:
        return
    if _store_is_current(store):
        # Already complete: opening costs no disk write, even from the event loop.
        _PREPARED_STORES.add(marker)
        return
    # Tables, columns and upgrade in ONE transaction, i.e. one disk write.
    with store._Tx(store) as c:
        _create_and_upgrade(c)
    _PREPARED_STORES.add(marker)


def _resonance_on(c, agent_key: str) -> bool:
    found = c.execute(
        'SELECT enabled, status FROM resonance_agents WHERE agent_key=?', (agent_key,)
    ).fetchone()
    return bool(found and found['enabled'] and found['status'] == 'active')


def _event(
    c,
    agent_key: str,
    context_ref: str,
    kind: str,
    *,
    before: Any = None,
    after: Any = None,
    source: str = '',
    reason: str = '',
    u: Optional[float] = None,
    new: Optional[float] = None,
    payload: Any = None,
    at: float,
) -> int:
    """Append one row to the rhythm history and return its id."""
    values = (
        agent_key,
        context_ref,
        kind,
        _j(before or {}),
        _j(after or {}),
        str(source or ''),
        str(reason or ''),
        u,
        new,
        POLICY_VERSION,
        _j(payload or {}),
        at,
    )
    inserted = c.execute(
        """INSERT INTO agent_pulse_events(
               agent_key, context_ref, kind, before_json, after_json, source, reason, u, new,
               policy_version, payload_json, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        values,
    )
    return int(inserted.lastrowid)


def _row(c, agent_key: str, context_ref: str) -> Optional[dict]:
    found = c.execute(
        'SELECT * FROM agent_pulse WHERE agent_key=? AND context_ref=?', (agent_key, context_ref)
    ).fetchone()
    return None if found is None else dict(found)


def _update_pulse(c, agent_key: str, context_ref: str, updates: dict) -> None:
    assignments = ', '.join(f'{column}=?' for column in updates)
    c.execute(
        f'UPDATE agent_pulse SET {assignments} WHERE agent_key=? AND context_ref=?',
        (*updates.values(), agent_key, context_ref),
    )


def _live_signal_rows(c, agent_key: str, context_ref: Optional[str] = None) -> list:
    """Live signals of one context, or of every context (seed values left out) when None."""
    if context_ref is not None:
        cursor = c.execute(
            "SELECT * FROM pulse_signals WHERE agent_key=? AND context_ref=? AND status='live'",
            (agent_key, context_ref),
        )
    else:
        cursor = c.execute(
            "SELECT * FROM pulse_signals WHERE agent_key=? AND status='live' "
            "AND kind<>'context_init'",
            (agent_key,),
        )
    return [dict(r) for r in cursor.fetchall()]


def _k_table(c, reactors: Iterable[tuple], now: float) -> dict:
    """{(reactor, ctx_kind): (n, {emoji: count})} from the CURRENT history (6.3: k is recomputed
    each period). Each source event counts once (one reaction split over several agents is still
    one reaction); only live reactions without reasons up to `now`."""
    table = {}
    for reactor, kind in set(reactors):
        tallies = c.execute(
            """SELECT emoji, COUNT(DISTINCT source_ref) AS n
                 FROM pulse_signals
                WHERE reactor=? AND ctx_kind=? AND kind='reaction' AND status='live' AND at<=?
                GROUP BY emoji""",
            (reactor, kind, now),
        ).fetchall()
        per_emoji = {r['emoji']: int(r['n']) for r in tallies}
        table[(reactor, kind)] = (sum(per_emoji.values()), per_emoji)
    return table


def _score_signals(c, rows: list, now: float, since: float) -> dict:
    personalised = [(s['reactor'], s['ctx_kind']) for s in rows if s.get('personalize')]
    history = _k_table(c, personalised, now)

    def k_for(signal):
        total, per_emoji = history.get((signal['reactor'], signal['ctx_kind']), (0, {}))
        return compute_k(total, per_emoji.get(signal['emoji'], 0))

    return score(rows, now, k_for, since)


def _overall_score(c, agent_key: str, now: float) -> dict:
    return _score_signals(c, _live_signal_rows(c, agent_key, None), now, 0.0)


def _star_row(c, agent_key: str, running: bool, now: float) -> dict:
    """The agent's summary row `*`, created on first use."""
    star = _row(c, agent_key, '*')
    if star is not None:
        return star
    c.execute(
        'INSERT INTO agent_pulse(agent_key, context_ref, state, resumed_at, updated_at) '
        'VALUES(?,?,?,?,?)',
        (agent_key, '*', 'awake' if running else 'off', now if running else None, now),
    )
    return _row(c, agent_key, '*')


def _pulse_row_tx(c, agent_key: str, context_ref: str, now: float) -> dict:
    """The rhythm row of (agent, context), created when missing.

    A new context starts at B3 (never faster than the owner's ceiling), inherits resumed_at,
    max_tier and the off or paused state of the `*` row, and gets one seed signal worth 0.5 x the
    agent's overall evidence (6.3), which does not count as new evidence.
    """
    existing = _row(c, agent_key, context_ref)
    if existing is not None:
        return existing
    running = _resonance_on(c, agent_key)
    star = _star_row(c, agent_key, running, now)
    if context_ref == '*':
        return star
    resumed = star.get('resumed_at')
    if resumed is None:
        resumed = now if running else None
    star_state = star.get('state')
    if not running or star_state == 'off':
        state = 'off'
    elif star_state == 'paused':
        state = 'paused'
    else:
        state = 'awake'
    ceiling = _max_tier_of(star)
    start_tier = max(INIT_TIER, ceiling)  # never faster than the owner's ceiling (T3 review P3)
    c.execute(
        """INSERT INTO agent_pulse(
               agent_key, context_ref, state, tier, next_due_at, last_change_at, resumed_at,
               max_tier, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            agent_key,
            context_ref,
            state,
            start_tier,
            now + TIERS[start_tier] if state == 'awake' else None,
            now,
            resumed,
            ceiling,
            now,
        ),
    )
    overall = _overall_score(c, agent_key, now)
    if overall['n_eff'] > 0:
        seed_weight = min(1.0, CONTEXT_INIT_FACTOR * overall['n_eff'])
        seed_value = max(-1.0, min(1.0, overall['estimate']))
        c.execute(
            """INSERT OR IGNORE INTO pulse_signals(
                   source_ref, agent_key, context_ref, ctx_kind, kind, value, w, share, at,
                   created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f'init:{agent_key}:{context_ref}',
                agent_key,
                context_ref,
                ctx_kind(context_ref),
                'context_init',
                seed_value,
                seed_weight,
                1.0,
                now,
                now,
                now,
            ),
        )
    _event(
        c,
        agent_key,
        context_ref,
        'context_created',
        after={'tier': start_tier, 'state': state},
        source='host',
        payload={'init_estimate': overall['estimate'], 'init_n_eff': overall['n_eff']},
        at=now,
    )
    return _row(c, agent_key, context_ref)


def ensure_row(store, agent_key: str, context_ref: str, at: Optional[float] = None) -> dict:
    ensure(store)
    with store._Tx(store) as c:
        return _pulse_row_tx(c, str(agent_key), str(context_ref), _now(at))


# ------------------------------- signals (6.1, 6.3) -------------------------------


def record_signal(
    store,
    *,
    source_ref: str,
    agent_key: str,
    context_ref: str,
    kind: str,
    value: float,
    w: float,
    share: float = 1.0,
    reactor: str = '',
    emoji: str = '',
    reasons: Iterable[str] = (),
    at: Optional[float] = None,
    subject_ref: str = '',
    personalize: Optional[bool] = None,
) -> bool:
    """Store ONE signal, idempotent on (source_ref, agent_key): a repeat returns False and writes
    nothing. A reaction by an agent (reactor `agent:...`) is never a signal, so agents cannot
    reward themselves. Each source event contributes |w * v| <= 1. `personalize` defaults to
    True for a reaction without reasons."""
    ensure(store)
    source = str(source_ref or '').strip()
    key = str(agent_key or '').strip()
    context = str(context_ref or '').strip()
    if not (source and key and context) or context == '*':
        raise ValueError('thiếu source_ref, agent_key hay context_ref')
    if kind not in SIGNAL_KINDS:
        raise ValueError(f'loại tín hiệu không hợp lệ: {kind}')
    if str(reactor or '').startswith('agent:'):
        return False
    number, weight, portion = float(value), float(w), float(share)
    if abs(weight * number) > 1.0 + 1e-9:
        raise ValueError('mỗi sự kiện nguồn đóng góp |w·v| ≤ 1')
    if not 0.0 < portion <= 1.0 + 1e-9:
        raise ValueError('share phải trong (0, 1]')
    when = _now(at)
    personal = kind == 'reaction' if personalize is None else bool(personalize)
    with store._Tx(store) as c:
        duplicate = c.execute(
            'SELECT 1 FROM pulse_signals WHERE source_ref=? AND agent_key=?', (source, key)
        ).fetchone()
        if duplicate:
            return False
        _pulse_row_tx(c, key, context, when)
        c.execute(
            """INSERT INTO pulse_signals(
                   source_ref, agent_key, context_ref, ctx_kind, kind, value, w, share, reactor,
                   emoji, reasons_json, personalize, subject_ref, at, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source,
                key,
                context,
                ctx_kind(context),
                kind,
                number,
                weight,
                min(1.0, portion),
                str(reactor or ''),
                str(emoji or ''),
                _j(list(reasons or [])),
                1 if personal else 0,
                str(subject_ref or ''),
                when,
                time.time(),
                time.time(),
            ),
        )
    return True


def record_reaction(
    store,
    *,
    source_ref: str,
    agent_key: str,
    context_ref: str,
    value: Optional[str],
    reasons: Iterable[str] = (),
    reactor: str = 'owner',
    share: float = 1.0,
    at: Optional[float] = None,
    subject_ref: str = '',
) -> bool:
    """Signal for one owner reaction (table 6.1). Speak/quiet only or a remark only: no signal."""
    mapped = reaction_signal(value, reasons)
    if mapped is None:
        return False
    kind, v0, weight, personal = mapped
    return record_signal(
        store,
        source_ref=source_ref,
        agent_key=agent_key,
        context_ref=context_ref,
        kind=kind,
        value=v0,
        w=weight,
        share=share,
        reactor=reactor,
        emoji=str(value or ''),
        reasons=list(reasons or []),
        at=at,
        subject_ref=subject_ref,
        personalize=personal,
    )


def record_host_event(
    store,
    *,
    event: str,
    source_ref: str,
    agents: dict,
    context_ref: str,
    at: Optional[float] = None,
    subject_ref: str = '',
) -> list:
    """Signals from a host event (proposal accepted, decision taken, request revised after a
    result, cancelled, objective check). `agents` maps agent_key to its share (summing to 1).
    Returns the agents written."""
    if event not in HOST_EVENT:
        raise ValueError(f'sự kiện host không hợp lệ: {event}')
    v0, weight = HOST_EVENT[event]
    written = []
    for key, share in (agents or {}).items():
        if not key or not share > 0:
            continue
        stored = record_signal(
            store,
            source_ref=source_ref,
            agent_key=key,
            context_ref=context_ref,
            kind='host_event',
            value=v0,
            w=weight,
            share=share,
            emoji=event,
            at=at,
            subject_ref=subject_ref,
            personalize=False,
        )
        if stored:
            written.append(key)
    return written


def record_objective(
    store,
    *,
    goal_id: str,
    revision: int,
    passed: bool,
    agents: dict,
    context_ref: str,
    at: Optional[float] = None,
) -> str:
    """Objective check (6.1, +-0.5 at w 0.8): ONE signal for the FINAL verdict of each (goal,
    revision), source `obj:<goal_id>:<revision>`, never for intermediate checks inside the work
    loop. If the final verdict flips (a revision parked for budget passes after the owner raises
    the budget), the value of that same signal is corrected instead of adding a row.
    Returns "recorded", "unchanged", "changed" or "none"."""
    ensure(store)
    source = f'obj:{goal_id}:{int(revision)}'
    event = 'objective_pass' if passed else 'objective_fail'
    v0 = HOST_EVENT[event][0]
    when = _now(at)
    with store._Tx(store) as c:
        live = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM pulse_signals WHERE source_ref=? AND status='live'", (source,)
            ).fetchall()
        ]
        if live:
            if all(abs(float(r['value']) - v0) < 1e-12 for r in live):
                return 'unchanged'
            c.execute(
                'UPDATE pulse_signals SET value=?, emoji=?, at=?, updated_at=? '
                "WHERE source_ref=? AND status='live'",
                (v0, event, when, time.time(), source),
            )
            for previous in live:
                _event(
                    c,
                    previous['agent_key'],
                    previous['context_ref'],
                    'objective_changed',
                    before={'value': previous['value']},
                    after={'value': v0},
                    source='host',
                    reason=event,
                    payload={'source_ref': source},
                    at=when,
                )
            return 'changed'
    written = record_host_event(
        store,
        event=event,
        source_ref=source,
        agents=agents,
        context_ref=context_ref,
        at=when,
        subject_ref=f'goal:{goal_id}:{int(revision)}',
    )
    return 'recorded' if written else 'none'


def supersede_signal(store, source_ref: str, by_ref: str) -> int:
    """A replaced reaction: the old rows point at the new source (6.3), for every agent of that
    source. Values never add up."""
    ensure(store)
    with store._Tx(store) as c:
        c.execute(
            "UPDATE pulse_contrib SET status='superseded', superseded_at=? "
            "WHERE source_ref=? AND status='live'",
            (time.time(), str(source_ref)),
        )
        replaced = c.execute(
            "UPDATE pulse_signals SET status='superseded', superseded_by=?, updated_at=? "
            "WHERE source_ref=? AND status='live'",
            (str(by_ref or ''), time.time(), str(source_ref)),
        )
        return replaced.rowcount


def void_signal(store, source_ref: str) -> int:
    """The source is gone (message or agent deleted): `void` for every agent of it."""
    ensure(store)
    with store._Tx(store) as c:
        voided = c.execute(
            "UPDATE pulse_signals SET status='void', updated_at=? "
            "WHERE source_ref=? AND status<>'void'",
            (time.time(), str(source_ref)),
        ).rowcount
        c.execute(
            "UPDATE pulse_contrib SET status='void' WHERE source_ref=? AND status='live'",
            (str(source_ref),),
        )
        return voided


def void_subject(store, prefix: str) -> int:
    """A message or session was deleted: every signal whose subject_ref starts with prefix goes."""
    ensure(store)
    stem = str(prefix or '')
    if not stem:
        return 0
    pattern = stem.replace('%', '') + '%'
    with store._Tx(store) as c:
        return c.execute(
            "UPDATE pulse_signals SET status='void', updated_at=? "
            "WHERE subject_ref LIKE ? AND status<>'void'",
            (time.time(), pattern),
        ).rowcount


def void_agent(store, agent_key: str) -> int:
    ensure(store)
    with store._Tx(store) as c:
        return c.execute(
            "UPDATE pulse_signals SET status='void', updated_at=? "
            "WHERE agent_key=? AND status<>'void'",
            (time.time(), str(agent_key)),
        ).rowcount


def signals(
    store, agent_key: str, context_ref: Optional[str] = None, status: Optional[str] = None
) -> list:
    ensure(store)
    filters = ['agent_key=?']
    params = [str(agent_key)]
    for column, wanted in (('context_ref', context_ref), ('status', status)):
        if wanted is not None:
            filters.append(f'{column}=?')
            params.append(str(wanted))
    query = 'SELECT * FROM pulse_signals WHERE ' + ' AND '.join(filters) + ' ORDER BY id'
    with closing(store._conn()) as c:
        return [dict(r) for r in c.execute(query, params).fetchall()]


# ------------------------------- contributions (6.5) -------------------------------


def _contrib_role(agent: str, synth: str, inputs: list) -> str:
    if agent != synth:
        return 'input'
    if agent in inputs:
        return 'merged'
    return 'synth' if inputs else 'author'


def record_contrib(
    store,
    *,
    source_ref: str,
    result_ref: str,
    synth: str,
    inputs: Iterable[str],
    context_ref: str,
    value: Optional[str] = None,
    reasons: Iterable[str] = (),
    reactor: str = 'owner',
    at: Optional[float] = None,
    subject_ref: str = '',
    signal: Optional[tuple] = None,
) -> dict:
    """One owner reaction on the synthesis `result_ref`, split over the input set the host
    recorded (`inputs`, the agent of each item). Writes `pulse_contrib` plus one `pulse_signals`
    row per agent with its share (the synthesis author gets no separate direct signal for the
    same source). Calling again with the same result_ref changes nothing; a different result
    (the synthesis was replaced) supersedes the old split and recomputes it, never adding up.
    Returns {agent_key: share}."""
    ensure(store)
    if str(reactor or '').startswith('agent:'):
        return {}  # agents do not reward each other, not even through a synthesis
    mapped = signal or reaction_signal(value, reasons)
    authors = [str(agent) for agent in (inputs or []) if agent]
    split = attribute(synth, authors)
    if mapped is None:
        return {}
    kind, v0, weight, personal = mapped
    when = _now(at)
    source = str(source_ref)
    result = str(result_ref)
    with store._Tx(store) as c:
        live = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM pulse_contrib WHERE source_ref=? AND status='live'", (source,)
            ).fetchall()
        ]
        if live and all(r['result_ref'] == result for r in live):
            return {r['agent_key']: r['share'] for r in live}
        if live:
            c.execute(
                "UPDATE pulse_contrib SET status='superseded', superseded_at=? "
                "WHERE source_ref=? AND status='live'",
                (when, source),
            )
        for agent, share in split.items():
            c.execute(
                'INSERT INTO pulse_contrib(source_ref, result_ref, agent_key, share, role, '
                'inputs_json, created_at) VALUES(?,?,?,?,?,?,?)',
                (
                    source,
                    result,
                    agent,
                    share,
                    _contrib_role(agent, synth, authors),
                    _j(authors),
                    when,
                ),
            )
        previous = {
            r['agent_key']: dict(r)
            for r in c.execute(
                'SELECT * FROM pulse_signals WHERE source_ref=?', (source,)
            ).fetchall()
        }
        if previous and all(r['status'] == 'void' for r in previous.values()):
            # The source was deleted (message or agent): no new split, no revival (T3 review P3).
            return {}
        for agent, old in previous.items():
            if agent not in split and old['status'] == 'live':
                c.execute(
                    "UPDATE pulse_signals SET status='superseded', superseded_by=?, updated_at=? "
                    'WHERE id=?',
                    (f'{source}#{result_ref}', time.time(), old['id']),
                )
        for agent, share in split.items():
            _pulse_row_tx(c, agent, context_ref, when)
            old = previous.get(agent)
            if old is not None:
                if old['status'] == 'void':
                    continue  # a deleted agent's row stays void
                c.execute(
                    "UPDATE pulse_signals SET share=?, status='live', superseded_by='', updated_at=? "
                    'WHERE id=?',
                    (min(1.0, share), time.time(), old['id']),
                )
                continue
            c.execute(
                """INSERT INTO pulse_signals(
                       source_ref, agent_key, context_ref, ctx_kind, kind, value, w, share,
                       reactor, emoji, reasons_json, personalize, subject_ref, at, created_at,
                       updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    source,
                    agent,
                    context_ref,
                    ctx_kind(context_ref),
                    kind,
                    v0,
                    weight,
                    min(1.0, share),
                    reactor,
                    str(value or ''),
                    _j(list(reasons or [])),
                    1 if personal else 0,
                    subject_ref,
                    when,
                    time.time(),
                    time.time(),
                ),
            )
    return split


def contrib(store, source_ref: str, live_only: bool = True) -> list:
    ensure(store)
    query = 'SELECT * FROM pulse_contrib WHERE source_ref=?'
    if live_only:
        query += " AND status='live'"
    with closing(store._conn()) as c:
        return [dict(r) for r in c.execute(query + ' ORDER BY id', (str(source_ref),)).fetchall()]


# --------------------------- review, wake, state (5.2-5.4) ---------------------------


def _due_after(now: float, tier: int) -> Optional[float]:
    return now + TIERS[tier] if tier < HIBERNATE else None


def evaluate(
    store,
    agent_key: str,
    context_ref: str,
    at: Optional[float] = None,
    *,
    has_opportunity: bool = False,
    count_wake: bool = False,
    source: str = 'schedule',
) -> dict:
    """One review of (agent, context): rescore (k recomputed from current history), apply
    `decide`, and log before/after in `agent_pulse_events` when the tier moves. Only scheduled
    states (active, awake, slowed) can move; any other state just gets the fresh estimate.
    Returns tier_before, tier, state, changed, reason, u, new, estimate, confidence, n_eff."""
    ensure(store)
    when = _now(at)
    key, context = str(agent_key), str(context_ref)
    with store._Tx(store) as c:
        row = _pulse_row_tx(c, key, context, when)
        since = max(float(row.get('last_change_at') or 0), float(row.get('resumed_at') or 0))
        sc = _score_signals(c, _live_signal_rows(c, key, context), when, since)
        current_tier = int(row['tier'])
        outcome = {
            'tier_before': current_tier,
            'tier': current_tier,
            'state': row['state'],
            'changed': False,
            'reason': 'not_scheduled',
            'u': sc['u'],
            'new': sc['new'],
            'estimate': sc['estimate'],
            'confidence': sc['confidence'],
            'n_eff': sc['n_eff'],
        }
        updates = {
            'estimate': sc['estimate'],
            'confidence': sc['confidence'],
            'n_eff': sc['n_eff'],
            'last_u': sc['u'],
            'last_new': sc['new'],
            'last_eval_at': when,
            'updated_at': when,
        }
        if has_opportunity:
            updates['last_opp_at'] = when
            row['last_opp_at'] = when
        if row['state'] in SCHEDULED:
            verdict = decide(row, sc, when, has_opportunity)
            outcome['reason'] = verdict['reason']
            if not verdict['dir']:
                updates['holds'] = int(row.get('holds') or 0) + 1
            else:
                moved_to = int(verdict['tier'])
                moved_state = state_for_tier(moved_to)
                updates.update(
                    tier=moved_to,
                    state=moved_state,
                    last_change_at=when,
                    last_change_dir=verdict['dir'],
                    holds=0,
                    next_due_at=_due_after(when, moved_to),
                )
                _event(
                    c,
                    key,
                    context,
                    'tier_change',
                    before={'tier': current_tier, 'state': row['state']},
                    after={'tier': moved_to, 'state': moved_state},
                    source=source,
                    reason=verdict['reason'],
                    u=sc['u'],
                    new=sc['new'],
                    at=when,
                )
                outcome.update(tier=moved_to, state=moved_state, changed=True)
            if count_wake and outcome['state'] in ('active', 'awake'):
                updates['scan_counter'] = int(row.get('scan_counter') or 0) + 1
        _update_pulse(c, key, context, updates)
    return outcome


OWNER_WAKES = ('owner_message', 'direct_call', 'owner_reply', 'new_job', 'manual')


def wake(store, agent_key: str, context_ref: str, why: str, at: Optional[float] = None) -> bool:
    """Wake up (5.2): new tier = min(current, B3), so a faster tier is kept, and the estimate,
    memory and history stay as they are. Triggered by a direct call, an owner message, a new job,
    a valid new reaction or a related structured event. `paused` and `off` change nothing
    (False); `waiting_owner` only lifts for the owner (reply, call, new job)."""
    ensure(store)
    when = _now(at)
    key, context = str(agent_key), str(context_ref)
    if not key or not context or context == '*':
        return False
    with store._Tx(store) as c:
        row = _pulse_row_tx(c, key, context, when)
        state = row['state']
        if state in ('paused', 'off'):
            return False
        if state == 'waiting_owner' and why not in OWNER_WAKES:
            return False
        tier = int(row['tier'])
        # min(tier, B3), but never faster than the owner's ceiling (T3 review P3: a B4-B7
        # ceiling used to be woken back to B3).
        new_tier = max(min(tier, INIT_TIER), _max_tier_of(row))
        new_state = state_for_tier(new_tier)
        due = _due_after(when, new_tier)
        if due is not None and row.get('next_due_at') is not None and tier < HIBERNATE:
            due = min(float(row['next_due_at']), due)
        updates = {
            'state': new_state,
            'wake_count': int(row.get('wake_count') or 0) + 1,
            'last_wake_why': str(why),
            'last_wake_at': when,
            'updated_at': when,
            'waiting_since': None,
            'reminded_at': None,
            'next_due_at': due,
        }
        if new_tier != tier:
            updates.update(tier=new_tier, last_change_at=when, last_change_dir=+1, holds=0)
            _event(
                c,
                key,
                context,
                'tier_change',
                before={'tier': tier, 'state': state},
                after={'tier': new_tier, 'state': new_state},
                source=str(why),
                reason='wake',
                at=when,
            )
        elif state == 'waiting_owner':
            _event(
                c,
                key,
                context,
                'waiting_done',
                before={'state': state},
                after={'state': new_state},
                source=str(why),
                at=when,
            )
        _update_pulse(c, key, context, updates)
        return True


def _state_change(requested: str, row: dict, now: float) -> Optional[dict]:
    """Columns to write for one row under a requested state, or None when the row is skipped."""
    current = row['state']
    is_summary = row['context_ref'] == '*'
    if requested == 'paused':
        return None if current in ('off', 'paused') else {'state': 'paused'}
    if requested == 'resume':
        if current != 'paused':
            return None
        tier = int(row['tier'])
        due = None if tier >= HIBERNATE or is_summary else now + TIERS[tier]
        return {'state': state_for_tier(tier), 'next_due_at': due}
    if requested == 'waiting_owner':
        if current in ('off', 'paused') or is_summary:
            return None
        return {'state': 'waiting_owner', 'waiting_since': now, 'reminded_at': None}
    if requested == 'off':
        return None if current == 'off' else {'state': 'off', 'next_due_at': None}
    start_tier = max(INIT_TIER, _max_tier_of(row))
    return {
        'state': 'awake',
        'tier': start_tier,
        'resumed_at': now,
        'last_change_at': now,
        'last_change_dir': 0,
        'holds': 0,
        'next_due_at': None if is_summary else now + TIERS[start_tier],
    }


def set_state(
    store,
    agent_key: str,
    context_ref: str,
    state: str,
    by: str = 'owner',
    at: Optional[float] = None,
) -> int:
    """State change by the owner or the host: `paused` (Pause), `resume`, `waiting_owner`, `off`
    (Resonance switched off), `on` (switched back on: every context to B3, old estimate kept,
    resumed_at = now). context_ref '*' means every row of the agent. Returns rows changed. Only
    the PROACTIVE part stops: accepted work, deadlines, goals and direct calls never read this."""
    ensure(store)
    when = _now(at)
    key, context = str(agent_key), str(context_ref or '*')
    if state not in ('paused', 'resume', 'waiting_owner', 'off', 'on'):
        raise ValueError(f'trạng thái không hợp lệ: {state}')
    with store._Tx(store) as c:
        _pulse_row_tx(c, key, context, when)
        if context == '*':
            cursor = c.execute('SELECT * FROM agent_pulse WHERE agent_key=?', (key,))
        else:
            cursor = c.execute(
                'SELECT * FROM agent_pulse WHERE agent_key=? AND context_ref=?', (key, context)
            )
        changed = 0
        for row in [dict(r) for r in cursor.fetchall()]:
            updates = _state_change(state, row, when)
            if updates is None:
                continue
            updates['updated_at'] = when
            _update_pulse(c, key, row['context_ref'], updates)
            _event(
                c,
                key,
                row['context_ref'],
                state,
                before={'state': row['state'], 'tier': int(row['tier'])},
                after={
                    column: updates[column] for column in ('state', 'tier') if column in updates
                },
                source=str(by),
                at=when,
            )
            changed += 1
        return changed


def reset(
    store, agent_key: str, context_ref: str, by: str = 'owner', at: Optional[float] = None
) -> bool:
    """Reset one context's rhythm: back to B3, and evidence before now no longer counts as new
    (resumed_at = now for that context). History and estimate stay; paused or off stays."""
    ensure(store)
    when = _now(at)
    key, context = str(agent_key), str(context_ref)
    if context == '*':
        raise ValueError('chọn một ngữ cảnh để đặt lại')
    with store._Tx(store) as c:
        row = _pulse_row_tx(c, key, context, when)
        state = row['state'] if row['state'] in ('paused', 'off') else 'awake'
        start_tier = max(INIT_TIER, _max_tier_of(row))
        due = when + TIERS[start_tier] if state == 'awake' else None
        c.execute(
            """UPDATE agent_pulse
                  SET tier=?, state=?, last_change_at=?, last_change_dir=0, holds=0, resumed_at=?,
                      scan_counter=0, next_due_at=?, updated_at=?
                WHERE agent_key=? AND context_ref=?""",
            (start_tier, state, when, when, due, when, key, context),
        )
        _event(
            c,
            key,
            context,
            'reset',
            before={'tier': int(row['tier']), 'state': row['state']},
            after={'tier': start_tier, 'state': state},
            source=str(by),
            at=when,
        )
    return True


def revert(
    store, agent_key: str, event_id: int, by: str = 'owner', at: Optional[float] = None
) -> Optional[dict]:
    """Undo ONE tier change (`tier_change`): back to that event's previous tier, logged as
    `revert`. Already undone, or not a tier change of this agent: None."""
    ensure(store)
    when = _now(at)
    with store._Tx(store) as c:
        change = c.execute(
            'SELECT * FROM agent_pulse_events WHERE id=? AND agent_key=?',
            (int(event_id), str(agent_key)),
        ).fetchone()
        if change is None or change['kind'] != 'tier_change' or change['reverted_by'] is not None:
            return None
        earlier = _jl(change['before_json'], {})
        row = _row(c, change['agent_key'], change['context_ref'])
        if row is None or 'tier' not in earlier:
            return None
        current_tier = int(row['tier'])
        target = max(_max_tier_of(row), int(earlier['tier']))
        if row['state'] in ('paused', 'off', 'waiting_owner'):
            state = row['state']
        else:
            state = state_for_tier(target)
        if target < current_tier:
            direction = 1
        elif target > current_tier:
            direction = -1
        else:
            direction = 0
        due = when + TIERS[target] if state in SCHEDULED and target < HIBERNATE else None
        c.execute(
            """UPDATE agent_pulse
                  SET tier=?, state=?, last_change_at=?, last_change_dir=?, holds=0,
                      next_due_at=?, updated_at=?
                WHERE agent_key=? AND context_ref=?""",
            (target, state, when, direction, due, when, change['agent_key'], change['context_ref']),
        )
        undo_id = _event(
            c,
            change['agent_key'],
            change['context_ref'],
            'revert',
            before={'tier': current_tier, 'state': row['state']},
            after={'tier': target, 'state': state},
            source=str(by),
            reason=f'event:{int(event_id)}',
            at=when,
        )
        c.execute(
            'UPDATE agent_pulse_events SET reverted_by=? WHERE id=?', (undo_id, int(event_id))
        )
        return {'tier': target, 'state': state, 'event_id': undo_id}


def set_max_tier(
    store, agent_key: str, tier: int, by: str = 'owner', at: Optional[float] = None
) -> int:
    """`max_tier`, the fastest rhythm allowed (section 9), set by the OWNER only (down to B0). A
    team lead, even with full rights, cannot raise it: any caller other than `owner` is refused.
    A context running faster than the new ceiling slows down to it."""
    if str(by) != 'owner':
        raise PermissionError('chỉ chủ mới đổi được nhịp nhanh nhất')
    ceiling = int(tier)
    if ceiling < 0 or ceiling > 7:
        raise ValueError('bậc không hợp lệ')
    ensure(store)
    when = _now(at)
    key = str(agent_key)
    with store._Tx(store) as c:
        _pulse_row_tx(c, key, '*', when)
        agent_rows = [
            dict(r)
            for r in c.execute('SELECT * FROM agent_pulse WHERE agent_key=?', (key,)).fetchall()
        ]
        for row in agent_rows:
            updates = {'max_tier': ceiling, 'updated_at': when}
            if row['context_ref'] != '*' and int(row['tier']) < ceiling:
                updates.update(tier=ceiling, last_change_at=when, last_change_dir=-1, holds=0)
                if row['state'] in SCHEDULED:
                    updates['state'] = state_for_tier(ceiling)
                    updates['next_due_at'] = when + TIERS[ceiling]
            _update_pulse(c, key, row['context_ref'], updates)
        previous = agent_rows[0]['max_tier'] if agent_rows else DEFAULT_MAX_TIER
        _event(
            c,
            key,
            '*',
            'max_tier',
            before={'max_tier': previous},
            after={'max_tier': ceiling},
            source='owner',
            at=when,
        )
        return len(agent_rows)


def row(store, agent_key: str, context_ref: str) -> Optional[dict]:
    ensure(store)
    with closing(store._conn()) as c:
        return _row(c, str(agent_key), str(context_ref))


def rows(store, agent_key: str) -> list:
    ensure(store)
    with closing(store._conn()) as c:
        cursor = c.execute(
            'SELECT * FROM agent_pulse WHERE agent_key=? ORDER BY context_ref', (str(agent_key),)
        )
        return [dict(r) for r in cursor.fetchall()]


def _decoded_event(raw) -> dict:
    entry = dict(raw)
    for column in ('before', 'after', 'payload'):
        entry[column] = _jl(entry.pop(f'{column}_json'), {})
    return entry


def events(
    store,
    agent_key: str,
    context_ref: Optional[str] = None,
    kinds: Optional[Iterable[str]] = None,
    limit: int = 50,
) -> list:
    ensure(store)
    query = 'SELECT * FROM agent_pulse_events WHERE agent_key=?'
    params = [str(agent_key)]
    if context_ref is not None:
        query += ' AND context_ref=?'
        params.append(str(context_ref))
    wanted_kinds = list(kinds or [])
    if wanted_kinds:
        placeholders = ','.join('?' for _ in wanted_kinds)
        query += f' AND kind IN ({placeholders})'
        params.extend(wanted_kinds)
    query += ' ORDER BY id DESC LIMIT ?'
    with closing(store._conn()) as c:
        return [_decoded_event(r) for r in c.execute(query, (*params, int(limit))).fetchall()]


def record_event(
    store,
    agent_key: str,
    context_ref: str,
    kind: str,
    *,
    source: str = 'host',
    reason: str = '',
    payload: Any = None,
    at: Optional[float] = None,
) -> int:
    ensure(store)
    with store._Tx(store) as c:
        return _event(
            c,
            str(agent_key),
            str(context_ref),
            kind,
            source=source,
            reason=reason,
            payload=payload,
            at=_now(at),
        )


# ------------------------------- opportunities (5.5) -------------------------------


def fresh_opportunities(
    store, agent_key: str, context_ref: str, items: Iterable[dict], at: Optional[float] = None
) -> list:
    """Filter the opportunity list built in code. Each one is keyed by (source_ref, version); once
    consumed it stays out (even when the previous scan answered `none`) until its source has a
    new version. New opportunities get their first_seen_at."""
    ensure(store)
    when = _now(at)
    unconsumed = []
    with store._Tx(store) as c:
        for item in items or []:
            source = str(item.get('source_ref') or '')
            version = str(item.get('version') or '')
            if not source:
                continue
            known = c.execute(
                'SELECT consumed_at FROM pulse_opportunities '
                'WHERE agent_key=? AND context_ref=? AND source_ref=? AND version=?',
                (agent_key, context_ref, source, version),
            ).fetchone()
            if known is None:
                c.execute(
                    'INSERT INTO pulse_opportunities(agent_key, context_ref, source_ref, version, '
                    'kind, first_seen_at) VALUES(?,?,?,?,?,?)',
                    (agent_key, context_ref, source, version, str(item.get('kind') or ''), when),
                )
            elif known['consumed_at'] is not None:
                continue
            unconsumed.append(dict(item, source_ref=source, version=version))
    return unconsumed


def consume_opportunities(
    store,
    agent_key: str,
    context_ref: str,
    items: Iterable[dict],
    by: str,
    at: Optional[float] = None,
) -> int:
    ensure(store)
    when = _now(at)
    consumed = 0
    with store._Tx(store) as c:
        for item in items or []:
            consumed += c.execute(
                'UPDATE pulse_opportunities SET consumed_at=?, consumed_by=? '
                'WHERE agent_key=? AND context_ref=? AND source_ref=? AND version=? '
                'AND consumed_at IS NULL',
                (
                    when,
                    str(by),
                    agent_key,
                    context_ref,
                    str(item.get('source_ref')),
                    str(item.get('version') or ''),
                ),
            ).rowcount
    return consumed


# ------------------------------ scan proposals (5.5, 6.1) ------------------------------


def record_proposal(
    store,
    *,
    agent_key: str,
    context_ref: str,
    source_ref: str,
    version: str,
    title: str,
    brief: str = '',
    session_id: str = '',
    message_id: Optional[int] = None,
    at: Optional[float] = None,
) -> int:
    ensure(store)
    values = (
        str(agent_key),
        str(context_ref),
        str(source_ref),
        str(version or ''),
        str(title)[:160],
        str(brief or '')[:4000],
        str(session_id or ''),
        message_id,
        _now(at),
    )
    with store._Tx(store) as c:
        inserted = c.execute(
            'INSERT INTO pulse_proposals(agent_key, context_ref, source_ref, version, title, '
            'brief, session_id, message_id, created_at) VALUES(?,?,?,?,?,?,?,?,?)',
            values,
        )
        return int(inserted.lastrowid)


def proposal_blocked(
    store, agent_key: str, context_ref: str, source_ref: str, version: str
) -> bool:
    """No reopening without new facts (5.5): once a proposal exists for the same source and
    version (pending, rejected or accepted) it is not proposed again; a new version may be."""
    ensure(store)
    with closing(store._conn()) as c:
        hit = c.execute(
            'SELECT 1 FROM pulse_proposals '
            'WHERE agent_key=? AND context_ref=? AND source_ref=? AND version=? LIMIT 1',
            (str(agent_key), str(context_ref), str(source_ref), str(version or '')),
        ).fetchone()
    return hit is not None


def proposal(
    store,
    proposal_id: Optional[int] = None,
    *,
    context_ref: str = '',
    message_id: Optional[int] = None,
) -> Optional[dict]:
    ensure(store)
    with closing(store._conn()) as c:
        if proposal_id is None:
            found = c.execute(
                'SELECT * FROM pulse_proposals WHERE context_ref=? AND message_id=? '
                'ORDER BY id DESC LIMIT 1',
                (str(context_ref), int(message_id)),
            ).fetchone()
        else:
            found = c.execute(
                'SELECT * FROM pulse_proposals WHERE id=?', (int(proposal_id),)
            ).fetchone()
        return dict(found) if found else None


def decide_proposal(
    store,
    proposal_id: int,
    decision: str,
    by: str = 'owner',
    task_id: str = '',
    signal: bool = True,
    at: Optional[float] = None,
) -> Optional[dict]:
    """The owner (or a team lead allowed to) accepts (+0.6 at w 0.8) or rejects (-0.4 at w 0.8)
    ONE pending proposal, compare-and-set. `signal` is False when the caller already wrote a
    signal under its own source (the proposal card in a team). Already decided: None."""
    if decision not in ('accepted', 'rejected'):
        raise ValueError('quyết định không hợp lệ')
    ensure(store)
    when = _now(at)
    verb = 'accept' if decision == 'accepted' else 'reject'
    with store._Tx(store) as c:
        claimed = c.execute(
            'UPDATE pulse_proposals SET status=?, decided_by=?, decided_at=?, task_id=? '
            "WHERE id=? AND status='pending'",
            (decision, str(by), when, str(task_id or ''), int(proposal_id)),
        ).rowcount
        if not claimed:
            return None
        decided = dict(
            c.execute('SELECT * FROM pulse_proposals WHERE id=?', (int(proposal_id),)).fetchone()
        )
        running = _resonance_on(c, decided['agent_key'])
        _event(
            c,
            decided['agent_key'],
            decided['context_ref'],
            'proposal_' + verb,
            source=str(by),
            reason=decided['source_ref'],
            payload={'proposal_id': decided['id'], 'task_id': task_id},
            at=when,
        )
    if signal and running:
        record_host_event(
            store,
            event=verb,
            source_ref=f'{verb}:pp:{decided["id"]}',
            agents={decided['agent_key']: 1.0},
            context_ref=decided['context_ref'],
            at=when,
            subject_ref=f'proposal:{decided["id"]}',
        )
    return decided


def proposals(store, agent_key: str, limit: int = 20) -> list:
    ensure(store)
    with closing(store._conn()) as c:
        cursor = c.execute(
            """SELECT * FROM pulse_proposals
                WHERE agent_key=?
                ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, id DESC
                LIMIT ?""",
            (str(agent_key), int(limit)),
        )
        return [dict(r) for r in cursor.fetchall()]


# -------------------------- seen messages, proactive (6.2, 6.1) --------------------------


def mark_seen(
    store,
    context_ref: str,
    message_ids: Iterable[int],
    agent_key: str = '',
    session_id: str = '',
    at: Optional[float] = None,
) -> int:
    """Record the FIRST time an agent's message was seen (>= 1.5 s, tab visible). Returns how
    many were new."""
    ensure(store)
    when = _now(at)
    context = str(context_ref)
    first_seen = 0
    with store._Tx(store) as c:
        for message in message_ids or []:
            inserted = c.execute(
                'INSERT OR IGNORE INTO message_seen(context_ref, message_id, agent_key, '
                'session_id, seen_at) VALUES(?,?,?,?,?)',
                (context, int(message), str(agent_key or ''), str(session_id or ''), when),
            )
            if not inserted.rowcount:
                continue
            first_seen += 1
            c.execute(
                'UPDATE pulse_proactive SET seen_at=? '
                'WHERE context_ref=? AND message_id=? AND seen_at IS NULL',
                (when, context, int(message)),
            )
    return first_seen


def seen_at(store, context_ref: str, message_id: int) -> Optional[float]:
    ensure(store)
    with closing(store._conn()) as c:
        found = c.execute(
            'SELECT seen_at FROM message_seen WHERE context_ref=? AND message_id=?',
            (str(context_ref), int(message_id)),
        ).fetchone()
        return None if not found else float(found['seen_at'])


def record_proactive(
    store,
    agent_key: str,
    context_ref: str,
    session_id: str,
    message_id: int,
    at: Optional[float] = None,
) -> None:
    ensure(store)
    when = _now(at)
    with store._Tx(store) as c:
        seen = c.execute(
            'SELECT seen_at FROM message_seen WHERE context_ref=? AND message_id=?',
            (str(context_ref), int(message_id)),
        ).fetchone()
        c.execute(
            'INSERT OR IGNORE INTO pulse_proactive(agent_key, context_ref, session_id, '
            'message_id, said_at, seen_at) VALUES(?,?,?,?,?,?)',
            (
                str(agent_key),
                str(context_ref),
                str(session_id or ''),
                int(message_id),
                when,
                seen['seen_at'] if seen else None,
            ),
        )


# ------------------------- self-set follow-ups (full Auto, 2026-11-14) -------------------------
#
# Owner, 14/11/2026: with Auto on, an agent scans its tools, SETS ITS OWN REMINDERS and only
# writes suggestions or nudges that are really useful, at the right moment. The tier rhythm (an
# hour to a month) cannot hit "the evening before the race", so an agent can book a moment and
# gets one extra wake then, without changing tier. A follow-up is the agent's own idea, not an
# obligation: while paused, off or hibernating it does not fire and simply waits for the next
# wake.

FOLLOWUP_MIN_S = 600.0  # earliest: 10 minutes after booking
FOLLOWUP_MAX_S = 60 * DAY  # latest: 60 days ahead
FOLLOWUP_MAX_PENDING = 8  # pending follow-ups kept per (agent, context)
FOLLOWUP_MAX_PER_SCAN = 3  # follow-ups one scan may book
FOLLOWUP_NOTE_MAX = 300
FOLLOWUP_DEDUP_S = 1800.0  # same note less than 30 minutes apart counts as one


def parse_when(value: Any, tz: Any = None) -> Optional[float]:
    """Epoch seconds for a time an agent wrote: a number (epoch) or an ISO string ("2026-11-14
    19:00", "2026-11-14T19:00+07:00"). A string without a zone is read in `tz` (the owner's zone),
    UTC when tz is missing. Anything malformed: None."""
    from datetime import datetime, timezone

    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        return seconds if seconds > 0 and math.isfinite(seconds) else None
    text = str(value or '').strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz or timezone.utc)
    return moment.timestamp()


def _followup_problem(c, key, context, item, tz, now, booked, pending) -> tuple:
    """(reason it is dropped or '', due time, note) for one requested follow-up."""
    if booked >= FOLLOWUP_MAX_PER_SCAN:
        return 'per_scan', None, ''
    if not isinstance(item, dict):
        return 'bad_item', None, ''
    due = parse_when(item.get('at'), tz)
    note = ' '.join(str(item.get('note') or '').split())[:FOLLOWUP_NOTE_MAX]
    if due is None:
        return 'bad_time', None, note
    if due > now + FOLLOWUP_MAX_S:
        return 'too_far', None, note
    due = max(due, now + FOLLOWUP_MIN_S)
    if pending >= FOLLOWUP_MAX_PENDING:
        return 'too_many', None, note
    same = c.execute(
        "SELECT id FROM pulse_followups WHERE agent_key=? AND context_ref=? AND status='pending' "
        'AND note=? AND ABS(due_at-?)<?',
        (key, context, note, due, FOLLOWUP_DEDUP_S),
    ).fetchone()
    if same is not None:
        return 'duplicate', None, note
    return '', due, note


def add_followups(
    store,
    agent_key: str,
    context_ref: str,
    items: Iterable[Any],
    *,
    tz: Any = None,
    by: str = '',
    at: Optional[float] = None,
) -> dict:
    """Store the follow-ups an agent just booked ({"at", "note"}). Times are clamped to [booking
    + 10 minutes, + 60 days], duplicates (same note under 30 minutes apart) dropped, at most 3
    per call and 8 pending per context. Returns {"added": [...], "dropped": [reasons...]}."""
    ensure(store)
    when = _now(at)
    key, context = str(agent_key), str(context_ref)
    added, dropped = [], []
    with store._Tx(store) as c:
        pending = c.execute(
            'SELECT COUNT(*) FROM pulse_followups WHERE agent_key=? AND context_ref=? '
            "AND status='pending'",
            (key, context),
        ).fetchone()[0]
        for item in list(items or [])[: 3 * FOLLOWUP_MAX_PER_SCAN]:
            problem, due, note = _followup_problem(
                c, key, context, item, tz, when, len(added), pending
            )
            if problem:
                dropped.append(problem)
                continue
            new_id = c.execute(
                'INSERT INTO pulse_followups(agent_key, context_ref, due_at, note, created_at, '
                'created_by) VALUES(?,?,?,?,?,?)',
                (key, context, due, note, when, str(by or '')),
            ).lastrowid
            pending += 1
            added.append({'id': int(new_id), 'due_at': due, 'note': note})
        if added:
            _event(
                c,
                key,
                context,
                'followup_set',
                source='agent',
                reason=str(by or ''),
                payload={'added': added, 'dropped': dropped},
                at=when,
            )
    return {'added': added, 'dropped': dropped}


def cancel_followups(
    store,
    agent_key: str,
    context_ref: str,
    ids: Iterable[Any],
    *,
    by: str = '',
    at: Optional[float] = None,
) -> int:
    """Cancel pending follow-ups of THIS (agent, context) only; ids of another context are ignored."""
    ensure(store)
    when = _now(at)
    wanted = []
    for raw in list(ids or [])[:FOLLOWUP_MAX_PENDING]:
        try:
            wanted.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not wanted:
        return 0
    cancelled = 0
    with store._Tx(store) as c:
        for followup_id in wanted:
            cancelled += c.execute(
                "UPDATE pulse_followups SET status='cancelled', closed_at=?, closed_by=? "
                "WHERE id=? AND agent_key=? AND context_ref=? AND status='pending'",
                (when, str(by or ''), followup_id, str(agent_key), str(context_ref)),
            ).rowcount
        if cancelled:
            _event(
                c,
                str(agent_key),
                str(context_ref),
                'followup_cancel',
                source='agent',
                reason=str(by or ''),
                payload={'ids': wanted},
                at=when,
            )
    return cancelled


def pending_followups(
    store, agent_key: str, context_ref: str, limit: int = FOLLOWUP_MAX_PENDING
) -> list:
    ensure(store)
    with closing(store._conn()) as c:
        cursor = c.execute(
            """SELECT id, due_at, note, created_at, fired_at
                 FROM pulse_followups
                WHERE agent_key=? AND context_ref=? AND status='pending'
                ORDER BY due_at LIMIT ?""",
            (str(agent_key), str(context_ref), int(limit)),
        )
        return [dict(r) for r in cursor.fetchall()]


def take_due_followups(store, agent_key: str, context_ref: str, at: Optional[float] = None) -> list:
    """Pending follow-ups of (agent, context) whose time has come, marked as fired. They stay
    `pending` until a scan finishes (`close_followups`); after a failed scan they wait for the
    next tier wake instead of firing again on every tick."""
    ensure(store)
    when = _now(at)
    with store._Tx(store) as c:
        due = [
            dict(r)
            for r in c.execute(
                """SELECT id, due_at, note, fired_at
                     FROM pulse_followups
                    WHERE agent_key=? AND context_ref=? AND status='pending' AND due_at<=?
                    ORDER BY due_at LIMIT ?""",
                (str(agent_key), str(context_ref), when, FOLLOWUP_MAX_PENDING),
            ).fetchall()
        ]
        for followup in due:
            if followup.get('fired_at') is None:
                c.execute(
                    'UPDATE pulse_followups SET fired_at=? WHERE id=?', (when, followup['id'])
                )
    return due


def close_followups(store, ids: Iterable[Any], *, by: str = '', at: Optional[float] = None) -> int:
    ensure(store)
    when = _now(at)
    closed = 0
    with store._Tx(store) as c:
        for followup_id in ids or []:
            closed += c.execute(
                "UPDATE pulse_followups SET status='done', closed_at=?, closed_by=? "
                "WHERE id=? AND status='pending'",
                (when, str(by or ''), int(followup_id)),
            ).rowcount
    return closed


def followup_wakes(store, at: Optional[float] = None, limit: int = 50) -> list:
    """Rhythm rows with a follow-up due and NOT yet fired. Read only: the host claims them with a
    compare-and-set like tier wakes. Only scheduled states (active, awake, slowed) not claimed."""
    ensure(store)
    when = _now(at)
    with closing(store._conn()) as c:
        cursor = c.execute(
            """SELECT p.*,
                      (SELECT MIN(f.due_at) FROM pulse_followups f
                        WHERE f.agent_key=p.agent_key AND f.context_ref=p.context_ref
                          AND f.status='pending' AND f.fired_at IS NULL AND f.due_at<=?)
                      AS followup_due
                 FROM agent_pulse p
                WHERE p.context_ref<>'*'
                  AND p.state IN ('active','awake','slowed')
                  AND (p.claim_until IS NULL OR p.claim_until<?)
                  AND EXISTS (SELECT 1 FROM pulse_followups f
                               WHERE f.agent_key=p.agent_key AND f.context_ref=p.context_ref
                                 AND f.status='pending' AND f.fired_at IS NULL AND f.due_at<=?)
                LIMIT ?""",
            (when, when, when, int(limit)),
        )
        return [dict(r) for r in cursor.fetchall()]


def sweep_seen_ignored(
    store, interacted: Callable[[dict], bool], at: Optional[float] = None
) -> list:
    """A PROACTIVE message seen more than a day ago with no interaction since: signal -0.15 at
    w 0.6, source `seen:<context>:<message id>`. Without proof it was seen there is no signal
    (unknown). Agents with Resonance off are skipped."""
    ensure(store)
    when = _now(at)
    with closing(store._conn()) as c:
        waiting = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM pulse_proactive WHERE outcome='' AND seen_at IS NOT NULL "
                'AND seen_at<=?',
                (when - SEEN_WAIT_S,),
            ).fetchall()
        ]
    recorded = []
    for message in waiting:
        with closing(store._conn()) as c:
            running = _resonance_on(c, message['agent_key'])
        try:
            answered = bool(interacted(message))
        except Exception:  # noqa: BLE001
            continue
        signal_ref = ''
        if answered:
            outcome = 'interacted'
        elif not running:
            outcome = 'skipped_off'
        else:
            outcome = 'ignored'
            signal_ref = f'seen:{message["context_ref"]}:{int(message["message_id"])}'
            v0, weight = SEEN_IGNORED
            record_signal(
                store,
                source_ref=signal_ref,
                agent_key=message['agent_key'],
                context_ref=message['context_ref'],
                kind='seen_ignored',
                value=v0,
                w=weight,
                at=when,
                subject_ref=f'{message["context_ref"]}:{message["message_id"]}',
            )
            recorded.append(signal_ref)
        with store._Tx(store) as c:
            c.execute(
                "UPDATE pulse_proactive SET outcome=?, signal_ref=? WHERE id=? AND outcome=''",
                (outcome, signal_ref, message['id']),
            )
    return recorded


# ----------------------------- policy changes and undo (6.4) -----------------------------


def register_policy_reverter(kind: str, fn: Callable[[dict], Any]) -> None:
    """Parts J (threshold offset) and L (lessons, eagerness) register how to undo their kind."""
    _REVERTERS_BY_KIND[str(kind)] = fn


def apply_policy_change(
    store, agent_key: str, context_ref: str, change: dict, at: Optional[float] = None
) -> int:
    """Log a POLICY change that was applied (threshold offset, eagerness, self-applied lesson,
    pulse version) and open its observation window (>= 6 labels or >= 5 new signals, at most 14
    days). `change` is {kind, before, after, source, base_error_rate?}. Tier steps are not policy
    changes (tiers only follow 5.3). Returns the change id."""
    ensure(store)
    when = _now(at)
    key, context = str(agent_key), str(context_ref)
    kind = str((change or {}).get('kind') or '').strip()
    if not kind:
        raise ValueError('thiếu loại thay đổi')
    with store._Tx(store) as c:
        row = _pulse_row_tx(c, key, context, when)
        scope = None if context == '*' else context
        sc = _score_signals(c, _live_signal_rows(c, key, scope), when, 0.0)
        inserted = c.execute(
            """INSERT INTO pulse_policy_changes(
                   agent_key, context_ref, kind, before_json, after_json, source, policy_version,
                   base_estimate, base_conf, base_error, created_at, window_until)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                key,
                context,
                kind,
                _j(change.get('before')),
                _j(change.get('after')),
                str(change.get('source') or ''),
                str(row.get('policy_version') or POLICY_VERSION),
                sc['estimate'],
                sc['confidence'],
                change.get('base_error_rate'),
                when,
                when + POLICY_WINDOW_S,
            ),
        )
        change_id = int(inserted.lastrowid)
        if kind == 'pulse_version' and change.get('after'):
            c.execute(
                'UPDATE agent_pulse SET policy_version=? WHERE agent_key=?',
                (str(change['after']), key),
            )
        _event(
            c,
            key,
            context,
            'policy_change',
            before=change.get('before'),
            after=change.get('after'),
            source=str(change.get('source') or ''),
            reason=kind,
            payload={'change_id': change_id},
            at=when,
        )
        return change_id


def record_policy_labels(store, change_id: int, labels: int, errors: int) -> None:
    """Part J reports how many verdicts were labelled and wrong since the change (for the "error
    rate up by more than 0.15" rule)."""
    ensure(store)
    with store._Tx(store) as c:
        c.execute(
            'UPDATE pulse_policy_changes SET labels=?, errors=? WHERE id=?',
            (int(labels), int(errors), int(change_id)),
        )


def revert_policy_change(
    store, change_id: int, reason: str = 'owner', by: str = 'owner', at: Optional[float] = None
) -> Optional[dict]:
    """Undo one policy change: call the registered reverter of its kind (J/L), mark it reverted
    with the reason. Already reverted: None."""
    ensure(store)
    when = _now(at)
    with closing(store._conn()) as c:
        found = c.execute(
            'SELECT * FROM pulse_policy_changes WHERE id=?', (int(change_id),)
        ).fetchone()
    if found is None or found['status'] == 'reverted':
        return None
    change = dict(found)
    change['before'] = _jl(change.pop('before_json'), {})
    change['after'] = _jl(change.pop('after_json'), {})
    reverter = _REVERTERS_BY_KIND.get(change['kind'])
    # The J/L reverter learns who undid it and why (an owner click is `owner`, not `policy_revert`).
    change['revert_reason'] = str(reason)
    change['revert_by'] = str(by)
    if reverter is not None:
        reverter(change)
    with store._Tx(store) as c:
        if change['kind'] == 'pulse_version' and change['before']:
            c.execute(
                'UPDATE agent_pulse SET policy_version=? WHERE agent_key=?',
                (str(change['before']), change['agent_key']),
            )
        marked = c.execute(
            "UPDATE pulse_policy_changes SET status='reverted', decided_at=?, decided_reason=? "
            "WHERE id=? AND status<>'reverted'",
            (when, str(reason), int(change_id)),
        ).rowcount
        if marked:
            _event(
                c,
                change['agent_key'],
                change['context_ref'],
                'policy_revert',
                before=change['after'],
                after=change['before'],
                source=str(by),
                reason=str(reason),
                payload={'change_id': int(change_id), 'reverter': reverter is not None},
                at=when,
            )
    change['status'] = 'reverted'
    return change


def _revert_reason(change: dict, sc: dict) -> str:
    """Why an observed change should be undone, or '' to keep it."""
    labels = int(change['labels'])
    if labels >= 6 and change['base_error'] is not None:
        error_rate = int(change['errors']) / max(1, labels)
        if error_rate - float(change['base_error']) > 0.15:
            return 'judge_error_up'
    if sc['confidence'] >= 0.5 and sc['estimate'] - float(change['base_estimate']) < -0.3:
        return 'estimate_down'
    return ''


def observe_policy_changes(store, at: Optional[float] = None) -> list:
    """Close the observation windows that are complete (6.4): judge error rate up by more than
    0.15 (with >= 6 labels) or the context estimate down by more than 0.3 at confidence >= 0.5
    undoes the change automatically with that reason; otherwise it is `kept`. An incomplete
    window says nothing."""
    ensure(store)
    when = _now(at)
    with closing(store._conn()) as c:
        observing = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM pulse_policy_changes WHERE status='observing'"
            ).fetchall()
        ]
    decisions = []
    for change in observing:
        scope = None if change['context_ref'] == '*' else change['context_ref']
        with closing(store._conn()) as c:
            live = _live_signal_rows(c, change['agent_key'], scope)
            sc = _score_signals(c, live, when, 0.0)
        opened_at = float(change['created_at'])
        fresh = sum(1 for s in live if s['kind'] not in _SEED_KINDS and float(s['at']) > opened_at)
        complete = int(change['labels']) >= 6 or fresh >= 5 or when >= float(change['window_until'])
        if not complete:
            continue
        why = _revert_reason(change, sc)
        if why:
            revert_policy_change(store, change['id'], reason=why, by='auto', at=when)
            decisions.append({'change_id': change['id'], 'decision': 'reverted', 'reason': why})
            continue
        with store._Tx(store) as c:
            c.execute(
                "UPDATE pulse_policy_changes SET status='kept', decided_at=?, "
                "decided_reason='window_ok' WHERE id=? AND status='observing'",
                (when, change['id']),
            )
        decisions.append({'change_id': change['id'], 'decision': 'kept', 'reason': 'window_ok'})
    return decisions


def policy_changes(store, agent_key: str, limit: int = 20) -> list:
    ensure(store)
    listed = []
    with closing(store._conn()) as c:
        cursor = c.execute(
            'SELECT * FROM pulse_policy_changes WHERE agent_key=? ORDER BY id DESC LIMIT ?',
            (str(agent_key), int(limit)),
        )
        for found in cursor.fetchall():
            entry = dict(found)
            entry['before'] = _jl(entry.pop('before_json'), {})
            entry['after'] = _jl(entry.pop('after_json'), {})
            listed.append(entry)
    return listed


# ---------------------------------------- display ----------------------------------------

_CHANGE_KINDS = (
    'tier_change',
    'revert',
    'reset',
    'max_tier',
    'on',
    'off',
    'paused',
    'resume',
    'policy_change',
    'policy_revert',
)
_ACTIVITY_KINDS = (
    'scan',
    'no_action',
    'quota',
    'said',
    'propose',
    'enqueue',
    'waiting_remind',
    'deferred',
)


def _context_card(r: dict) -> dict:
    tier = int(r['tier'])
    return {
        'context_ref': r['context_ref'],
        'state': r['state'],
        'tier': tier,
        'interval_s': interval(tier),
        'max_tier': _max_tier_of(r),
        'next_due_at': r['next_due_at'],
        'last_eval_at': r['last_eval_at'],
        'last_wake_why': r.get('last_wake_why') or '',
        'last_wake_at': r.get('last_wake_at'),
        'estimate': r['estimate'],
        'confidence': r['confidence'],
        'n_eff': r['n_eff'],
        'u': r.get('last_u') or 0.0,
        'quota_wait': bool(r.get('quota_wait')),
        'waiting_since': r.get('waiting_since'),
        'resumed_at': r['resumed_at'],
        'policy_version': r['policy_version'],
    }


def _feedback_entry(s: dict) -> dict:
    entry = {column: s[column] for column in ('source_ref', 'context_ref', 'kind', 'emoji')}
    entry['reasons'] = _jl(s['reasons_json'], [])
    for column in ('value', 'w', 'share', 'status', 'superseded_by', 'at'):
        entry[column] = s[column]
    return entry


def view(store, agent_key: str, at: Optional[float] = None) -> dict:
    """The rhythm part of `GET /agents/{slug}/pulse`: state and tier per context, the `*` summary
    (display only), last and next review, why it woke, recent rhythm changes (before/after,
    source), and the feedback handled with its status."""
    ensure(store)
    when = _now(at)
    key = str(agent_key)
    with closing(store._conn()) as c:
        running = _resonance_on(c, key)
        pulse_rows = [
            dict(r)
            for r in c.execute(
                'SELECT * FROM agent_pulse WHERE agent_key=? ORDER BY context_ref', (key,)
            ).fetchall()
        ]
        overall = _overall_score(c, key, when)
        recent_signals = [
            dict(r)
            for r in c.execute(
                """SELECT source_ref, context_ref, kind, value, w, share, emoji, reasons_json,
                          status, superseded_by, at
                     FROM pulse_signals
                    WHERE agent_key=? AND kind<>'context_init'
                    ORDER BY id DESC LIMIT 20""",
                (key,),
            ).fetchall()
        ]
    summary = None
    per_context = []
    for r in pulse_rows:
        card = _context_card(r)
        if r['context_ref'] == '*':
            card.update(
                estimate=overall['estimate'],
                confidence=overall['confidence'],
                n_eff=overall['n_eff'],
                u=overall['u'],
            )
            if summary is None:
                summary = card
        else:
            per_context.append(card)
    if summary is not None and per_context:
        summary['tier'] = min(card['tier'] for card in per_context)
    return {
        'agent_key': key,
        'resonance': running,
        'policy_version': POLICY_VERSION,
        'tiers': list(TIERS),
        'aggregate': summary,
        'contexts': per_context,
        'changes': events(store, key, kinds=_CHANGE_KINDS, limit=20),
        'recent': events(store, key, kinds=_ACTIVITY_KINDS, limit=10),
        'feedback': [_feedback_entry(s) for s in recent_signals],
        'policy_changes': policy_changes(store, key, 10),
        'proposals': proposals(store, key, 10),
        'followups': followups_of(store, key),
    }


def followups_of(store, agent_key: str, limit: int = 20) -> list:
    """Pending follow-ups of one agent across every context (the Rhythm panel shows the owner what
    the assistant plans to check and when)."""
    ensure(store)
    with closing(store._conn()) as c:
        cursor = c.execute(
            """SELECT id, context_ref, due_at, note, created_at
                 FROM pulse_followups
                WHERE agent_key=? AND status='pending'
                ORDER BY due_at LIMIT ?""",
            (str(agent_key), int(limit)),
        )
        return [dict(r) for r in cursor.fetchall()]
