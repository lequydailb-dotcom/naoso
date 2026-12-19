"""Per-job scorecard for background work: every job learns from its own runs which is the lightest
model that still gets it done.

The owner asked for this on 10/11/2026: the background models must tune themselves, towards getting
the job done or towards saving tokens as the owner prefers, rather than follow a fixed setup. So no
job is assigned a model by hand. Three pieces do the work instead:

  intent     the owner's wish in one word, "save", "balanced" or "sure", given in chat through the
             `naota_tune` tool, for all jobs or a single one. There is no switch for it on any page.
  ladder     the provider's chat models from the lightest up to MAIN's model, ordered once by the
             main brain from the provider's own list (auto_background.py). Naota keeps no model table.
  scorecard  one row per run: the model, whether the job got done, what it cost. When a run fails
             because of the model, the job's next run goes one rung up. A job that keeps succeeding
             tries one rung down, and if that try fails it returns and remembers that floor.

Every reminder, loop, Kanban route and kind of side work keeps its own rung, moved by plain code
(`step`). Nothing asks a model before a job runs, so tuning costs no tokens and adds no delay.

Rules that never bend:
  - a job never runs above MAIN's model or on a model the provider did not list;
  - only a failure caused by the model moves the rung (a spent quota, a sign-in, a dropped connection
    do not);
  - nothing is retried here: a job that already sent its message is not run again, only the NEXT run
    gets the new rung;
  - a job whose only signal is "it did not crash" is not moved down by itself, unless the owner asked
    to save;
  - each move is logged with its reason and can be reverted (`undo`), and a background model chosen
    by hand on the Models page turns all of this off.

Cost: reads are served from memory and a finished run costs one small SQLite write, done off the
event loop. None of it runs inside a chat turn.
"""

from __future__ import annotations

import asyncio
import contextvars
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager, suppress
from typing import Callable

from config import STATE_DIR

DB = STATE_DIR / 'scorecard.sqlite3'

INTENTS = ('save', 'balanced', 'sure')
DEFAULT_INTENT = 'balanced'
# Good runs in a row before a job tries the rung below; 0 means it never tries.
PROBE_AFTER = {'save': 3, 'balanced': 6, 'sure': 0}
# How much a job's own verdict can be trusted. "strong" jobs check their result (a loop's verify run,
# a Kanban job's status, a learning batch whose JSON parsed); for "weak" ones we only know it did not
# fail.
SIGNAL = dict.fromkeys(('loop', 'kanban', 'learn'), 'strong')
SIGNAL.update(dict.fromkeys(('reminder', 'workflow', 'side'), 'weak'))
# A floor learned from a failed try expires after this many days, since models and jobs change.
FLOOR_DAYS = 30
# Run rows kept for each job.
KEEP_RUNS = 200
CAUSE_MODEL = 'model'
CAUSE_OTHER = 'other'
_CAUSES = (CAUSE_MODEL, CAUSE_OTHER)

_DAY_SECONDS = 86400

_guard = threading.RLock()
_connection: sqlite3.Connection | None = None
# job -> state; the in-memory copy that every read is served from.
_states: dict[str, dict] | None = None
_settings: dict[str, str] = {}
_current_run: contextvars.ContextVar = contextvars.ContextVar('naota_job_run', default=None)
# Receives a change dict whenever a job moves to another model (main.py shows it as a notice).
# Never raises.
on_change: Callable[[dict], None] | None = None


def _warn(where: str, error: BaseException) -> None:
    print(f'[scorecard] {where}: {type(error).__name__}: {error}', file=sys.stderr)


# Pure rules.


def start_index(tier: str, n: int, intent: str, base: int | None = None) -> int:
    """Starting rung for a job without history on a ladder of n rungs (0 is the lightest, n-1 is
    MAIN's model).

    `base` is the rung the main brain named as the start for this tier when it ordered the ladder.
    Without one, light work starts at the bottom and handed-over work in the middle. The owner's
    intent then shifts it by one rung."""
    if n < 2:
        # A one-rung ladder (or none) has nowhere else to start.
        rung, highest = 0, 0
    else:
        rung = base
        if rung is None:
            rung = 0 if tier == 'light' else n // 2
        if intent == 'sure':
            rung += 1
        elif intent == 'save' and tier != 'light':
            rung -= 1
        highest = n - 1
    return min(highest, max(0, rung))


