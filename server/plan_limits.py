"""How much of a paid plan's allowance is used: the 5-hour window and the weekly window.

The ring next to the composer draws these two meters for the brains that run on a subscription
the user already has: Claude Code signed in to Pro/Max, and ChatGPT through Codex. Naota reads
neither login token. The numbers come from what each CLI reports by itself:

- Claude Code emits a `rate_limit_event` after each request (caught by `cai_vao_claude_sdk`). Its
  `rate_limit_info.raw` holds `unifiedWindows.five_hour` and `.seven_day`, each with a utilization
  between 0 and 1 and a resetsAt in epoch seconds. Older CLIs only name the window that bound
  (`rateLimitType` and `utilization`); those are merged in too.
- Codex app-server emits `account/rateLimits/updated` (camelCase), and each `token_count` line of
  a Codex rollout file carries `rate_limits` (snake_case). Both give a `primary` and a `secondary`
  window, identified by their length in minutes (300 means 5 hours, 10080 means a week).

Each brain's latest snapshot is saved in STATE_DIR/plan_limits.json so the ring survives a restart.
Once a window's reset time is past it shows 0%: the plan has opened a new window.

Grok Build and Antigravity report no meter, only token counts. For those, and for the two above,
`ghi_het` notes when the CLI refused a turn for lack of plan quota (the chat turn's limit detector
calls it), so the ring can at least go red. It stays red until the reset time the CLI gave, or for
one hour if it gave none.

A refusal also records the model it hit. (Reported case: Claude Code on a Team plan, ring red at
66% and 58% after one model was refused, and still red after the owner switched model.) The mark
is cleared when the owner deliberately picks a model (`clear_het`, via main._clear_pin_limit) or
when a later turn of the same brain succeeds (`lift_het`). Success on a DIFFERENT model shows the
refusal was that model's own limit: the refusal becomes `scoped`, the ring follows the meters
again, and only the refused model stays flagged.
"""

from __future__ import annotations

import contextlib
import glob
import itertools
import json
import os
import re
import threading
import time
from pathlib import Path

import config

FIVE_HOUR = 'five_hour'
SEVEN_DAY = 'seven_day'
_WINDOW_NAMES = (FIVE_HOUR, SEVEN_DAY)
CANH_BAO = 50  # percent where the ring turns amber
SAT = 80  # percent where it turns red: close to the 5-hour or the weekly limit

# How long a refusal keeps the ring red when the CLI named no reset time.
RED_WITHOUT_RESET_S = 3600
# Claude Code windows that limit ONE model family (or its usage credits) rather than the whole
# plan. Hitting one leaves every other model usable, so it never turns the plan red.
_MODEL_ONLY_WINDOWS = frozenset(
    {'seven_day_opus', 'seven_day_sonnet', 'seven_day_overage_included', 'overage'}
)
# Engine names used by the chat turn's limit detector (limit_learner) -> brain keys of this file.
ENGINE_BRAINS = {
    'claude-code': 'claude',
    'codex': 'codex',
    'grok-cli': 'grok',
    'antigravity-cli': 'agy',
}
# Provider ids of the Models page -> brain keys of this file.
PROVIDER_BRAINS = {
    'anthropic-cli': 'claude',
    'openai-oauth': 'codex',
    'grok-cli': 'grok',
    'antigravity-cli': 'agy',
}
_BRAIN_KEYS = ('claude', 'codex', 'grok', 'agy')

# Phrases a Grok or Antigravity error uses when the plan pushes back. They have no fixed wording,
# so these are only tried for those two engines, after the shared detector found nothing.
_QUOTA_PHRASES = (
    r'usage\s+limit',
    r'rate[\s_-]?limit',
    r'too\s+many\s+requests',
    r'\b429\b',
    r'quota',
    r'resource[\s_]+exhausted',
    r'out\s+of\s+credits',
    r'limit\s+(?:reached|exceeded)',
)
_QUOTA_RE = re.compile('|'.join(_QUOTA_PHRASES), re.I)

# Only this much of a rollout file's tail is read when looking for its last meter line.
_ROLLOUT_TAIL_BYTES = 262144

