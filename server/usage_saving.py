"""Measured token savings, change marks, end-of-period forecast and the monthly budget.

Why savings are computed this way
---------------------------------
Comparing old-path turns against new-path turns only works while both paths still run,
which is a few hours right after the owner switches level. Once saving mode has been on for
a day there is nothing left to compare against, and the "saved so far" figure vanished from
the page exactly when the mode was doing its job.

The approach here needs no control group. A saving level only changes the FIXED cost of a
turn (rules, memory, skill list, tool descriptions); the question, the history and file
contents are the same at every level. So for each day:

    saved = (fixed cost at Off - fixed cost at the level that ran) x turns that day

Both fixed costs come from building the brain's real prompt (`main._uoc_tinh_tiet_kiem`)
and the turn counts come from the usage log, so the figure works for any period and adds up
across periods. It is a counterfactual ("Off would have cost this much more"), not a bill,
and the page words it that way.

Change marks
------------
A level can change in the middle of a period, so the current level cannot be applied to the
whole range. `usage-marks.jsonl` records every level, model and budget change; that lets us
recover which level ran on each day, and the same records are drawn as markers on the daily
chart."""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta

import localefmt
from config import STATE_DIR


def _local_zone():
    """Time zone used to cut days for statistics.

    Read from settings on every call so a change on the Settings page applies without a
    restart. Records already written keep their stored day string; only new records follow
    the new zone. The one-off seam this leaves at the switch is accepted, rewriting history
    to hide it would be worse."""
    return localefmt.tz()


MARKS_PATH = STATE_DIR / 'usage-marks.jsonl'
_WRITE_LOCK = threading.Lock()

# Only the newest marks are read back. One mark is roughly 120 bytes, and a few thousand
# covers years of level changes without rereading an ever-growing file for every chart.
_MARKS_KEPT = 2000

MARK_KINDS = ('muc', 'model', 'ngan_sach')

_DEFAULT_LEVEL = 'off'


def _clip(value, limit: int) -> str:
    return str(value or '')[:limit]


def ghi_moc(
    kind: str, to_value: str, from_value: str = '', label: str = '', now: datetime = None
) -> dict:
    """Append one change mark and return it. Never raises: the mark is a side log and must
    not break the action that produced it.

    `kind` is 'muc' (saving level), 'model' (brain switch) or 'ngan_sach' (budget cap).
    `from_value` / `to_value` are the values before and after; `label` is the chart caption."""
    moment = now or datetime.now(_local_zone())
    mark = {
        'ts': int(moment.timestamp()),
        'day': moment.astimezone(_local_zone()).strftime('%Y-%m-%d'),
        'loai': _clip(kind, 20),
        'tu': _clip(from_value, 80),
        'den': _clip(to_value, 80),
        'nhan': _clip(label, 120),
    }
    line = json.dumps(mark, ensure_ascii=False) + '\n'
    try:
        with _WRITE_LOCK, open(MARKS_PATH, 'a', encoding='utf-8') as handle:
            handle.write(line)
    except Exception:  # noqa: BLE001 - side log only
        pass
    return mark


def _read_mark_lines() -> list:
    if not MARKS_PATH.exists():
        return []
    with open(MARKS_PATH, encoding='utf-8', errors='replace') as handle:
        return handle.readlines()


def _parse_mark(raw: str):
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001 - a corrupt line is skipped, the rest still counts
        return None


def doc_moc(start_day: str = '', end_day: str = '', kind: str = '') -> list:
    """Marks whose day falls within [start_day, end_day] (ISO dates, empty = open ended),
    optionally of one kind, oldest first."""
    try:
        lines = _read_mark_lines()
    except OSError:
        return []

    def wanted(mark) -> bool:
        day = str(mark.get('day') or '')
        if not day or (start_day and day < start_day) or (end_day and day > end_day):
            return False
        return not kind or mark.get('loai') == kind

    parsed = (_parse_mark(raw) for raw in lines[-_MARKS_KEPT:])
    picked = [mark for mark in parsed if mark is not None and wanted(mark)]
    picked.sort(key=lambda mark: mark.get('ts') or 0)
    return picked


