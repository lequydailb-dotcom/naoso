"""Recipes: a recurring job should not have to rediscover each morning how to read its own data.

Take a reminder like "7 am: yesterday's sales". Every day it walks the same path: find the tool,
read how to call it, call it, call the next one. Only the dates move. This module records the READ
calls of a recurring job; once the same path has been seen on different days, Naota walks it itself
before the model starts and gives the model the results. The model goes straight to judging and
writing. Anything that acts on the world (sending, posting, ordering) remains the model's decision,
made in that run, every time.

Why this is safe to leave running alone:

  Proof instead of guesses. A recipe is only used after two runs on different days produced the
  same path. For every date found in the arguments, Naota keeps ALL explanations that still fit
  every observed run ("yesterday", "this week's Monday", "a fixed date", ...). On a given day the
  recipe is replayed only if all surviving explanations agree on one date. If they disagree (the
  first Monday, the first of a month) the job runs normally, and that run becomes new evidence that
  rules the wrong explanations out.

  Reads only, and declared ones. Only calls that are DECLARED reads get recorded (listed as such in
  the catalogue, or named get/list/search/report... by the tool itself), and each one is checked
  again before replay; anything else stops the replay. A tool nobody described is never repeated.

  Only what can be moved. Dates are understood as YYYY-MM-DD. A path whose arguments carry a
  period written any other way (a month "2026-11", a week number, "01/11/2026", a timestamp) is not
  learned, because Naota would not know how to shift it to the next day.

  It corrects itself. If, after a replay, the model calls one of the recipe's tools again, the
  prefetch missed what the job needed; that counts against the recipe like a failed replay.

  Failures fall back. An erroring step, an edited task text, a vanished tool: the job runs exactly
  as it did before recipes existed. Two failed replays in a row delete the recipe.

  Out in the open. One JSON file per job under <brain>/Naota/recipes/; deleting the file forgets it.

The model sees the arguments of every prefetched call, so a wrong period is visible to it, and it
is told it may call any tool again.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

VERSION = 1
MAX_STEPS = 12
MAX_ARGS_CHARS = 6000
PREFETCH_TOTAL_CHARS = 24_000
PREFETCH_STEP_CHARS = 8_000
MIN_OBSERVATIONS = 2
MAX_FAILS = 2
QUERY_TOOL = 'naota_query'

# An ISO date (20xx-MM-DD) that is not part of a longer number.
_ISO_DATE = re.compile(r'(?<!\d)(20\d\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)')
_DATE_SLOT = re.compile(r'\{\{d(\d+)\}\}')
_RESULT_REF = re.compile(r'tr_[0-9a-f]{24}')
_REF_SLOT = r'\{\{ref(\d+)\}\}'
# Calls whose only job is to explain how another tool is called; replaying them wastes characters.
_HELP_TOOL = re.compile(r'(describe|schema|introspect|help|usage_guide|list_actions)', re.I)

_lock = threading.RLock()
# Recording of the run in progress, per job: steps, refs (result ref -> step index), and flags.
_live: dict = {}

_TRUTHY = ('1', 'true', 'on', 'yes')
_FALSY = ('0', 'false', 'off', 'no')


def enabled() -> bool:
    """Setting `mcp.recipes` (true by default); the env var NAOTA_RECIPES=0|1 overrides it."""
    override = (os.getenv('NAOTA_RECIPES') or '').strip().lower()
    if override in _FALSY:
        return False
    if override in _TRUTHY:
        return True
    try:
        import config

        mcp_settings = config.read_settings().get('mcp') or {}
        return mcp_settings.get('recipes', True) is not False
    except Exception:  # noqa: BLE001
        return True


def base_job(job: str) -> str:
    """Map 'reminder:<id>:<slot>' to 'reminder:<id>', so all firings of a reminder share a recipe."""
    pieces = str(job or '').split(':')
    if len(pieces) < 2 or pieces[0] != 'reminder' or not pieces[1]:
        return ''
    return f'{pieces[0]}:{pieces[1]}'


def today(tz=None) -> date:
    try:
        zone = tz
        if zone is None:
            import localefmt

            zone = localefmt.tz()
        return datetime.now(zone).date()
    except Exception:  # noqa: BLE001
        return date.today()


# ---- dates and the explanations behind them ---------------------------------------------------


def _month_first(anchor: date, offset: int) -> date:
    """First day of the month `offset` months away from `anchor`'s month."""
    index = anchor.year * 12 + anchor.month - 1 + offset
    year, month = divmod(index, 12)
    return date(year, month + 1, 1)