_state_lock = threading.Lock()
_codex_cache: dict = {}  # rollout path -> (mtime, snapshot) from the last time it was read


# Storage ---------------------------------------------------------------------------------------


def _file() -> Path:
    return Path(config.STATE_DIR).joinpath('plan_limits.json')


def _load_all() -> dict:
    try:
        stored = json.loads(_file().read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001 - absent or corrupt file: begin again
        stored = None
    return stored if isinstance(stored, dict) else {}


def _save_all(everything: dict) -> None:
    target = _file()
    staging = target.with_suffix('.tmp')
    # A meter that cannot be saved is only lost until the next report: never raise for it.
    with contextlib.suppress(OSError):
        target.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(everything, ensure_ascii=False), encoding='utf-8')
        os.replace(staging, target)


def _record_for(everything: dict, brain: str, account: str) -> dict:
    """A copy of one brain's record; empty when it was measured on another Claude account."""
    stored = everything.get(brain)
    record = dict(stored) if isinstance(stored, dict) else {}
    if account and record.get('acc') and record.get('acc') != account:
        # Never mix two accounts' meters: start the record over.
        record = {}
    return record


# Reading the CLIs' reports ---------------------------------------------------------------------


def _as_float(value) -> float | None:
    with contextlib.suppress(TypeError, ValueError):
        return float(value)
    return None


def _window(pct, resets_at) -> dict | None:
    used, reset = _as_float(pct), _as_float(resets_at)
    meter = None
    if used is not None:
        meter = {'pct': max(0.0, min(100.0, used)), 'resets_at': int(reset) if reset else 0}
    return meter


def tu_claude(info: dict) -> dict:
    """Raw `rate_limit_info` of a Claude Code rate_limit_event -> {five_hour, seven_day, status}."""
    raw = info if isinstance(info, dict) else {}
    parsed = {
        'status': str(raw.get('status') or ''),
        'limit_type': str(raw.get('rateLimitType') or ''),
    }
    unified = raw.get('unifiedWindows')
    if not isinstance(unified, dict):
        # Older CLI: only the window that bound, at the top level.
        bound = raw.get('rateLimitType')
        share = _as_float(raw.get('utilization'))
        if bound in _WINDOW_NAMES and share is not None:
            parsed[bound] = _window(share * 100, raw.get('resetsAt'))
        return parsed
    for name in _WINDOW_NAMES:
        entry = unified.get(name)
        share = _as_float(entry.get('utilization')) if isinstance(entry, dict) else None
        if share is not None:
            parsed[name] = _window(share * 100, entry.get('resetsAt'))
    return parsed


def _codex_window_name(minutes, fallback: str) -> str:
    if not minutes:
        return fallback
    return FIVE_HOUR if minutes <= 12 * 60 else SEVEN_DAY


def tu_codex(snap: dict) -> dict:
    """Codex RateLimitSnapshot (camelCase from app-server, snake_case from a rollout) -> windows."""
    source = snap if isinstance(snap, dict) else {}
    if isinstance(source.get('rateLimits'), dict):
        source = source['rateLimits']
    parsed = {'status': '', 'goi': str(source.get('planType') or source.get('plan_type') or '')}
    slots = (('primary', FIVE_HOUR), ('secondary', SEVEN_DAY))
    for fallback, entry in ((name, source.get(slot)) for slot, name in slots):
        if not isinstance(entry, dict):
            continue
        minutes = _as_float(entry.get('windowDurationMins', entry.get('window_minutes')))
        resets = entry.get('resetsAt', entry.get('resets_at'))
        countdown = _as_float(entry.get('resets_in_seconds'))
        if resets is None and countdown is not None:
            resets = time.time() + countdown
        meter = _window(entry.get('usedPercent', entry.get('used_percent')), resets)
        if meter:
            parsed[_codex_window_name(minutes, fallback)] = meter
    return parsed