def muc_theo_ngay(days: list, current_level: str) -> dict:
    """Map each day to the saving level that ran on it, rebuilt from the mark log.

    Walk from today backwards: the current level holds back to the latest level change, and
    before that change the level is the change's `tu` value, and so on further back. With no
    marks at all every day gets the current level; `tiet_kiem` reports that assumption via
    `suy_doan` so the page can say so."""
    ordered = sorted({str(day) for day in (days or []) if day})
    if not ordered:
        return {}
    pending = [mark for mark in doc_moc(kind='muc') if mark.get('day')]
    level = str(current_level or _DEFAULT_LEVEL)
    levels = {}
    for day in reversed(ordered):
        # Undo every change made after this day, newest first.
        while pending and str(pending[-1]['day']) > day:
            level = str(pending.pop().get('tu') or level)
        levels[day] = level
    return levels


def empty_saving(base_cost: int = 0, turns: int = 0) -> dict:
    """Savings block for when nothing can be measured. Every key is present so the page
    never has to guard against missing fields."""
    return {
        'token': 0,
        'so_luot': turns,
        'moi_luot': 0,
        'phi_goc': base_cost,
        'phi_dang_chay': base_cost,
        'muc_chinh': '',
        'phan_tram': 0,
        'theo_ngay': [],
        'suy_doan': False,
        'du_du_lieu': False,
        'khong_do_duoc': False,
        'tien': {'usd': 0.0, 'gia_1m_usd': 0.0},
    }


def _positive_costs(costs: dict) -> dict:
    cleaned = {}
    for level, value in (costs or {}).items():
        amount = int(value or 0)
        if amount > 0:
            cleaned[level] = amount
    return cleaned


def tiet_kiem(
    daily_turns: list, level_costs: dict, current_level: str, gia_1m_usd: float = 3.0
) -> dict:
    """Tokens avoided over the period, measured against running at Off.

    `daily_turns` is `[{day, turns}]` (the `timeseries` of `usage_index.summary()`);
    `level_costs` maps a level id to its fixed tokens per turn (`main._uoc_tinh_tiet_kiem`).
    The result reads as a sentence: how many turns, how much cheaper each one is, the total
    avoided and roughly what that is worth."""
    costs = _positive_costs(level_costs)
    base = costs.get('off') or 0
    rows = [row or {} for row in (daily_turns or [])]
    level_by_day = muc_theo_ngay([str(row.get('day') or '') for row in rows], current_level)
    has_marks = bool(doc_moc(kind='muc'))

    saved_total = 0
    turns_total = 0
    breakdown = []
    turns_by_level = {}
    for row in rows:
        day = str(row.get('day') or '')
        turns = int(row.get('turns') or 0)
        if not day or turns <= 0:
            continue
        level = level_by_day.get(day, current_level)
        saved = max(0, base - costs.get(level, base)) * turns
        saved_total += saved
        turns_total += turns
        turns_by_level[level] = turns_by_level.get(level, 0) + turns
        breakdown.append({'day': day, 'muc': level, 'turns': turns, 'token': saved})

    running = str(current_level or _DEFAULT_LEVEL)
    # Two different questions: `muc_chinh` describes the period (the level with the most
    # turns), while `moi_luot` and `phan_tram` describe the level running now. Someone who
    # turned saving on yesterday spent most of the period at Off, yet asks how much cheaper a
    # turn is from now on.
    if turns_by_level:
        main_level = max(turns_by_level, key=lambda level: turns_by_level[level])
    else:
        main_level = running
    # A hand-tuned "custom" setup has no known fixed cost. Reporting zero savings as real data
    # would tell the owner the mode is worthless, so flag it as unmeasurable instead.
    if running not in costs:
        return {**empty_saving(base, turns_total), 'muc_chinh': main_level, 'khong_do_duoc': True}

    running_cost = costs.get(running, base)
    price = float(gia_1m_usd or 0)
    return {
        'token': saved_total,
        'so_luot': turns_total,
        'moi_luot': max(0, base - running_cost),
        'phi_goc': base,
        'phi_dang_chay': running_cost,
        'muc_chinh': main_level,
        'phan_tram': round((1 - running_cost / base) * 100) if base else 0,
        'theo_ngay': breakdown,
        # Without any mark the whole period is assumed to have run one level; say so.
        'suy_doan': not has_marks,
        'du_du_lieu': bool(base and turns_total),
        'khong_do_duoc': False,
        # USD only: model prices are quoted in USD, a hard-coded exchange rate adds error
        # without adding information.
        'tien': {'usd': round(saved_total / 1_000_000.0 * price, 4), 'gia_1m_usd': price},
    }


# ---------------------------------------------------------------------------
# End-of-period forecast
# ---------------------------------------------------------------------------

_OPEN_PERIODS = ('today', 'this_week', 'this_month', 'this_year', 'last_3_months')