def _month_last(first: date) -> date:
    return first.replace(day=calendar.monthrange(first.year, first.month)[1])


def _compute(kind, k, run_day: date):
    """The date an explanation stands for on `run_day`; None for an unknown kind. May raise."""
    if kind == 'literal':
        return date.fromisoformat(k)
    if kind == 'day':
        return run_day + timedelta(days=int(k))
    this_monday = run_day - timedelta(days=run_day.weekday())
    if kind in ('week_start', 'week_end'):
        shift = 7 * int(k) + (6 if kind == 'week_end' else 0)
        return this_monday + timedelta(days=shift)
    this_month = run_day.replace(day=1)
    if kind == 'month_start':
        return _month_first(this_month, int(k))
    if kind == 'month_end':
        return _month_last(_month_first(this_month, int(k)))
    if kind == 'year_start':
        return date(run_day.year + int(k), 1, 1)
    if kind == 'year_end':
        return date(run_day.year + int(k), 12, 31)
    if kind in ('quarter_start', 'quarter_end'):
        quarter_month = (run_day.month - 1) // 3 * 3 + 1
        quarter_first = _month_first(date(run_day.year, quarter_month, 1), 3 * int(k))
        if kind == 'quarter_start':
            return quarter_first
        return _month_last(_month_first(quarter_first, 2))
    if kind == 'month_same_day':
        # The run day's day-of-month in an earlier month, capped at that month's last day.
        target_month = _month_first(this_month, int(k))
        last_day = calendar.monthrange(target_month.year, target_month.month)[1]
        return target_month.replace(day=min(run_day.day, last_day))
    if kind == 'prev_business_day':
        # Nearest Monday-to-Friday day strictly before the run day.
        candidate = run_day - timedelta(days=1)
        while candidate.weekday() > 4:
            candidate -= timedelta(days=1)
        return candidate
    return None


# Explanations tried for every date, in the order they are listed in a recipe file. Within a group
# the kinds alternate per offset (week_start -8, week_end -8, week_start -7, ...).
_DIRECT_GROUPS = (
    (('week_start', 'week_end'), range(-8, 2)),
    (('month_start', 'month_end'), range(-13, 2)),
    (('year_start', 'year_end'), (-1, 0)),
)
_GUARDED_GROUPS = (
    (('quarter_start',), range(-5, 2)),
    (('quarter_end',), range(-5, 2)),
    (('month_same_day',), range(-12, 0)),
    (('prev_business_day',), (0,)),
)


def explain(found: date, run_day: date) -> list:
    """Every explanation for `found` turning up in a call made on `run_day`."""
    reasons = [['literal', found.isoformat()]]
    distance = (found - run_day).days
    if abs(distance) <= 400:
        reasons.append(['day', distance])
    for kinds, offsets in _DIRECT_GROUPS:
        for k in offsets:
            reasons.extend([kind, k] for kind in kinds if _compute(kind, k, run_day) == found)
    for kinds, offsets in _GUARDED_GROUPS:
        for k in offsets:
            reasons.extend([kind, k] for kind in kinds if evaluate([kind, k], run_day) == found)
    return reasons


def evaluate(explanation: list, run_day: date) -> date | None:
    kind, k = explanation[0], explanation[1]
    try:
        return _compute(kind, k, run_day)
    except (ValueError, TypeError, OverflowError):
        return None


def skeleton(steps: list) -> tuple:
    """Return (the steps as JSON with each date swapped for a numbered slot, the dates in slot
    order)."""
    serialized = json.dumps(steps, ensure_ascii=False, sort_keys=True)
    dates = []

    def to_slot(match):
        year, month, day = (int(match.group(n)) for n in (1, 2, 3))
        dates.append(date(year, month, day))
        return '{{d%d}}' % (len(dates) - 1)

    return _ISO_DATE.sub(to_slot, serialized), dates