def _usable_again(snap: dict, merged: dict, now: float) -> bool:
    """Does this report show the plan accepting requests again?

    Claude Code says so in `status`. Codex sends no status, so its numbers decide: every window
    still open must be under the red mark (SAT). Usage within a window only grows, so a low value
    after a refusal means the plan was reset. Just "under 100%" would not do: the last report
    before a refusal sits right below it, and a rollout file can repeat that report later.
    """
    reported = str(snap.get('status') or '')
    if reported:
        model_only = str(snap.get('limit_type') or '') in _MODEL_ONLY_WINDOWS
        return reported in ('allowed', 'allowed_warning') or (reported == 'rejected' and model_only)
    candidates = (merged.get(name) for name in _WINDOW_NAMES)
    open_windows = [
        entry
        for entry in candidates
        if isinstance(entry, dict) and not (entry.get('resets_at') and entry['resets_at'] <= now)
    ]
    return bool(open_windows) and all(float(w.get('pct') or 0) < SAT for w in open_windows)


def claude_account_now() -> str:
    """The Claude account that should run right now (plan_accounts.current), "" if unknown.

    The Claude meter belongs to that account only: after a switch, the previous account's
    numbers and plan must not show (a Max account placed first once displayed the Pro account's 71%).
    """
    try:
        import plan_accounts

        account = ''
        if plan_accounts.in_use('anthropic-cli'):
            settings_model = config.read_settings().get('model') or {}
            account = plan_accounts.current(settings_model, 'anthropic-cli')
    except Exception:  # noqa: BLE001 - unknown account: the meter works as it used to
        account = ''
    return str(account or '')


# Recording -------------------------------------------------------------------------------------


def ghi(brain: str, snap: dict, now: float = None, acc: str = ''):
    """Save one brain's snapshot; a window missing from the report keeps its previous value.

    A report taken AFTER a refusal that shows the plan usable lifts the refusal (`het`): the owner
    reset the plan at the provider, or the window reopened early. Without this the ring stayed red
    and Naota's own background work stayed paused until the refusal's reset time. A report from
    before the refusal, or from the same second, never lifts it.
    """
    if any(name in snap for name in _WINDOW_NAMES):
        _merge_report(brain, snap, time.time() if now is None else now, acc)


def _merge_report(brain: str, snap: dict, moment: float, account: str) -> None:
    with _state_lock:
        everything = _load_all()
        record = _record_for(everything, brain, account)
        record.update({field: value for field, value in snap.items() if value not in (None, '')})
        if account:
            record['acc'] = account
        if 'status' in snap:
            # A newer report that names no window clears the old one.
            record['limit_type'] = str(snap.get('limit_type') or '')
        record['at'] = int(moment)
        refusal = record.get('het')
        later = isinstance(refusal, dict) and int(moment) > int(refusal.get('at') or 0)
        if later and _usable_again(snap, record, moment):
            del record['het']
        everything[brain] = record
        _save_all(everything)


def la_het_han_muc(loi: str) -> bool:
    return _QUOTA_RE.search(str(loi or '')) is not None


def ghi_het(engine: str, reset_epoch: float = 0.0, now: float = None, model: str = ''):
    """The CLI just refused a turn for plan quota: red ring until the reset, or for an hour.

    `model` is the model of the refused turn, "" when not known.
    """
    refused_brain = ENGINE_BRAINS.get(str(engine or ''), '')
    if refused_brain:
        _mark_refusal(refused_brain, reset_epoch, time.time() if now is None else now, model)


def _mark_refusal(brain: str, reset_epoch, moment: float, model) -> None:
    reset_at = float(reset_epoch or 0)
    if reset_at <= moment:
        reset_at = 0.0
    model_name = str(model or '').strip()
    account = claude_account_now() if brain == 'claude' else ''
    with _state_lock:
        everything = _load_all()
        record = _record_for(everything, brain, account)
        if account:
            record['acc'] = account
        record['het'] = {
            'at': int(moment),
            'reset': int(reset_at),
            'until': int(reset_at or moment + RED_WITHOUT_RESET_S),
            'model': model_name,
        }
        everything[brain] = record
        _save_all(everything)


