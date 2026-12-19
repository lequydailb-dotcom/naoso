"""Standard five-field cron for Naota, with no third-party dependency.

The project keeps its requirements small (no croniter), so this module parses
"minute hour day-of-month month day-of-week" itself and finds the next run after a given
moment. reminders.py uses it for recurring jobs: after each run, `cron_next` gives the new
due_at.

Each field accepts `*`, `*/n`, `a`, `a-b`, `a-b/n` and comma lists of those. Month names
(jan..dec) and weekday names (sun..sat) work too; weekday 0 and 7 are both Sunday. Macros:
@hourly @daily @midnight @weekly @monthly @yearly @annually. Like Vixie cron, when both the
day of month and the weekday are restricted, a day matches if EITHER one does.

Times follow the timezone given by the caller. Naota uses Vietnam time, a fixed UTC+7 with no
daylight saving, so plain datetime arithmetic is safe.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo

import lang_registry  # weekday names per language


def _message(vi: str, en: str) -> str:
    """A cron error as shown on screen (reminder form), in the interface language."""
    import localefmt

    return localefmt.chu(vi, en)


def _numbered(names: str, first: int) -> dict:
    return {name: first + offset for offset, name in enumerate(names.split())}


_MONTH_NAMES = _numbered('jan feb mar apr may jun jul aug sep oct nov dec', 1)
_WEEKDAY_NAMES = _numbered('sun mon tue wed thu fri sat', 0)

_DAILY = '0 0 * * *'
_YEARLY = '0 0 1 1 *'
_SHORTHANDS = {
    '@hourly': '0 * * * *',
    '@daily': _DAILY,
    '@midnight': _DAILY,
    '@weekly': '0 0 * * 0',
    '@monthly': '0 0 1 * *',
    '@yearly': _YEARLY,
    '@annually': _YEARLY,
}

# A cron with no run within this many years counts as impossible.
_HORIZON_YEARS = 5


def _token_value(token: str, names: dict) -> int:
    token = token.strip().lower()
    if token in names:
        return names[token]
    if not token.isdigit():
        raise ValueError(
            _message(f'giá trị cron không hiểu: {token}', f'unrecognized cron value: {token}')
        )
    return int(token)


def _split_step(part: str) -> tuple:
    """("a-b", n) from "a-b/n"; a missing base means "*", no slash means step 1."""
    if '/' not in part:
        return part, 1
    base, _, step_text = part.partition('/')
    if not step_text.isdigit() or int(step_text) < 1:
        raise ValueError(_message(f'bước cron không hợp lệ: {part}', f'invalid cron step: {part}'))
    return base.strip() or '*', int(step_text)


def _parse_part(part: str, low: int, high: int, names: dict) -> tuple:
    """One comma-separated piece of a field: (set of values, covers-everything flag).
    Cron fields never hold negative numbers, so "-" always means a range."""
    part = part.strip().lower()
    if not part:
        raise ValueError(_message('trường cron rỗng', 'empty cron field'))
    body, step = _split_step(part)
    whole = False
    if body == '*':
        first, last = low, high
        whole = step == 1
    elif '-' in body:
        left, _, right = body.partition('-')
        first, last = _token_value(left, names), _token_value(right, names)
    else:
        first = _token_value(body, names)
        # "n/step" runs from n up to the top of the field.
        last = first if step == 1 else high
    if first > last:
        raise ValueError(_message(f'khoảng cron ngược: {body}', f'reversed cron range: {body}'))
    values = set(v for v in range(first, last + 1, step) if low <= v <= high)
    if not values:
        raise ValueError(
            _message(
                f'trường cron không có giá trị hợp lệ: {body}',
                f'cron field has no valid value: {body}',
            )
        )
    return values, whole


def _parse_spec(spec: str, low: int, high: int, names: dict) -> tuple:
    """A whole field, possibly several pieces. The flag is True when any piece is a bare '*'."""
    merged = set()
    whole = False
    for piece in (spec.strip().lower() or '*').split(','):
        values, piece_whole = _parse_part(piece, low, high, names)
        merged.update(values)
        whole = whole or piece_whole
    return merged, whole


def _next_month_start(moment: datetime) -> datetime:
    rollover = moment.month == 12
    return moment.replace(
        year=moment.year + 1 if rollover else moment.year,
        month=1 if rollover else moment.month + 1,
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )


class CronExpr:
    __slots__ = ('minutes', 'hours', 'doms', 'months', 'dows', 'dom_star', 'dow_star', 'raw')

    def __init__(self, expr: str):
        self.raw = expr.strip()
        text = self.raw.lower()
        fields = _SHORTHANDS.get(text, text).split()
        if len(fields) != 5:
            raise ValueError(
                _message(
                    'cron phải có 5 trường (phút giờ ngày tháng thứ) hoặc macro @daily...',
                    'cron needs 5 fields (minute hour day month weekday) or a macro like @daily...',
                )
            )
        minute_spec, hour_spec, dom_spec, month_spec, dow_spec = fields
        self.minutes = _parse_spec(minute_spec, 0, 59, {})[0]
        self.hours = _parse_spec(hour_spec, 0, 23, {})[0]
        self.doms, self.dom_star = _parse_spec(dom_spec, 1, 31, {})
        self.months = _parse_spec(month_spec, 1, 12, _MONTH_NAMES)[0]
        weekdays, self.dow_star = _parse_spec(dow_spec, 0, 7, _WEEKDAY_NAMES)
        # 7 is another name for Sunday.
        self.dows = {day % 7 for day in weekdays}

    def _day_ok(self, moment: datetime) -> bool:
        # Python counts Monday as 0; cron counts Sunday as 0.
        weekday_hit = (moment.weekday() + 1) % 7 in self.dows
        date_hit = moment.day in self.doms
        if self.dom_star:
            return True if self.dow_star else weekday_hit
        if self.dow_star:
            return date_hit
        # Both restricted: Vixie cron accepts either.
        return date_hit or weekday_hit

    def next_after(self, after: datetime) -> datetime:
        """The first match strictly later than `after` (which carries a tzinfo)."""
        moment = (after + timedelta(minutes=1)).replace(second=0, microsecond=0)
        last_year = after.year + _HORIZON_YEARS
        while moment.year <= last_year:
            if moment.month not in self.months:
                moment = _next_month_start(moment)
            elif not self._day_ok(moment):
                moment = (moment + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
            elif moment.hour not in self.hours:
                moment = (moment + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
            elif moment.minute not in self.minutes:
                moment = (moment + timedelta(minutes=1)).replace(second=0, microsecond=0)
            else:
                return moment
        raise ValueError(
            _message(
                f"cron '{self.raw}' không có lần chạy nào trong {_HORIZON_YEARS} năm tới",
                f"cron '{self.raw}' has no run in the next {_HORIZON_YEARS} years",
            )
        )


def validate_cron(expr: str) -> str:
    """Parse the expression and look for one run, so an impossible schedule is caught early.
    Returns the expression lower-cased; raises ValueError when it is wrong."""
    parsed = CronExpr(expr)
    parsed.next_after(datetime(2000, 1, 1, tzinfo=timezone.utc))
    return parsed.raw.lower()


def cron_next(expr: str, after_epoch: float, tz: tzinfo) -> float:
    """Epoch seconds of the next run after `after_epoch`, computed in timezone `tz`."""
    start = datetime.fromtimestamp(float(after_epoch), tz)
    return CronExpr(expr).next_after(start).timestamp()


# ---- Cron in plain words --------------------------------------------------------------------
# Only technical people read "0 7 * * *". A task card whose schedule cannot be read is as good
# as hidden, so every place that shows a cron also shows this sentence.
#
# Weekday names come from the language registry (it already has `weekdays` for the clock);
# only the connecting phrases are cron-specific and live here. Careful: cron counts Sunday as
# 0, while the registry's `weekdays` follows datetime.weekday() where 0 is MONDAY. Forgetting
# the shift would print every "each Monday" schedule as Sunday, silently.
_PHRASES = {
    'vi': {
        'daily': 'mỗi ngày',
        'weekly': '{d} hằng tuần',
        'monthly': 'ngày {d} hằng tháng',
        'in_months': ' trong tháng ',
        'every_minute': 'mỗi phút',
        'minutes_of_hours': 'mỗi phút trong giờ {h}',
        'every_n_minutes': 'mỗi {n} phút',
        'minute_of_hour': 'phút {m:02d} mỗi giờ',
        'every_n_hours': 'mỗi {n} giờ (phút {m:02d})',
    },
    'en': {
        'daily': 'every day',
        'weekly': 'every {d}',
        'monthly': 'day {d} of each month',
        'in_months': ' in month ',
        'every_minute': 'every minute',
        'minutes_of_hours': 'every minute during hour {h}',
        'every_n_minutes': 'every {n} minutes',
        'minute_of_hour': 'at minute {m:02d} of every hour',
        'every_n_hours': 'every {n} hours (at minute {m:02d})',
    },
}


def _phrases(lang: str) -> dict:
    default = lang_registry.MAC_DINH
    return _PHRASES.get(lang_registry.chuan_hoa(lang) or default, _PHRASES[default])


def _weekday_name(cron_day: int, lang: str) -> str:
    """Name of a CRON weekday (0 is Sunday); see the shift warning above."""
    names = lang_registry.get(lang).weekdays
    if names and len(names) == 7:
        return names[(cron_day + 6) % 7]
    return str(cron_day)


def _even_step(values: set, low: int, high: int):
    """The step n when `values` is exactly low, low+n, low+2n... up to the end of the range;
    otherwise None."""
    ordered = sorted(values)
    if len(ordered) < 2 or ordered[0] != low:
        return None
    gap = ordered[1] - ordered[0]
    gaps = {after - before for before, after in zip(ordered, ordered[1:])}
    # A gap of 1 is not a step, and room left for one more value means the series stops early.
    if gap < 2 or gaps != {gap} or ordered[-1] + gap <= high:
        return None
    return gap


def _joined(numbers) -> str:
    return ', '.join(str(n) for n in sorted(numbers))


def _clock_times(hours, minutes) -> str:
    return ', '.join(f'{h}:{m:02d}' for h in sorted(hours) for m in sorted(minutes))


def _day_scope(parsed: CronExpr, words: dict, lang: str):
    """Which days the cron runs on, in words; None when both day fields are restricted (the
    either-or rule is too easy to misdescribe)."""
    if parsed.dom_star:
        if parsed.dow_star:
            scope = words['daily']
        else:
            day_names = ', '.join(_weekday_name(d, lang) for d in sorted(parsed.dows))
            scope = words['weekly'].format(d=day_names)
    elif parsed.dow_star:
        scope = words['monthly'].format(d=_joined(parsed.doms))
    else:
        return None
    if len(parsed.months) < 12:
        scope += words['in_months'] + _joined(parsed.months)
    return scope


def describe_cron(expr: str, lang: str = '') -> str:
    """A cron as a short sentence ("7:00 mỗi ngày", "mỗi 30 phút", "9:00 thứ hai hằng tuần").
    Shapes too odd to phrase come back as the raw expression: better raw than a wrong time.
    Never raises: this is display text, and validate_cron already rejected bad input.

    A language with no cron phrases falls back to Vietnamese, not to the raw expression: a
    sentence in the wrong language still tells the time, "0 7 * * *" does not."""
    words = _phrases(lang)
    try:
        parsed = CronExpr(expr)
    except Exception:
        return str(expr or '').strip()
    scope = _day_scope(parsed, words, lang)
    if scope is None:
        return parsed.raw
    all_hours = len(parsed.hours) == 24
    if len(parsed.minutes) == 60:
        if all_hours:
            return words['every_minute']
        return words['minutes_of_hours'].format(h=_joined(parsed.hours))
    minute_step = _even_step(parsed.minutes, 0, 59)
    if all_hours and minute_step:
        return words['every_n_minutes'].format(n=minute_step)
    if len(parsed.minutes) == 1:
        (minute,) = parsed.minutes
        if all_hours:
            return words['minute_of_hour'].format(m=minute)
        hour_step = _even_step(parsed.hours, 0, 23)
        if hour_step:
            return words['every_n_hours'].format(n=hour_step, m=minute)
        return f'{_clock_times(parsed.hours, parsed.minutes)} {scope}'
    if len(parsed.hours) == 1:
        return f'{_clock_times(parsed.hours, parsed.minutes)} {scope}'
    return parsed.raw