# An argument name that suggests it holds a period (English and Vietnamese words).
_PERIOD_KEY_RE = re.compile(
    r'(^|_)(month|year|week|quarter|day|date|period|thang|nam|tuan|quy|ngay|ky|since|until|from|to|start|end|'
    r'after|before)(_|$)',
    re.I,
)
# Period spellings Naota cannot shift to another day. The Unix-time pattern must stay at index 4.
_PERIOD_TEXT_RES = (
    # year and month only: 2026-11, 2026/11
    re.compile(r'(?<![\d-])20\d\d[-/.](0?[1-9]|1[0-2])(?![\d-])'),
    # day first: 01/11/2026, 1.11.26
    re.compile(r'(?<!\d)\d{1,2}[/.]\d{1,2}[/.](20)?\d\d(?!\d)'),
    # year first with slashes or dots: 2026/11/01
    re.compile(r'(?<!\d)20\d\d[/.]\d{1,2}[/.]\d{1,2}(?!\d)'),
    # compact: 20261110
    re.compile(r'(?<!\d)20\d\d(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)'),
    # Unix time in seconds or milliseconds
    re.compile(r'(?<!\d)1[6-9]\d{8}(\d{3})?(?!\d)'),
    # week of a year: 46/2026, W46-2026
    re.compile(r'(?<![\w-])W?(0?[1-9]|[1-4]\d|5[0-3])[-/]20\d\d(?![\w-])'),
)
_UNIX_TIME = _PERIOD_TEXT_RES[4]


def _period_in(node, key: str) -> str:
    """First unmovable period inside `node` (found under argument name `key`), or ''."""
    if isinstance(node, dict):
        children = ((value, str(name)) for name, value in node.items())
    elif isinstance(node, list):
        children = ((value, key) for value in node)
    else:
        return _period_in_scalar(node, key)
    for child, child_key in children:
        hit = _period_in(child, child_key)
        if hit:
            return hit
    return ''


def _period_in_scalar(node, key: str) -> str:
    if node is None or isinstance(node, bool):
        return ''
    period_name = bool(key) and bool(_PERIOD_KEY_RE.search(key))
    if isinstance(node, (int, float)):
        # A bare number under a period-ish name (month 11, year 2026, week 46), or a timestamp.
        if period_name or _UNIX_TIME.fullmatch(str(int(node))):
            return f'{key}={node}'
        return ''
    without_dates = _ISO_DATE.sub('', str(node))
    if any(pattern.search(without_dates) for pattern in _PERIOD_TEXT_RES):
        return f'{key}={str(node)[:40]}'
    if period_name and re.fullmatch(r'\s*\d{1,4}\s*', without_dates):
        return f'{key}={without_dates.strip()}'
    return ''


def unmovable_period(steps: list) -> str:
    """'' when every period in the arguments is a YYYY-MM-DD date. Otherwise a short description of
    the first period Naota could not recompute for another day; such a path never becomes a
    recipe."""
    arguments = [step.get('args') for step in steps if isinstance(step, dict)]
    return _period_in(arguments, '')


def fill(skel: str, dates: list) -> list:
    def to_date(match):
        return dates[int(match.group(1))].isoformat()

    return json.loads(_DATE_SLOT.sub(to_date, skel))


# ---- recording a run --------------------------------------------------------------------------


def begin(job: str, run_day: date | None = None) -> None:
    """Open the recording of one run. The run day is pinned now: a job starting at 23:58 that ends
    after midnight wanted the dates of the day it started."""
    key = base_job(job)
    if not key or not enabled():
        return
    recording = {
        'steps': [],
        'refs': {},
        'replayed': False,
        'bad': False,
        'paused': False,
        'replay_failed': False,
        'recalled': False,
        'recipe_tools': set(),
        'run_day': run_day or today(),
    }
    with _lock:
        _live[key] = recording