def _period_end(period: str, start: date):
    if period == 'this_month':
        first_of_next = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        return first_of_next - timedelta(days=1)
    if period == 'this_week':
        return start + timedelta(days=6)
    if period == 'this_year':
        return date(start.year, 12, 31)
    return None


def du_bao(
    tokens: int,
    cost_est: float,
    start_iso: str,
    end_iso: str,
    period: str = 'this_month',
    today: date = None,
) -> dict:
    """Project current usage to the end of a running month, week or year at the same pace.

    A closed period gets no forecast: its figures are final and a projected number would
    only suggest it is still open."""
    if period not in _OPEN_PERIODS:
        return {'co': False}
    try:
        start = date.fromisoformat(start_iso)
        end = date.fromisoformat(end_iso)
    except (TypeError, ValueError):
        return {'co': False}
    reference_day = today or datetime.now(_local_zone()).date()
    elapsed = (end - start).days + 1
    last_day = _period_end(period, start)
    if last_day is None:
        return {'co': False}
    full_length = (last_day - start).days + 1
    if elapsed <= 0 or full_length <= elapsed:
        return {'co': False}
    factor = full_length / elapsed
    return {
        'co': True,
        'tokens': round(int(tokens or 0) * factor),
        'cost': round(float(cost_est or 0) * factor, 2),
        'het_ngay': last_day.isoformat(),
        'con_ngay': max(0, (last_day - reference_day).days),
        'da_qua_ngay': elapsed,
        'ca_ky_ngay': full_length,
    }


# ---------------------------------------------------------------------------
# Monthly budget in real money
# ---------------------------------------------------------------------------

WARN_RATIO = 0.8  # the amber light comes on at 80% of the cap


def _budget_level(ratio: float) -> str:
    if ratio >= 1.0:
        return 'het'
    if ratio >= WARN_RATIO:
        return 'sap_het'
    return 'ok'


def ngan_sach(spent_usd: float, cap_usd: float, forecast_usd: float = 0.0) -> dict:
    """Monthly budget state: {co, tran, da_tieu, con, ty_le, muc_do, du_bao_vuot, du_bao}.

    `muc_do` is 'ok', 'sap_het' (80% or more) or 'het' (100% or more). The page colours by
    it and `main` decides whether to remind from it, so the threshold lives only here."""
    cap = max(0.0, float(cap_usd or 0))
    spent = max(0.0, float(spent_usd or 0))
    if cap <= 0:
        return {'co': False, 'da_tieu': round(spent, 2)}
    ratio = spent / cap
    return {
        'co': True,
        'tran': round(cap, 2),
        'da_tieu': round(spent, 2),
        'con': round(max(0.0, cap - spent), 2),
        'ty_le': round(ratio, 4),
        'muc_do': _budget_level(ratio),
        'du_bao_vuot': bool(forecast_usd and float(forecast_usd) > cap),
        'du_bao': round(float(forecast_usd or 0), 2),
    }


# The spending brake lives in process memory. A background loop recomputes it every ten
# minutes and `aux_engine.read_spec()` only reads this dict, so the hot path pays nothing.
# It is deliberately not saved to settings.json: the brake follows from the numbers, it is not
# an owner choice. Persisting it would keep a stale (or wrongly computed) brake across a
# restart; starting released lets the first tick, about 30 seconds in, set it correctly.
_BRAKE = {'bat': False, 'ly_do': '', 'ts': 0}


def dat_phanh(engaged: bool, reason: str = '') -> None:
    _BRAKE.update(
        bat=bool(engaged),
        ly_do=str(reason or ''),
        ts=int(datetime.now(_local_zone()).timestamp()),
    )


def dang_phanh() -> dict:
    """Snapshot of the brake ({'bat', 'ly_do', 'ts'}); background work reads it to know
    whether to avoid paid calls."""
    return {'bat': bool(_BRAKE['bat']), 'ly_do': _BRAKE['ly_do'], 'ts': _BRAKE['ts']}


def da_nhac_chua(key: str, now: datetime = None) -> bool:
    """True when the budget reminder `key` was already sent this calendar month.

    Sent reminders are stored as 'ngan_sach' marks in the same log, so no extra state file
    is needed."""
    month = (now or datetime.now(_local_zone())).strftime('%Y-%m')
    return any(
        str(mark.get('den') or '') == key and str(mark.get('day') or '').startswith(month)
        for mark in doc_moc(kind='ngan_sach')
    )