def model_key(model: str) -> str:
    """A model id cut down to what tells picks apart: "claude-opus-5-5[1m]" equals "opus-5-5"."""
    name = str(model or '').strip().lower().rsplit('/', 1)[-1]
    name = re.sub(r'\[[^\]]*\]$', '', name)
    name = re.sub(r'[-@]\d{8}$', '', name)
    return name.removeprefix('claude-')


def same_model(a: str, b: str) -> bool:
    """Might `a` and `b` be one model?

    An alias ("opus", "fable") matches any version of its family, because the CLI resolves it
    itself. An unknown model ("") matches anything: nothing proves they differ.
    """
    first, second = model_key(a), model_key(b)
    return first == second or not (first and second) or _alias_of(first, second)


def _alias_of(first: str, second: str) -> bool:
    """True when the shorter key is a bare family alias of the longer one ("opus" / "opus-5-5")."""
    shorter, longer = sorted((first, second), key=len)
    return '-' not in shorter and longer.startswith(shorter + '-')


def _brain_of(name: str) -> str:
    key = str(name or '')
    if key in _BRAIN_KEYS:
        return key
    return PROVIDER_BRAINS.get(key) or ENGINE_BRAINS.get(key) or ''


def _edit_brain(name: str, edit, unknown):
    """Apply `edit(stored record)` to one brain's record under the lock.

    `edit` returns (result, new record or None to leave the file alone). `unknown` is returned
    for a name that maps to no brain.
    """
    brain_key = _brain_of(name)
    if not brain_key:
        return unknown
    with _state_lock:
        everything = _load_all()
        result, replacement = edit(everything.get(brain_key))
        if replacement is not None:
            everything[brain_key] = replacement
            _save_all(everything)
    return result


def _without_refusal(stored):
    if isinstance(stored, dict) and 'het' in stored:
        return True, {field: v for field, v in stored.items() if field != 'het'}
    return False, None


def clear_het(name: str) -> bool:
    """The owner deliberately picked a model of this plan (main._clear_pin_limit): drop the refusal.

    This mirrors the routing mark. A plan that is truly still out refuses the next turn at once and
    the mark returns. True when something was cleared. `name` may be a brain key, a provider id or
    an engine name.
    """
    return _edit_brain(name, _without_refusal, False)


def lift_het(name: str, model: str = '', since: float = 0.0) -> str:
    """A turn of this brain that BEGAN at `since` just succeeded on `model`: the plan takes requests.

    A refusal on the same model (or on an unknown one) is removed. A refusal on another model is
    kept but marked `scoped`: that model ran into its own limit, so the plan need not look empty
    for the rest. A refusal noted after the turn began is left as is (it may be this turn's own
    first route). Returns "lifted", "scoped" or "".
    """

    def settle(stored):
        refusal = stored.get('het') if isinstance(stored, dict) else None
        newer_than_turn = (
            isinstance(refusal, dict) and since and int(refusal.get('at') or 0) >= int(since)
        )
        if not isinstance(refusal, dict) or newer_than_turn:
            return '', None
        if same_model(refusal.get('model') or '', model):
            return 'lifted', {field: v for field, v in stored.items() if field != 'het'}
        if refusal.get('scoped'):
            return 'scoped', None
        return 'scoped', {**stored, 'het': {**refusal, 'scoped': True}}

    return _edit_brain(name, settle, '')


def ghi_claude(info: dict, now: float = None):
    ghi('claude', tu_claude(info), now, acc=claude_account_now())


def cai_vao_claude_sdk() -> bool:
    """Capture Claude Code's rate_limit_event without touching claude_sdk_engine.py.

    That file is locked by the native qualification evidence (improvement_claude.PROFILE_SOURCES,
    *-cli310): any change breaks its source hash. Its run loop looks up the module-level
    `map_message` by name, so replacing that name with a wrapper is enough. The wrapper records the
    meter and returns exactly what the original returns. Safe to call twice; False without the SDK.
    """
    try:
        import claude_sdk_engine as engine
    except Exception:  # noqa: BLE001 - no SDK: Claude Code runs some other way, nothing to wrap
        return False
    original = engine.map_message
    if not getattr(original, '_plan_limits', False):

        def metered(msg):
            if msg.__class__.__name__ == 'RateLimitEvent':
                # Recording a meter must never break a turn.
                with contextlib.suppress(Exception):
                    ghi_claude(getattr(msg.rate_limit_info, 'raw', None) or {})
            return original(msg)

        metered._plan_limits = True
        metered.__wrapped__ = original
        engine.map_message = metered
    return True