def _swap_refs(args: Any, refs: dict, state: dict) -> Any:
    """Point stored-result references at the step that produced them. A reference this run did not
    produce (another run's, or invented) cannot be replayed, so the recording is marked bad."""
    serialized = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)

    def to_slot(match):
        ref = match.group(0)
        if ref in refs:
            return '{{ref%d}}' % refs[ref]
        state['bad'] = True
        return ref

    return json.loads(_RESULT_REF.sub(to_slot, serialized))


def _called_tool(tool: str, args: Any):
    if tool == QUERY_TOOL and isinstance(args, dict):
        return (args or {}).get('tool')
    return tool


def note_call(job: str, tool: str, args: Any, *, ok: bool, ref: str = '') -> None:
    """Record one read call the model made during a recurring job (the hub calls this)."""
    key = base_job(job)
    if not key:
        return
    with _lock:
        rec = _live.get(key)
        if rec is None or rec['paused']:
            return
        if rec['replayed']:
            # The model went back to a source that had already been prefetched, so the prefetch
            # was not what this run needed (wrong period, missing page).
            called = _called_tool(tool, args)
            if called and called in rec['recipe_tools']:
                rec['recalled'] = True
            return
        # Failed attempts are not part of the path that worked; help calls are not worth replaying.
        if not ok or _HELP_TOOL.search(str(tool or '')):
            return
        if len(rec['steps']) >= MAX_STEPS:
            rec['bad'] = True
            return
        cleaned = _swap_refs(args if isinstance(args, dict) else {}, rec['refs'], rec)
        if len(json.dumps(cleaned, ensure_ascii=False, default=str)) > MAX_ARGS_CHARS:
            rec['bad'] = True
            return
        rec['steps'].append({'tool': str(tool), 'args': cleaned})
        if ref and ref not in rec['refs']:
            rec['refs'][ref] = len(rec['steps']) - 1


def pause(job: str) -> None:
    """Suspend recording while the recipe's own calls run, so they do not record themselves."""
    key = base_job(job)
    with _lock:
        rec = _live.get(key)
        if rec is not None:
            rec['paused'] = True


def _tools_of(steps) -> set:
    names = set()
    for step in steps or []:
        outer = step.get('tool')
        names.add(str(outer or ''))
        inner = (step.get('args') or {}).get('tool') if outer == QUERY_TOOL else None
        if inner:
            names.add(str(inner))
    names.discard(QUERY_TOOL)
    return names


def replay_done(
    vault_root: str, job: str, ok: bool, reason: str = '', steps: list | None = None
) -> None:
    """Report how a replay went. Success turns this into a replayed run. Failure counts against the
    recipe and the run continues the normal way, recorded afresh. reason="too_big" means the data
    cannot fit in a prompt: not a failure, and tomorrow will be no different, so the recipe is
    switched off rather than retried."""
    key = base_job(job)
    with _lock:
        rec = _live.get(key)
        if rec is None:
            return
        rec['paused'] = False
        if ok:
            rec['replayed'] = True
            rec['recipe_tools'] |= _tools_of(steps)
            return
        rec.update(steps=[], refs={}, bad=False, replay_failed=reason != 'too_big')
    recipe = load(vault_root, job)
    if recipe is None:
        return
    if reason == 'too_big':
        recipe['disabled'] = 'too_big'
        _save(vault_root, key, recipe)
        return
    recipe['fails'] = int(recipe.get('fails') or 0) + 1
    if recipe['fails'] < MAX_FAILS:
        _save(vault_root, key, recipe)
    else:
        forget(vault_root, job)


def _path(vault_root: str, key: str) -> Path:
    file_stem = re.sub(r'[^A-Za-z0-9_.-]', '_', key)[:120]
    return Path(vault_root, 'Naota', 'recipes', file_stem + '.json')