def _fresh_state(state: dict) -> dict:
    return {
        'idx': int(state.get('idx') or 0),
        'floor': int(state.get('floor') or 0),
        'floor_at': float(state.get('floor_at') or 0),
        'streak': int(state.get('streak') or 0),
        'probing': bool(state.get('probing')),
        'moved': '',
    }


def _after_failure(nxt: dict, top: int, now: float) -> dict:
    nxt['streak'] = 0
    was_probing = nxt['probing']
    nxt['probing'] = False
    if nxt['idx'] >= top:
        return nxt
    nxt['idx'] += 1
    if was_probing:
        # The rung below was not enough: back up, and remember this rung as the floor.
        nxt['floor'] = nxt['idx']
        nxt['floor_at'] = now
        nxt['moved'] = 'probe_failed'
    else:
        nxt['moved'] = 'failed'
    return nxt


def _after_success(nxt: dict, intent: str, signal: str) -> dict:
    nxt['streak'] += 1
    if nxt['probing']:
        # The lighter rung managed the job, so the job stays on it.
        nxt['probing'] = False
        return nxt
    needed = PROBE_AFTER.get(intent, PROBE_AFTER[DEFAULT_INTENT])
    trusted = signal == 'strong' or intent == 'save'
    above_floor = nxt['idx'] > nxt['floor'] and nxt['idx'] > 0
    if needed and nxt['streak'] >= needed and above_floor and trusted:
        nxt['idx'] -= 1
        nxt['probing'] = True
        nxt['streak'] = 0
        nxt['moved'] = 'probe'
    return nxt


def step(
    state: dict, outcome: str, cause: str, n: int, intent: str, signal: str, now: float = None
) -> dict:
    """The job's state after one finished run. `state` carries idx, floor, floor_at, streak and
    probing; the result also carries `moved`, the reason the rung changed ('' when it did not)."""
    moment = time.time() if now is None else now
    nxt = _fresh_state(state)
    top = n - 1 if n > 0 else 0
    nxt['idx'] = min(top, max(0, nxt['idx']))
    if nxt['floor'] and moment - nxt['floor_at'] > FLOOR_DAYS * _DAY_SECONDS:
        nxt['floor'] = 0
        nxt['floor_at'] = 0.0
    if outcome == 'ok':
        return _after_success(nxt, intent, signal)
    if outcome == 'fail' and cause == CAUSE_MODEL:
        return _after_failure(nxt, top, moment)
    # Not a verdict, or a failure that was not the model's doing: nothing to learn about the rung.
    return nxt


# Storage.

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
    job TEXT PRIMARY KEY, kind TEXT, label TEXT, provider TEXT, model TEXT, floor_model TEXT,
    floor_at REAL, streak INTEGER, probing INTEGER, intent TEXT, runs INTEGER, fails INTEGER,
    tokens INTEGER, updated REAL);
CREATE TABLE IF NOT EXISTS runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, job TEXT, provider TEXT, model TEXT,
    outcome TEXT, cause TEXT, note TEXT, tokens INTEGER, probe INTEGER);
CREATE INDEX IF NOT EXISTS runs_job ON runs(job, id);
CREATE TABLE IF NOT EXISTS changes(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, job TEXT, label TEXT, provider TEXT,
    from_model TEXT, to_model TEXT, why TEXT, note TEXT, reverted REAL);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""

_JOB_COLUMNS = (
    'job',
    'kind',
    'label',
    'provider',
    'model',
    'floor_model',
    'floor_at',
    'streak',
    'probing',
    'intent',
    'runs',
    'fails',
    'tokens',
    'updated',
)


def _db() -> sqlite3.Connection:
    global _connection
    if _connection is None:
        _connection = _open_database()
    return _connection


def _open_database() -> sqlite3.Connection:
    DB.parent.mkdir(exist_ok=True, parents=True)
    connection = sqlite3.connect(str(DB), check_same_thread=False, timeout=10)
    for pragma in ('journal_mode=WAL', 'synchronous=NORMAL'):
        connection.execute('PRAGMA ' + pragma)
    connection.executescript(_SCHEMA)
    connection.commit()
    return connection