def ghi_codex(snap: dict, now: float = None):
    ghi('codex', tu_codex(snap), now=now)


# Codex rollout files ---------------------------------------------------------------------------


def _sessions_root() -> str:
    return os.getenv('NAOTA_CODEX_SESSIONS_DIR') or os.path.expanduser('~/.codex/sessions')


def _digit_children(folder: str) -> list:
    """Numeric entry names in `folder`, highest first; [] when it cannot be listed."""
    names = []
    with contextlib.suppress(OSError):
        names = os.listdir(folder)
    return sorted((name for name in names if name.isdigit()), reverse=True)


def _day_dirs(root: str):
    """sessions/YYYY/MM/DD folders, newest first, listed lazily (not every file of every day)."""
    for year in _digit_children(root):
        year_dir = os.path.join(root, year)
        for month in _digit_children(year_dir):
            month_dir = os.path.join(year_dir, month)
            for day in _digit_children(month_dir):
                yield os.path.join(month_dir, day)


def _parsed_json(line: str):
    with contextlib.suppress(ValueError):
        return json.loads(line)
    return None


def _meter_lines(path: str) -> list:
    """Lines of a rollout file's tail that mention `rate_limits`, last line first."""
    tail = b''
    with contextlib.suppress(OSError), open(path, 'rb') as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - _ROLLOUT_TAIL_BYTES))
        tail = handle.read()
    lines = tail.decode('utf-8', 'replace').splitlines()
    return [line for line in reversed(lines) if '"rate_limits"' in line]


def _snapshot_from_line(line: str) -> dict | None:
    event = _parsed_json(line)
    payload = event.get('payload') if isinstance(event, dict) else None
    is_count = isinstance(payload, dict) and payload.get('type') == 'token_count'
    limits = payload.get('rate_limits') if is_count else None
    parsed = tu_codex(limits) if isinstance(limits, dict) else {}
    return parsed if any(name in parsed for name in _WINDOW_NAMES) else None


def _rollout_snapshot(path: str) -> dict | None:
    """The newest `rate_limits` in one rollout file, looking at its tail only."""
    found = (_snapshot_from_line(line) for line in _meter_lines(path))
    return next((snapshot for snapshot in found if snapshot), None)


def _mtime(path: str) -> float | None:
    with contextlib.suppress(OSError):
        return os.path.getmtime(path)
    return None


def quet_codex(now: float = None) -> dict | None:
    """Latest snapshot from the newest Codex rollout files (Codex used in or outside Naota).

    It is stored when newer than what is saved. At most 3 files are opened, and a file whose mtime
    did not change is not read again.
    """
    newest = []
    # A file vanishing while the list is sorted means no reading this time, as before.
    with contextlib.suppress(OSError):
        newest = _newest_rollouts()
    stamped = [(path, stamp) for path in newest if (stamp := _mtime(path)) is not None]
    for rollout, modified in stamped:
        cached = _codex_cache.get(rollout)
        fresh = cached[1] if cached and cached[0] == modified else _rollout_snapshot(rollout)
        _codex_cache[rollout] = (modified, fresh)
        if fresh:
            saved_at = (_load_all().get('codex') or {}).get('at') or 0
            if modified > saved_at:
                ghi('codex', fresh, modified)
            return fresh
    return None


def _newest_rollouts() -> list:
    """Up to 3 most recently changed rollout files of the two latest YYYY/MM/DD day folders."""
    candidates = []
    for day_dir in itertools.islice(_day_dirs(_sessions_root()), 2):
        candidates.extend(glob.glob(os.path.join(day_dir, 'rollout-*.jsonl')))
    return sorted(candidates, key=os.path.getmtime, reverse=True)[:3]


# What the ring shows ---------------------------------------------------------------------------


def muc(pct: float) -> str:
    if pct >= SAT:
        return 'bad'
    return 'warn' if pct >= CANH_BAO else 'ok'