def load(vault_root: str, job: str) -> dict | None:
    key = base_job(job)
    if not key or not vault_root:
        return None
    try:
        stored = json.loads(_path(vault_root, key).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(stored, dict) or stored.get('version') != VERSION:
        return None
    return stored


def _save(vault_root: str, key: str, data: dict) -> None:
    target = _path(vault_root, key)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_suffix('.json.tmp')
    staging.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(staging, target)


def forget(vault_root: str, job: str) -> None:
    key = base_job(job)
    if not key or not vault_root:
        return
    try:
        _path(vault_root, key).unlink()
    except OSError:
        pass


def task_sha(text: str, mode: str) -> str:
    normalized = ' '.join(str(text or '').split())
    fingerprint = str(mode or '') + '\n' + normalized
    return hashlib.sha256(fingerprint.encode('utf-8')).hexdigest()[:24]


def _after_replay(vault_root, job, key, recipe, rec, ok, run_day) -> str:
    if recipe is not None:
        recipe['replays'] = int(recipe.get('replays') or 0) + 1
        recipe['last_replay'] = run_day.isoformat()
        clean = ok and not rec['recalled']
        recipe['fails'] = 0 if clean else int(recipe.get('fails') or 0) + 1
        if recipe['fails'] >= MAX_FAILS:
            forget(vault_root, job)
            return 'dropped'
        _save(vault_root, key, recipe)
    return 'recalled' if rec['recalled'] else 'replayed'


def _narrow(previous: list, current: list):
    """Intersect each date's explanations with today's; None as soon as one date has none left."""
    narrowed = []
    for before, now in zip(previous, current):
        surviving = [reason for reason in before if reason in now]
        if not surviving:
            return None
        narrowed.append(surviving)
    return narrowed


def finish(
    vault_root: str, job: str, *, ok: bool, task: str, mode: str, run_day: date | None = None
) -> str:
    """Close the recording of one run and report the outcome for logs and tests: "" | replayed |
    recalled | dropped | skipped | learned | confirmed | narrowed | reset."""
    key = base_job(job)
    rec = None
    if key:
        with _lock:
            rec = _live.pop(key, None)
    if not key or rec is None or not vault_root or not enabled():
        return ''
    run_day = run_day or rec.get('run_day') or today()
    fingerprint = task_sha(task, mode)
    recipe = load(vault_root, job)
    if rec['replayed']:
        return _after_replay(vault_root, job, key, recipe, rec, ok, run_day)
    if not ok or rec['bad'] or not rec['steps']:
        return ''
    if unmovable_period(rec['steps']):
        # Whatever older recipe this job had must not outlive what this run showed.
        forget(vault_root, job)
        return 'skipped'
    skel, dates = skeleton(rec['steps'])
    slots = [explain(found, run_day) for found in dates]
    day_text = run_day.isoformat()
    same_path = (
        recipe is not None
        and recipe.get('task_sha') == fingerprint
        and recipe.get('skeleton') == skel
        and len(recipe.get('slots') or []) == len(slots)
    )
    if same_path:
        if recipe.get('disabled'):
            # Same path, and its data is still too big to hand over.
            return ''
        if day_text in (recipe.get('days') or []):
            # A second run on the same day proves nothing new.
            return ''
        narrowed = _narrow(recipe['slots'], slots)
        if narrowed is None:
            # No explanation survived for some date: start the recipe over.
            recipe = None
        else:
            recipe['slots'] = narrowed
            recipe['days'] = (recipe.get('days') or [])[-9:] + [day_text]
            recipe['observations'] = int(recipe.get('observations') or 1) + 1
            if not rec.get('replay_failed'):
                recipe['fails'] = 0
            _save(vault_root, key, recipe)
            if recipe['observations'] == MIN_OBSERVATIONS:
                return 'confirmed'
            return 'narrowed'
    fresh = {
        'version': VERSION,
        'job': key,
        'task_sha': fingerprint,
        'mode': str(mode or ''),
        'skeleton': skel,
        'slots': slots,
        'days': [day_text],
        'observations': 1,
        'replays': 0,
        'fails': 0,
        'recorded_at': int(time.time()),
        'note': (
            'Read calls Naota repeats for this recurring job before the model starts. '
            'Delete this file to forget it.'
        ),
    }
    _save(vault_root, key, fresh)
    return 'reset' if recipe is not None else 'learned'


# ---- replaying --------------------------------------------------------------------------------


def _usable(recipe, task: str, mode: str) -> bool:
    if recipe.get('task_sha') != task_sha(task, mode):
        return False
    if int(recipe.get('observations') or 0) < MIN_OBSERVATIONS:
        return False
    return int(recipe.get('fails') or 0) < MAX_FAILS and not recipe.get('disabled')


def plan(recipe: dict | None, task: str, mode: str, run_day: date | None = None) -> list | None:
    """Concrete steps for `run_day`, or None when the recipe should not be used today."""
    if not recipe or not enabled() or not _usable(recipe, task, mode):
        return None
    day = run_day or today()
    dates = []
    for reasons in recipe.get('slots') or []:
        candidates = set(evaluate(reason, day) for reason in reasons)
        # Explanations that disagree today (or cannot be computed) mean: do not guess.
        if None in candidates or len(candidates) != 1:
            return None
        dates.append(next(iter(candidates)))
    try:
        steps = fill(recipe['skeleton'], dates)
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    if isinstance(steps, list) and steps:
        return steps
    return None


def _is_read(route: dict, tool: str, args: dict) -> bool:
    if tool == QUERY_TOOL:
        # naota_query vets its own source.
        return True
    try:
        import tool_result_tools

        return tool_result_tools.is_plain_read(route.get(tool) or {}, args)
    except Exception:  # noqa: BLE001 - unproven read, so it does not run
        return False


async def replay(steps: list, route: dict) -> tuple:
    """Run the steps through the guarded route. Returns ([(tool, args, result)], '') on success, or
    (None, reason): "failed" when a step is missing, is not a plain read, or errors; "too_big" when
    the results would not fit a prompt (not a failure, and retrying tomorrow will not help)."""
    import mcp_client
    import tool_result_shaper

    # The tool search may hide a recorded tool; naota_query's entry carries the full route list.
    full_route = (route.get(QUERY_TOOL) or {}).get('full_route') or route
    gathered = []
    produced_refs = {}
    total_chars = 0
    for index, step in enumerate(steps):
        tool = str(step.get('tool') or '')
        args_text = json.dumps(step.get('args') or {}, ensure_ascii=False)
        needed = [int(n) for n in re.findall(_REF_SLOT, args_text)]
        if any(n not in produced_refs for n in needed):
            return None, 'failed'
        args = json.loads(re.sub(_REF_SLOT, lambda m: produced_refs[int(m.group(1))], args_text))
        if tool not in full_route or not _is_read(full_route, tool, args):
            return None, 'failed'
        try:
            with tool_result_shaper.for_model():
                result = str(await mcp_client.call_route(full_route, tool, args))
        except Exception:  # noqa: BLE001
            return None, 'failed'
        if result.lstrip().startswith('ERROR:'):
            return None, 'failed'
        ref_match = _RESULT_REF.search(result[:600])
        if ref_match:
            produced_refs[index] = ref_match.group(0)
        total_chars += len(result)
        if len(result) > PREFETCH_STEP_CHARS or total_chars > PREFETCH_TOTAL_CHARS:
            # A result cut in half is never handed over.
            return None, 'too_big'
        gathered.append((tool, args, result))
    return gathered, ''


_PREFETCH_INTRO = (
    'DỮ LIỆU NAOTA ĐÃ LẤY SẴN ({day}): đây là các lệnh ĐỌC mà việc này đã tự gọi ở những lần '
    'chạy trước, Naota vừa chạy lại cho kỳ hiện tại. Dùng luôn, không cần tìm tool hay gọi lại. '
    'KIỂM TRA tham số (nhất là ngày) của từng lệnh có khớp việc được giao không; sai kỳ hoặc thiếu '
    'dữ liệu thì cứ gọi tool như bình thường. Mọi hành động ra ngoài (gửi, đăng, tạo) vẫn do bạn '
    'quyết định và tự làm.'
)


def prompt_block(results: list, run_day: date | None = None) -> str:
    """The prefetched data as the model reads it (in Vietnamese, matching the job prompt)."""
    day = (run_day or today()).isoformat()
    parts = ['', '', _PREFETCH_INTRO.format(day=day)]
    for number, (tool, args, result) in enumerate(results, start=1):
        parts.append(f'\n[{number}] {tool} {json.dumps(args, ensure_ascii=False)}\n{result}')
    return '\n'.join(parts)