def _read_all(loaded: dict[str, dict]) -> None:
    """Fill `loaded` and _settings from the database. Rows read before an error are kept."""
    connection = _db()
    query = f'SELECT {", ".join(_JOB_COLUMNS)} FROM jobs'
    for values in connection.execute(query):
        loaded[values[0]] = dict(zip(_JOB_COLUMNS, values))
    for key, value in connection.execute('SELECT key, value FROM meta'):
        _settings[key] = value


def _all_states() -> dict[str, dict]:
    global _states
    with _guard:
        if _states is None:
            loaded = {}
            try:
                _read_all(loaded)
            except Exception as error:  # noqa: BLE001 - a broken scorecard must never stop a job
                _warn('load', error)
            _states = loaded
        return _states


def _persist(fn, after=None) -> None:
    """Do a write off the event loop when one is running, else right away (tests, worker threads).

    `after` runs once the write has finished, on the loop's thread when there is a loop. It exists
    because the model-change notice used to go out before the write had given the change its id,
    so the notice never carried the number needed to undo it."""

    def write_now():
        try:
            with _guard:
                connection = _db()
                fn(connection)
                connection.commit()
        except Exception as error:  # noqa: BLE001
            _warn('write', error)

    def follow_up(_future=None):
        if after is not None:
            try:
                after()
            except Exception as error:  # noqa: BLE001
                _warn('after write', error)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        write_now()
        follow_up()
    else:
        loop.run_in_executor(None, write_now).add_done_callback(follow_up)


def reset_for_tests() -> None:
    """Forget the open database and every cached row (tests point STATE_DIR elsewhere)."""
    global _connection, _states
    with _guard:
        open_connection, _connection, _states = _connection, None, None
        if open_connection is not None:
            with suppress(Exception):
                open_connection.close()
        _settings.clear()


# The owner's intent.


def intent(job: str = '') -> str:
    """The owner's wish for this job: its own intent if it has one, else the general intent."""
    states = _all_states()
    chosen = (states.get(job) or {}).get('intent') if job else ''
    chosen = chosen or _settings.get('intent') or DEFAULT_INTENT
    return chosen if chosen in INTENTS else DEFAULT_INTENT


def set_intent(level: str, job: str = '') -> bool:
    """Store the owner's wish. An empty level for a job gives it back to the general intent."""
    wish = str(level or '').strip().lower()
    if wish and wish not in INTENTS:
        return False
    states = _all_states()
    with _guard:
        if job:
            _set_job_intent(states, job, wish)
            accepted = True
        else:
            # The general intent cannot be cleared, only replaced.
            accepted = bool(wish)
            if accepted:
                _settings['intent'] = wish
                _persist(
                    lambda c: c.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES('intent', ?)", (wish,)
                    )
                )
    return accepted


def _set_job_intent(states: dict, job: str, wish: str) -> None:
    state = states.setdefault(job, _empty_state(job, '', ''))
    state['intent'] = wish
    state['streak'] = 0
    state['probing'] = 0
    if wish:
        # A new wish starts over from where that wish places the job: the old rung was learned
        # under a different one.
        state.update(model='', floor_model='', floor_at=0.0)
    snapshot = dict(state)
    _persist(lambda c: _write_state(c, snapshot))


def _empty_state(job: str, kind: str, label: str) -> dict:
    state = dict.fromkeys(_JOB_COLUMNS, '')
    state.update(job=job, kind=kind, label=label, floor_at=0.0, updated=0.0)
    state.update(dict.fromkeys(('streak', 'probing', 'runs', 'fails', 'tokens'), 0))
    return state


def _write_state(c, st: dict) -> None:
    values = (
        st['job'],
        st.get('kind') or '',
        st.get('label') or '',
        st.get('provider') or '',
        st.get('model') or '',
        st.get('floor_model') or '',
        float(st.get('floor_at') or 0),
        int(st.get('streak') or 0),
        int(bool(st.get('probing'))),
        st.get('intent') or '',
        int(st.get('runs') or 0),
        int(st.get('fails') or 0),
        int(st.get('tokens') or 0),
        float(st.get('updated') or 0),
    )
    placeholders = ','.join('?' * len(_JOB_COLUMNS))
    c.execute(
        f'INSERT OR REPLACE INTO jobs({", ".join(_JOB_COLUMNS)}) VALUES({placeholders})', values
    )