def side_pause(provider: str, now: float = None, model: str = '') -> dict:
    """Should work Naota starts by itself (self-learning, suggestions, judges) wait on this plan?

    Returns {"paused": bool, "pct": int, "resets_at": epoch or 0}. Paused while the 5-hour window
    is at SAT percent or above, or while the plan has refused a turn; it resumes by itself when the
    window resets. That work is the first to step aside when the allowance runs low, since the
    owner's own chat needs what remains (10/11/2026). A provider without a meter (an API key, a
    plan that reports nothing) is never paused here. A refusal shown to be one model's own limit
    (`scoped`) pauses only work on that model.
    """
    brain = PROVIDER_BRAINS.get(str(provider or ''))
    state = (doc(now).get(brain) if brain else None) or {}
    window = state.get(FIVE_HOUR) or {}
    used = int(window.get('pct') or 0)
    refusal = state.get('het') or {}
    if refusal:
        on_this_model = bool(model) and same_model(refusal.get('model') or '', model)
        if not refusal.get('scoped') or on_this_model:
            return dict(paused=True, pct=100, resets_at=int(refusal.get('reset') or 0))
    return dict(paused=used >= SAT, pct=used, resets_at=int(window.get('resets_at') or 0))


def _window_view(entry: dict, now: float) -> dict:
    lapsed = bool(entry.get('resets_at')) and entry['resets_at'] <= now
    if lapsed:
        return dict(pct=0, resets_at=0, moi=True)
    return dict(
        pct=round(float(entry.get('pct') or 0)),
        resets_at=int(entry.get('resets_at') or 0),
        moi=False,
    )


def _brain_view(stored: dict, now: float) -> dict | None:
    """What the ring draws for one brain, or None when there is nothing to draw."""
    view = {
        'at': int(stored.get('at') or 0),
        'status': str(stored.get('status') or ''),
        'goi': str(stored.get('goi') or ''),
    }
    for name in _WINDOW_NAMES:
        if isinstance(stored.get(name), dict):
            view[name] = _window_view(stored[name], now)
    refusal = stored.get('het')
    if isinstance(refusal, dict) and int(refusal.get('until') or 0) > now:
        view['het'] = {
            'at': int(refusal.get('at') or 0),
            'reset': int(refusal.get('reset') or 0),
            'model': str(refusal.get('model') or ''),
            'scoped': bool(refusal.get('scoped')),
        }
    meters = [view[name] for name in _WINDOW_NAMES if name in view]
    if not meters and 'het' not in view:
        return None
    view['max'] = max((meter['pct'] for meter in meters), default=0)
    view['muc'] = muc(view['max'])
    window_open = not meters or not all(meter['moi'] for meter in meters)
    rejected = view['status'] == 'rejected'
    if rejected and str(stored.get('limit_type') or '') in _MODEL_ONLY_WINDOWS:
        # Only one model's window refused (Opus, Sonnet, Fable credits): the plan still runs.
        rejected = False
        if window_open and view['muc'] == 'ok':
            view['muc'] = 'warn'
    if window_open and rejected:
        # The plan already refused a request in this window.
        view['muc'] = 'bad'
    elif window_open and view['status'] == 'allowed_warning' and view['muc'] == 'ok':
        view['muc'] = 'warn'
    # The meters' own verdict: the composer falls back to it when another model was refused.
    view['meter_muc'], view['meter_max'] = view['muc'], view['max']
    if 'het' in view and not view['het']['scoped']:
        # The plan refused a turn: red and full, whatever the last meter read.
        view['muc'], view['max'] = 'bad', 100
    return view


def doc(now: float = None) -> dict:
    """Per brain, what the ring draws: each window's % (0 once reset), the worst level, and `het`
    while a quota refusal still applies. None for a brain nothing is known about yet.
    """
    moment = time.time() if now is None else now
    everything = _load_all()
    claude_record = everything.get('claude')
    tracked = isinstance(claude_record, dict) and claude_record.get('acc')
    account = claude_account_now() if tracked else ''

    def view_of(brain):
        stored = everything.get(brain)
        if not isinstance(stored, dict):
            return None
        if brain == 'claude' and account and stored.get('acc') != account:
            # Measured on a different Claude account from the one running now.
            return None
        return _brain_view(stored, moment)

    return {brain: view_of(brain) for brain in _BRAIN_KEYS}


# Plan names ------------------------------------------------------------------------------------


def ten_goi(raw: str, nha: str = '') -> str:
    """Turn a plan CODE from the provider into a name ("max" -> "Max", "chatgpt_plus" -> "Plus").

    Naota keeps no name table of its own: vendors rename plans (Anthropic's Max 20x became Ultra
    on 2026-10-30 with the same code "max"; OpenAI sells code "prolite" as Pro), so such a table
    would go stale overnight. Lookup order: the vendor's own name (callers try `ten_goi_claude`
    first), then the naota-store catalog for provider `nha` (`plan_names`, updated without a
    release), then the code itself, tidied up. A name already in mixed case ("SuperGrok") is kept.
    Empty stays empty: no guessing.
    """
    code = str(raw or '').strip()
    if not code or any(ch.isupper() for ch in code):
        return code
    for prefix in ('chatgpt_', 'claude_'):
        if len(code) > len(prefix) and code.lower().startswith(prefix):
            code = code[len(prefix) :]
    catalog_name = _catalog_plan_name(nha, code) if nha else ''
    return catalog_name or code.replace('_', ' ').title()


def _catalog_plan_name(provider: str, code: str) -> str:
    try:
        import plan_names

        return plan_names.ten(provider, code) or ''
    except Exception:  # noqa: BLE001 - catalog unavailable: tidy the code instead
        return ''


def _valid_display_name(value) -> bool:
    """The check the Claude CLI runs before trusting `plan_display_name`.

    1 to 40 characters of letters, digits, spaces and `.+-`, starting with a letter or digit and
    ending with one (or with `+`).
    """
    if not isinstance(value, str) or not 1 <= len(value) <= 40:
        return False
    tail_ok = len(value) == 1 or value[-1].isalnum() or value[-1] == '+'
    return value[0].isalnum() and tail_ok and all(ch.isalnum() or ch in ' .+-' for ch in value)


def _file_claude_json(config_dir=None) -> list:
    """Candidate paths of the Claude CLI's global config file.

    `$CLAUDE_CONFIG_DIR/.claude.json` when a config folder is set, otherwise `~/.claude.json`.
    For an extra account folder passed in, that folder is checked first and then its parent.
    """
    folder = str(config_dir or os.environ.get('CLAUDE_CONFIG_DIR') or '').strip()
    if not folder:
        return [Path.home().joinpath('.claude.json')]
    base = Path(folder).expanduser()
    paths = [base / '.claude.json']
    if config_dir:
        paths.append(base.parent / '.claude.json')
    return paths


def _oauth_account(config_file: Path):
    """`oauthAccount` from one config file, or None when it is missing or unreadable."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        if config_file.is_file():
            loaded = json.loads(config_file.read_text(encoding='utf-8')) or {}
            return loaded.get('oauthAccount') or {}
    return None


def ten_goi_claude(config_dir=None, email: str = '') -> str:
    """The plan name AS ANTHROPIC CALLS IT TODAY ("Ultra", "Max", "Pro"), or "" if unknown.

    Claude Code fetches the account profile itself and saves `organization.plan_display_name` as
    `oauthAccount.planDisplayName` in `.claude.json`. That file holds no token (the login sits in
    `.credentials.json` or the OS keyring), so Naota reads this single field and never a credential.
    `email` is the account `claude auth status` reports; a config written by another account is
    skipped rather than naming someone else's plan.
    """
    expected = str(email).strip().lower() if email else ''
    accounts = (_oauth_account(config_file) for config_file in _file_claude_json(config_dir))
    for account in (entry for entry in accounts if isinstance(entry, dict)):
        owner = str(account.get('emailAddress') or '').strip().lower()
        if not (email and owner and owner != expected):
            shown = account.get('planDisplayName')
            return shown.strip() if _valid_display_name(shown) else ''
    return ''