# A single run.


class Run:
    """One run of one job, created by `run()`. The engine layer and the job's runner fill it in."""

    def __init__(self, job: str, kind: str, label: str = ''):
        self.job = str(job)
        self.kind = str(kind or 'side')
        self.label = str(label or '')[:120]
        self.provider = ''
        self.ladder: list[str] = []
        # Model the run was sent to; None means the scorecard was never consulted.
        self.model: str | None = None
        # Model that actually answered, when a fallback chain was used.
        self.answered: str | None = None
        # Why the chosen model did not answer when a different one did.
        self.link_cause = ''
        # Verdict, filled in by ok() or fail().
        self.outcome = self.cause = self.note = ''
        self.tokens, self.probe = 0, False

    def choose(self, provider: str, ladder, tier: str, top_model: str, first_pick: str = '') -> str:
        """Model for this run (called from aux_engine.read_spec). `ladder` goes lightest first and
        MAIN's model is added on top if it is missing. Asked again within the same run (a verify
        pass, a second fork) it gives the same answer."""
        provider = str(provider or '')
        if self.model is None or self.provider != provider:
            self._pick(provider, ladder, tier, str(top_model or ''), first_pick)
        return self.model

    def _pick(self, provider: str, ladder, tier: str, top_model: str, first_pick: str) -> None:
        rungs = [name for name in (ladder or []) if name]
        if top_model not in rungs:
            rungs = rungs + [top_model]
        self.provider = provider
        self.ladder = rungs
        state = _all_states().get(self.job) or {}
        current = state.get('model') if state.get('provider') == provider else None
        known = current in rungs and (current or top_model == '') and state.get('runs')
        if known:
            position = rungs.index(current)
        else:
            hint = rungs.index(first_pick) if first_pick in rungs else None
            position = start_index(tier, len(rungs), intent(self.job), hint)
        self.model = rungs[position]
        self.probe = bool(state.get('probing')) and current == self.model

    # Called by aux_engine._FallbackChain.

    def link_answered(self, name) -> None:
        self.answered = str(name or '')

    def link_failed(self, name, quota: bool) -> None:
        # Only the first failure of the chosen model's own link is recorded.
        is_chosen = self.model is not None and str(name or '') == self.model
        if is_chosen and not self.link_cause:
            self.link_cause = CAUSE_OTHER if quota else CAUSE_MODEL

    def add_tokens(self, count) -> None:
        with suppress(TypeError, ValueError):
            self.tokens += max(0, int(count or 0))

    # Called by the job's runner.

    def ok(self, note: str = '') -> None:
        self.outcome = 'ok'
        self.cause = ''
        self.note = str(note or '')[:200]

    def fail(self, cause: str = CAUSE_MODEL, note: str = '') -> None:
        self.outcome = 'fail'
        self.cause = cause if cause in _CAUSES else CAUSE_OTHER
        self.note = str(note or '')[:200]


@contextmanager
def run(job: str, kind: str = 'side', label: str = '', settle: bool = True):
    """Wrap building and running a job's engine:
    `with job_scorecard.run("reminder:abc", "reminder", "Báo cáo 7h") as r:`. The runner calls
    r.ok() or r.fail(cause); a run with no verdict leaves the rung alone.

    With settle=False the verdict comes later (a Kanban job is judged by a separate engine that
    must not run inside the job's own block), and the runner calls `settle(r)` itself."""
    current = Run(job, kind, label)
    token = _current_run.set(current)
    try:
        yield current
    finally:
        _current_run.reset(token)
        if settle:
            # The argument hides the module function of the same name.
            globals()['settle'](current)


def settle(r: 'Run') -> None:
    """Close a run by applying the rules to its verdict. Only the first call counts; never raises."""
    if r is not None and not getattr(r, '_settled', False):
        setattr(r, '_settled', True)
        try:
            _score_run(r)
        except Exception as error:  # noqa: BLE001 - bookkeeping must never break the job
            _warn(f'settle {r.job}', error)


def active() -> Run | None:
    return _current_run.get()


def _verdict(r: Run):
    """(outcome, cause) to score, or None when this run teaches nothing."""
    outcome, cause = r.outcome, r.cause
    if r.answered is not None and r.answered != r.model:
        # A different link in the chain did the work, so the chosen model did not, whatever the job
        # says. The model is blamed only when its own link really failed (link_cause); a link that
        # was skipped (resting, unavailable) is not its fault and does not move it.
        outcome = 'fail'
        cause = r.link_cause or CAUSE_OTHER
    return (outcome, cause) if outcome in ('ok', 'fail') else None


def _score_run(r: Run) -> None:
    if r.model is None or not r.ladder:
        # A background model chosen by hand, or no engine was ever built.
        return
    verdict = _verdict(r)
    if verdict is None:
        return
    outcome, cause = verdict
    states = _all_states()
    now = time.time()
    with _guard:
        state = states.setdefault(r.job, _empty_state(r.job, r.kind, r.label))
        state['kind'] = r.kind
        state['label'] = r.label or state.get('label') or ''
        position = r.ladder.index(r.model)
        same_provider = state.get('provider') == r.provider
        floor = 0
        if state.get('floor_model') in r.ladder and same_provider:
            floor = r.ladder.index(state['floor_model'])
        previous = {
            'idx': position,
            'floor': floor,
            'floor_at': state.get('floor_at'),
            'streak': state.get('streak'),
            'probing': state.get('probing'),
        }
        nxt = step(
            previous,
            outcome,
            cause,
            len(r.ladder),
            intent(r.job),
            SIGNAL.get(r.kind, 'weak'),
            now,
        )
        blamed = outcome == 'fail' and cause == CAUSE_MODEL
        state.update(
            provider=r.provider,
            model=r.ladder[nxt['idx']],
            floor_model=r.ladder[nxt['floor']] if nxt['floor'] else '',
            floor_at=nxt['floor_at'],
            streak=nxt['streak'],
            probing=int(nxt['probing']),
            updated=now,
            runs=int(state.get('runs') or 0) + 1,
            fails=int(state.get('fails') or 0) + int(blamed),
            tokens=int(state.get('tokens') or 0) + r.tokens,
        )
        snapshot = dict(state)
        run_values = (
            now,
            r.job,
            r.provider,
            r.model,
            outcome,
            cause,
            r.note,
            r.tokens,
            int(r.probe),
        )
        change = None
        if nxt['moved'] and state['model'] != r.model:
            change = {
                'ts': now,
                'job': r.job,
                'label': state['label'],
                'kind': r.kind,
                'provider': r.provider,
                'from_model': r.model,
                'to_model': state['model'],
                'why': nxt['moved'],
                'note': r.note,
            }

    def record(c):
        _write_state(c, snapshot)
        c.execute(
            'INSERT INTO runs(ts, job, provider, model, outcome, cause, note, tokens, probe) '
            'VALUES(?,?,?,?,?,?,?,?,?)',
            run_values,
        )
        # Keep only the newest KEEP_RUNS rows of this job.
        c.execute(
            'DELETE FROM runs WHERE job = ? AND id <= '
            '(SELECT id FROM runs WHERE job = ? ORDER BY id DESC LIMIT 1 OFFSET ?)',
            (r.job, r.job, KEEP_RUNS),
        )
        if change:
            fields = ('ts', 'job', 'label', 'provider', 'from_model', 'to_model', 'why', 'note')
            inserted = c.execute(
                f'INSERT INTO changes({", ".join(fields)}) VALUES(?,?,?,?,?,?,?,?)',
                tuple(change[field] for field in fields),
            )
            change['id'] = inserted.lastrowid

    def announce():
        if change and on_change:
            on_change(change)

    _persist(record, after=announce)


# The owner's side (naota_tune).


def feedback(job: str, good: bool, note: str = '') -> bool:
    """The owner judged a job's last result. A complaint counts as a failure of the model that ran
    it, so the next run goes one rung up; praise only extends the good streak."""
    state = _all_states().get(job)
    if not state or not state.get('model'):
        return False
    verdict = Run(job, state.get('kind') or 'side', state.get('label') or '')
    verdict.provider = state.get('provider') or ''
    verdict.model = state['model']
    # The real ladder is not at hand; knowing the rung above is enough, and the next run reads the
    # full ladder again.
    verdict.ladder = _known_ladder(verdict.provider, state['model'])
    if good:
        verdict.ok(note or 'owner')
    else:
        verdict.fail(CAUSE_MODEL, note or 'owner')
    _score_run(verdict)
    return True


_ladders: dict[str, list[str]] = {}


def _known_ladder(provider: str, model: str) -> list[str]:
    known = _ladders.get(provider) or []
    if model in known:
        return known
    return [model]


def remember_ladder(provider: str, ladder) -> None:
    """Keep the latest ladder of a provider (given by aux_engine) so feedback and undo can move a
    rung without a run."""
    _ladders[str(provider or '')] = list(ladder or [])


_CHANGE_FIELDS = ('id', 'ts', 'job', 'label', 'from_model', 'to_model', 'why', 'reverted')


def _job_summary(state: dict) -> dict:
    return {
        'job': state['job'],
        'label': state.get('label') or '',
        'kind': state.get('kind') or '',
        'model': state.get('model') or '',
        'provider': state.get('provider') or '',
        'intent': state.get('intent') or '',
        'runs': state.get('runs') or 0,
        'fails': state.get('fails') or 0,
        'tokens': state.get('tokens') or 0,
        'trying_lower': bool(state.get('probing')),
    }


def status(limit: int = 30) -> dict:
    """What `naota_tune op=status` shows: the general intent, each job's model and record, and the
    latest changes."""
    states = _all_states()
    with _guard:
        newest = sorted(states.values(), key=lambda state: -(state.get('updated') or 0))
        summaries = [_job_summary(state) for state in newest[:limit]]
    recent = []
    query = f'SELECT {", ".join(_CHANGE_FIELDS)} FROM changes ORDER BY id DESC LIMIT 10'
    try:
        with _guard:
            for values in _db().execute(query):
                recent.append(dict(zip(_CHANGE_FIELDS, values)))
    except Exception:  # noqa: BLE001
        pass
    return {'intent': intent(), 'jobs': summaries, 'changes': recent}


def undo(change_id: int) -> dict | None:
    """Return a job to the model it had before one change. That model also becomes the job's floor,
    so the scorecard does not repeat the same move for FLOOR_DAYS."""
    query = 'SELECT id, job, provider, from_model, to_model, reverted FROM changes WHERE id = ?'
    try:
        with _guard:
            found = _db().execute(query, (int(change_id),)).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if not found or found[5]:
        return None
    job, provider, from_model, to_model = found[1:5]
    states = _all_states()
    now = time.time()
    with _guard:
        state = states.get(job)
        if not state:
            return None
        state.update(model=from_model, provider=provider, streak=0, probing=0, updated=now)
        ladder = _ladders.get(provider) or []
        went_down = (
            from_model in ladder
            and to_model in ladder
            and ladder.index(to_model) < ladder.index(from_model)
        )
        if went_down:
            # Reverting a step down: do not try that step again soon.
            state['floor_model'] = from_model
            state['floor_at'] = now
        snapshot = dict(state)

    def record(c):
        _write_state(c, snapshot)
        c.execute('UPDATE changes SET reverted = ? WHERE id = ?', (now, int(change_id)))

    _persist(record)
    return {'job': job, 'label': snapshot.get('label') or '', 'model': from_model}


def find(query: str) -> list[dict]:
    """Jobs whose key or label contains the owner's words ("báo cáo sáng", "reminder:abc")."""
    words = str(query or '').lower().split()
    if not words:
        return []
    phrase = ' '.join(words)
    matches = []
    for state in _all_states().values():
        haystack = f'{state["job"]} {state.get("label") or ""}'.lower()
        if phrase in haystack or all(word in haystack for word in words):
            matches.append(
                {
                    'job': state['job'],
                    'label': state.get('label') or '',
                    'model': state.get('model') or '',
                }
            )
    return matches[:8]
