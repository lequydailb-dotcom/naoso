"""Numbers behind both tabs of the Tasks page (the owner signed off on the layout).

    GET  /tasks/stats?brain&from=YYYY-MM-DD&to=YYYY-MM-DD   both ends included, local time zone
    POST /tasks/stats/minutes {brain, minutes: {kind: n}}    minutes the owner would need for each kind of job

No single store remembers everything Naota did, so the work is gathered from three sources:
  - Kanban jobs, from the Kanban store's `task_events` rows ("completed", "blocked",
    "retry_scheduled"). Those rows outlive the auto-archive of finished jobs.
  - Loops, from the markdown run log <brain>/Naota/loop-log/YYYY-MM-DD.md, whose headers hold the
    local time.
  - Reminders and page watches, from work_log.py (one line per finished run). Reminders that ran
    before work_log existed only show their latest run (`fired_at`).
The owner's own side comes from my_tasks: done_at, done_dates, and appointments already over.

The time handed back is an estimate. Every finished job is worth the minutes the owner says that
kind of job would cost them (MINUTES, editable on the page). Money is left out on purpose: the
owner wanted time only.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Body, Query

import my_tasks as my_tasks_mod
import work_log

MINUTES = {'kanban': 20, 'reminder': 10, 'notify': 2, 'loop': 5, 'watch': 3}
KINDS = tuple(MINUTES)
OWNER_KINDS = ('needs_input', 'capability', 'acceptance_failed')
MAX_DAYS = 400
_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_LOOP_HEAD = re.compile(r'^## \[(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2})\] (.+?) · loop', re.M)
_DAY_S = 86400
_MINUTES_CAP = 600
# The shared part of both Kanban queries: one brain's events in a time span, Team lane left out.
_BRAIN_EVENTS_SQL = (
    'FROM task_events e JOIN tasks t ON t.id = e.task_id '
    "WHERE t.brain_root = ? AND COALESCE(t.lane, '') <> 'team' "
    'AND e.created_at >= ? AND e.created_at < ? '
)
# Prefix a bot_jobs map key uses for each kind of event.
_BOT_JOB_PREFIX = {'kanban': 'k:', 'reminder': 'r:', 'notify': 'r:', 'loop': 'l:'}


@dataclass
class TaskStatsDeps:
    brain_root: Callable[[str], str]
    # The MyTasks feature, then the Kanban TaskStore.
    my_tasks: Callable[[], Any]
    task_store: Optional[Callable[[], Any]] = None
    tz: Optional[Callable[[], Any]] = None
    # Per brain: {agent slug: display name}, and the bot_jobs.job_map of chatbot-made jobs.
    agent_names: Optional[Callable[[str], dict]] = None
    bot_jobs: Optional[Callable[[str], dict]] = None


# Small time and shape helpers ------------------------------------------------------------------


def _parse_day(iso: str) -> date:
    return date.fromisoformat(iso)


def _ts(day: date, tz) -> float:
    # tzinfo=None makes a naive datetime, which timestamp() reads as the machine's local time.
    return datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()


def _local_time(stamp: float, tz) -> datetime:
    return datetime.fromtimestamp(stamp, tz)


def _iso_of(ts: float, tz) -> str:
    return _local_time(ts, tz).date().isoformat()


def _agent_slug(key: str) -> str:
    # Assignment keys look like "agent:<agent_key>:<slug>:<nonce>" (agent_jobs.assign_key).
    pieces = str(key or '').split(':')
    return pieces[2] if len(pieces) >= 3 and pieces[0] == 'agent' else ''


def _work_item(ts, kind, status, title, ref, seconds=0.0, agent='', agent_name='') -> dict:
    """One thing Naota did, in the shape every source below returns."""
    return dict(
        ts=ts,
        kind=kind,
        status=status,
        seconds=seconds,
        agent=agent,
        agent_name=agent_name,
        title=title,
        ref=ref,
    )


def _json_or_empty(raw) -> dict:
    # Damaged metadata reads as none.
    with contextlib.suppress(Exception):
        return json.loads(raw or '{}')
    return {}


def _report_unreadable(what: str, exc: Exception) -> None:
    print(f'[task-stats] {what} unreadable: {type(exc).__name__}: {exc}')


# What Naota did --------------------------------------------------------------------------------


def _blocked_status(row, meta: dict, ts: float) -> str:
    # A question for the owner adds a fresh entry to metadata.qa; a permission stop keeps its kind.
    questions = [q for q in (meta.get('qa') or []) if isinstance(q, dict)]
    just_asked = bool(questions) and abs(float(questions[-1].get('asked_at') or 0) - ts) < 5
    waits_on_owner = row['status'] == 'blocked' and row['block_kind'] in OWNER_KINDS
    return 'ask' if just_asked or waits_on_owner else 'fail'


_PLAIN_STATUS = {'completed': 'ok', 'retry_scheduled': 'retry'}


def _kanban_item(row) -> dict:
    meta = _json_or_empty(row['metadata_json'])
    ts = float(row['created_at'])
    status = _PLAIN_STATUS.get(row['event_type']) or _blocked_status(row, meta, ts)
    agent = meta.get('agent') if isinstance(meta.get('agent'), dict) else {}
    return _work_item(
        ts,
        'kanban',
        status,
        row['title'] or '',
        row['id'],
        seconds=float(meta.get('run_seconds') or 0),
        agent=agent.get('slug') or _agent_slug(row['idempotency_key']),
        agent_name=agent.get('name') or '',
    )


def _read_events(store, query: str, params: tuple, many: bool):
    """Rows of one Kanban query (all, or the first), or None when there is no readable store."""
    if store is None:
        return None
    try:
        with store._lock:
            cursor = store._db.execute(query, params)
            return cursor.fetchall() if many else cursor.fetchone()
    except Exception as exc:  # noqa: BLE001 - an unreadable store shows no jobs
        _report_unreadable('kanban events', exc)
        return None


def kanban_events(store, root: str, since: float, until: float) -> list:
    """Kanban jobs of one brain that finished, stopped or queued their own retry between two times."""
    query = (
        'SELECT t.id, t.title, t.idempotency_key, t.status, t.block_kind, e.event_type, '
        'e.metadata_json, e.created_at '
        + _BRAIN_EVENTS_SQL
        + "AND e.event_type IN ('completed', 'blocked', 'retry_scheduled')"
    )
    rows = _read_events(store, query, (root, since, until), many=True)
    return [_kanban_item(row) for row in rows or ()]


def kanban_done_count(store, root: str, since: float, until: float) -> int:
    """Finished Kanban jobs of one brain between two times, counted by the store itself.

    Equals the number of `ok` items `kanban_events` would return for the same span. The eight weekly
    bars only need that count, and before this every event of the twelve weeks ahead of the chosen
    range was fetched, titled and parsed just to be counted.
    """
    if store is None or until <= since:
        return 0
    query = 'SELECT COUNT(*) ' + _BRAIN_EVENTS_SQL + "AND e.event_type = 'completed'"
    found = _read_events(store, query, (root, since, until), many=False)
    return int(found[0] or 0) if found else 0


def _loop_items_in(text: str, since: float, until: float, tz):
    headers = list(_LOOP_HEAD.finditer(text))
    for index, header in enumerate(headers):
        stop = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        # Drop what is left of the header line itself; the body starts on the next line.
        _rest, newline, body = text[header.end() : stop].partition('\n')
        if not newline:
            body = ''
        year, month, day = map(int, header.group(1).split('-'))
        hour, minute = int(header.group(2)), int(header.group(3))
        ran_at = datetime(year, month, day, hour, minute, tzinfo=tz).timestamp()
        if since <= ran_at < until:
            broke = body.strip().startswith('Lỗi:') or 'auto-pause' in body
            name = header.group(4).strip()
            yield _work_item(ran_at, 'loop', 'fail' if broke else 'ok', name, name)


def loop_events(brain_root: str, since: float, until: float, tz) -> list:
    first_iso, last_iso = _iso_of(since, tz), _iso_of(until, tz)
    log_dir = Path(brain_root) / 'Naota' / 'loop-log'
    if not log_dir.is_dir():
        return []
    # Only the log files that exist are opened. saved_total asks from 1970, and probing every
    # calendar day meant about 20,700 exists() calls on each Tasks page refresh.
    found = []
    for log_file in sorted(log_dir.glob('????-??-??.md')):
        if first_iso <= log_file.stem <= last_iso:
            text = ''  # an unreadable day counts as empty
            with contextlib.suppress(Exception):
                text = log_file.read_text(encoding='utf-8')
            found.extend(_loop_items_in(text, since, until, tz))
    return found


def logged_events(brain_root: str, since: float, until: float) -> list:
    found = []
    for line in work_log.read(brain_root, since, until):
        silent = line.get('kind') == 'reminder' and line.get('mode') == 'notify'
        kind = 'notify' if silent else line.get('kind')
        if kind in KINDS and line.get('status') != 'stopped':
            found.append(
                _work_item(
                    float(line['ts']),
                    kind,
                    line.get('status') or 'ok',
                    line.get('title') or '',
                    line.get('ref') or '',
                    seconds=float(line.get('seconds') or 0),
                )
            )
    return found


def reminder_last_runs(brain_root: str, since: float, until: float, logged: set) -> list:
    """Latest run of reminders that fired before work_log existed, unless the log already holds it."""
    reminders_file = Path(brain_root) / 'Naota' / 'reminders.json'
    saved = {}  # no file, no old runs
    with contextlib.suppress(Exception):
        saved = json.loads(reminders_file.read_text(encoding='utf-8'))
    found = []
    for reminder in saved.get('reminders') or []:
        fired = float(reminder.get('fired_at') or 0)
        if since <= fired < until and (reminder.get('id'), int(fired)) not in logged:
            found.append(
                _work_item(
                    fired,
                    'notify' if reminder.get('mode') == 'notify' else 'reminder',
                    'fail' if reminder.get('error') else 'ok',
                    reminder.get('label') or reminder.get('text') or '',
                    reminder.get('id') or '',
                )
            )
    return found


# What the owner did ----------------------------------------------------------------------------


def _done_item(ts, kind, by, on_time, task_id) -> dict:
    return {'ts': ts, 'kind': kind, 'by': by, 'on_time': on_time, 'id': task_id}


def _appointment_days(task: dict, first: date, last: date) -> list:
    if not task.get('repeat'):
        return [task['date']] if task.get('date') else []
    anchor = task.get('date') or first.isoformat()
    days, current = [], first
    while current <= last and len(days) < 400:
        if my_tasks_mod.occurs_on(task['repeat'], anchor, current.isoformat()):
            days.append(current.isoformat())
        current += timedelta(days=1)
    return days


def _finished_appointments(task, since, until, tz, now, first, last):
    # An appointment needs no tick: each occurrence in the window counts once it has ended.
    for iso in _appointment_days(task, first, last):
        hours, minutes = (task.get('end') or task['time']).split(':')[:2]
        ended = _ts(_parse_day(iso), tz) + int(hours) * 3600 + int(minutes) * 60
        if since <= ended < until and ended <= now:
            yield _done_item(ended, 'appt', 'me', None, task.get('id'))


def _repeat_ticks(task, since, until, tz):
    habit = task.get('habit')
    kind = 'habit' if habit and not habit.get('off') else 'task'
    for iso, tick in (task.get('done_dates') or {}).items():
        detail = tick if isinstance(tick, dict) else {}
        ticked_at = float(detail.get('at') or 0) or _ts(_parse_day(iso), tz) + 12 * 3600
        if since <= ticked_at < until:
            # "On time" only means something for one-off tasks with a day; a repeat tick is on its day.
            yield _done_item(ticked_at, kind, detail.get('by', 'me'), None, task.get('id'))


def mine_events(store: dict, since: float, until: float, tz, now: float) -> list:
    """{ts, kind: task|habit|appt, by, on_time} for everything the owner finished between two times."""
    first, last = _local_time(since, tz).date(), _local_time(max(since, until - 1), tz).date()
    found = []
    for task in store.get('tasks', []):
        if task.get('kind') == 'appt':
            if task.get('time'):
                found.extend(_finished_appointments(task, since, until, tz, now, first, last))
        elif task.get('repeat'):
            found.extend(_repeat_ticks(task, since, until, tz))
        elif task.get('status') == 'done' and since <= float(task.get('done_at') or 0) < until:
            finished = float(task['done_at'])
            due = task.get('date')
            on_time = finished < _ts(_parse_day(due) + timedelta(days=1), tz) if due else None
            found.append(
                _done_item(finished, 'task', task.get('done_by') or 'me', on_time, task.get('id'))
            )
    return found


# Pieces of the answer --------------------------------------------------------------------------


def _between(events: list, low: float, high: float) -> list:
    return [e for e in events if low <= e['ts'] < high]


def _between_times(stamps: list, low: float, high: float) -> list:
    return [x for x in stamps if low <= x < high]


def _succeeded(events: list) -> list:
    return [e for e in events if e['status'] == 'ok']


def _minutes_won(events: list, minutes: dict) -> int:
    return sum(minutes.get(e['kind'], 0) for e in _succeeded(events))


def _on_time_rate(events: list):
    judged = [item['on_time'] for item in events if item.get('on_time') is not None]
    return round(100 * sum(1 for kept in judged if kept) / len(judged)) if judged else None


def _share(mine: int, naota: int) -> int:
    return round(100 * naota / (mine + naota)) if mine + naota else 0


def _owner_charts(mine: list, mine_all: list, heat_from: float, end: float, tz) -> dict:
    by_day, heat = {}, {}
    gold, hours = [0] * 24, [0] * 24
    for item in mine:
        counts = by_day.setdefault(_iso_of(item['ts'], tz), {'task': 0, 'habit': 0, 'appt': 0})
        counts[item['kind']] += 1
        hours[_local_time(item['ts'], tz).hour] += item['kind'] != 'appt'
    golden_from = end - 28 * _DAY_S
    for item in mine_all:
        if item['ts'] >= heat_from:
            heat_key = _iso_of(item['ts'], tz)
            heat[heat_key] = heat.get(heat_key, 0) + 1
        if item['ts'] >= golden_from:
            gold[_local_time(item['ts'], tz).hour] += item['kind'] != 'appt'
    return {'by_day': by_day, 'heat': heat, 'gold': gold, 'hours': hours}


def _agent_rows(events: list, names: dict, minutes: dict) -> list:
    rows = {}
    for item in (x for x in events if x['status'] in ('ok', 'fail', 'ask')):
        owner = item.get('agent') or 'core'
        if owner not in rows:
            label = (item.get('agent_name') or names.get(owner, '')) if owner != 'core' else ''
            rows[owner] = dict(key=owner, name=label, n=0, ok=0, fail=0, minutes=0)
        row = rows[owner]
        succeeded = item['status'] == 'ok'
        row['n'] += succeeded
        row['ok'] += succeeded
        row['minutes'] += minutes.get(item['kind'], 0) if succeeded else 0
        row['fail'] += item['status'] == 'fail'
    return sorted(rows.values(), key=lambda row: -row['n'])


def _habit_row(task: dict, last: date, today: str) -> dict:
    habit = task.get('habit') or {}
    anchor = task.get('date') or habit.get('start') or today
    counted_from = habit.get('start') or anchor
    ticked = task.get('done_dates') or {}
    scheduled = done = 0
    for back in range(29, -1, -1):
        iso = (last - timedelta(days=back)).isoformat()
        due = counted_from <= iso <= today and my_tasks_mod.occurs_on(task['repeat'], anchor, iso)
        # A day that is ticked always counts; an unticked day only once it is over.
        if due and (iso in ticked or iso < today):
            scheduled += 1
            done += iso in ticked
    state = my_tasks_mod.habit_state(task, today)
    return {
        'id': task['id'],
        'title': task.get('title') or '',
        'rate': round(100 * done / scheduled) if scheduled else None,
        'done': done,
        'sched': scheduled,
        'cur': state['cur'],
        'frozen': state['frozen'],
    }


def _project_rows(store: dict) -> list:
    tasks = store.get('tasks', [])
    rows = []
    for project in store.get('projects', []):
        members = [
            x
            for x in tasks
            if project.get('id') in my_tasks_mod.task_tags(x)
            and not x.get('repeat')
            and x.get('kind') != 'appt'
            and x.get('status') != 'cancelled'
        ]
        if members:
            rows.append(
                dict(
                    id=project['id'],
                    name=project.get('name') or '',
                    color=project.get('color') or '',
                    done=sum(1 for x in members if x.get('status') == 'done'),
                    total=len(members),
                )
            )
    return rows


def _handover_ideas(tasks: list, delayed: list, minutes: dict, now: float) -> list:
    """Jobs Naota could take over: ones the owner keeps moving, and repeat chores done by hand."""
    ideas = [
        dict(kind='moved', id=x['id'], title=x['title'], n=x['moves'], minutes=minutes['kanban'])
        for x in delayed[:2]
    ]
    month_ago = now - 30 * _DAY_S
    chores = [
        task
        for task in tasks
        if task.get('repeat') and not task.get('habit') and task.get('kind') != 'appt'
    ]
    for task in chores:
        by_hand = sum(
            1
            for tick in (task.get('done_dates') or {}).values()
            if isinstance(tick, dict)
            and tick.get('by', 'me') == 'me'
            and float(tick.get('at') or 0) >= month_ago
        )
        if by_hand >= 3:
            weekly = round(by_hand / 30 * 7 * minutes['reminder'])
            ideas.append(
                dict(
                    kind='repeat',
                    id=task['id'],
                    title=task.get('title') or '',
                    n=by_hand,
                    minutes=weekly,
                )
            )
    return ideas[:3]


# The feature -----------------------------------------------------------------------------------


class TaskStats:
    def __init__(self, deps: TaskStatsDeps):
        self.deps = deps
        self.router = APIRouter()
        self._add_routes(self.router)

    def _zone(self):
        zone_source = self.deps.tz
        return zone_source() if zone_source else None

    def _store(self):
        return self.deps.task_store() if self.deps.task_store else None

    def _root(self, brain: str) -> str:
        return str(Path(self.deps.brain_root(brain)).resolve())

    def ai_events(
        self,
        brain: str,
        since: float,
        until: float,
        kanban: bool = True,
        kanban_from: Optional[float] = None,
    ) -> list:
        """Everything Naota did between two times.

        `kanban=False` skips the Kanban jobs, for a caller that counts them another way
        (saved_total). `kanban_from` reads Kanban jobs only from that time on, for a caller that
        counts the earlier ones itself (the weekly bars of `compute`, via kanban_done_count).
        """
        root = self._root(brain)
        kanban_since = since if kanban_from is None else max(since, kanban_from)
        jobs = kanban_events(self._store(), root, kanban_since, until) if kanban else []
        loops = loop_events(root, since, until, self._zone())
        from_log = logged_events(root, since, until)
        known = {(x['ref'], int(x['ts'])) for x in from_log if x['kind'] in ('reminder', 'notify')}
        # A run can be logged a second or two after fired_at was saved: accept the same reminder
        # id within that slack.
        known |= {(ref, at + shift) for ref, at in list(known) for shift in (-2, -1, 1, 2)}
        return jobs + loops + from_log + reminder_last_runs(root, since, until, known)

    def _bot_owners(self, brain: str, events: list, names: dict) -> None:
        """Credit a job a chatbot made to that bot's assistant, or to the bot itself when the assistant
        is not in this brain, instead of Naota Core. Events that already have an assistant stay."""
        lookup, job_map = self.deps.bot_jobs, {}
        if lookup:
            with contextlib.suppress(Exception):  # no map, nothing moves
                job_map = lookup(brain) or {}
        bots = {bot['id']: bot for bot in job_map.get('bots') or []}
        made_by = job_map.get('jobs') or {}
        unowned = [x for x in events if not x.get('agent') and x['kind'] in _BOT_JOB_PREFIX]
        for item in unowned:
            bot = bots.get(made_by.get(_BOT_JOB_PREFIX[item['kind']] + str(item.get('ref') or '')))
            if bot:
                assistant = bot.get('agent')
                known_here = bool(assistant) and assistant in names
                item['agent'] = assistant if known_here else 'bot:' + bot['id']
                item['agent_name'] = names[assistant] if known_here else bot.get('name') or ''

    def minutes(self, brain: str) -> dict:
        chosen = dict(MINUTES)
        # Unreadable or partly invalid choices leave every default in place.
        with contextlib.suppress(Exception):
            prefs = self.deps.my_tasks().load(brain).get('prefs') or {}
            wanted = prefs.get('minutes') or {}
            chosen.update(
                {
                    k: int(v)
                    for k, v in wanted.items()
                    if k in MINUTES and 0 <= int(v) <= _MINUTES_CAP
                }
            )
        return chosen

    def _agent_names(self, brain: str) -> dict:
        lookup = self.deps.agent_names
        # Names are only labels: a failing lookup leaves them empty.
        with contextlib.suppress(Exception):
            return (lookup(brain) or {}) if lookup else {}
        return {}

    def _week_bars(self, brain, last, tz, ai_all, mine_all, prev_start, minutes) -> list:
        store, root = self._store(), self._root(brain)
        bars = []
        for week in range(8):
            low = _ts(last - timedelta(days=55 - 7 * week), tz)
            high = low + 7 * _DAY_S
            naota_week = _between(ai_all, low, high)
            # Kanban jobs of the part of this week before `prev_start` were not read one by one.
            counted_early = kanban_done_count(store, root, low, min(high, prev_start))
            bars.append(
                {
                    'from': _iso_of(low, tz),
                    'to': _iso_of(high - 1, tz),
                    'me': len(_between(mine_all, low, high)),
                    'ai': len(_succeeded(naota_week)) + counted_early,
                    'saved': _minutes_won(naota_week, minutes)
                    + minutes.get('kanban', 0) * counted_early,
                }
            )
        return bars

    def compute(self, brain: str, d_from: str, d_to: str, now: Optional[float] = None) -> dict:
        zone = self._zone()
        moment = float(now or time.time())
        first, last = sorted((_parse_day(d_from), _parse_day(d_to)))
        if (last - first).days > MAX_DAYS:
            first = last - timedelta(days=MAX_DAYS)
        start, end = _ts(first, zone), _ts(last + timedelta(days=1), zone)
        prev_start = start - (end - start)
        weeks_from = _ts(last - timedelta(days=55), zone)  # eight 7-day weeks ending on `to`
        heat_from = _ts(last - timedelta(days=83), zone)  # twelve weeks for the map
        earliest = min(prev_start, weeks_from, heat_from)
        minutes = self.minutes(brain)
        # Before `prev_start` only the weekly bars look at Naota's work, and they only count
        # finished jobs, so the Kanban part of those weeks is counted by the store instead.
        ai_all = self.ai_events(brain, earliest, end, kanban_from=prev_start)
        owner_store = self.deps.my_tasks().load(brain)
        mine_all = mine_events(owner_store, earliest, end, zone, moment)

        naota, naota_prev = _between(ai_all, start, end), _between(ai_all, prev_start, start)
        mine, mine_prev = _between(mine_all, start, end), _between(mine_all, prev_start, start)
        naota_ok = _succeeded(naota)
        charts = _owner_charts(mine, mine_all, heat_from, end, zone)
        naota_hours = [0] * 24
        for item in naota_ok:
            naota_hours[_local_time(item['ts'], zone).hour] += 1
        night = sum(naota_hours[:7]) + sum(naota_hours[22:])  # 22:00 to 07:00

        by_kind = {kind: {'n': 0, 'minutes': 0} for kind in KINDS}
        for item in naota_ok:
            tally = by_kind[item['kind']]
            tally['n'] += 1
            tally['minutes'] += minutes.get(item['kind'], 0)
        names = self._agent_names(brain)
        self._bot_owners(brain, naota, names)
        reliability = {
            s: sum(1 for e in naota if e['status'] == s) for s in ('ok', 'retry', 'ask', 'fail')
        }
        durations = [e['seconds'] for e in naota_ok if e['seconds'] > 0]

        mine_n, naota_n = len(mine), len(naota_ok)
        mine_prev_n, naota_prev_n = len(mine_prev), len(_succeeded(naota_prev))
        handoffs = [float(x) for x in ((owner_store.get('log') or {}).get('handoffs') or [])]

        today = _iso_of(moment, zone)
        tasks = owner_store.get('tasks', [])
        habit_rows = [
            _habit_row(task, last, today)
            for task in tasks
            if task.get('repeat') and task.get('habit') and not task['habit'].get('off')
        ]
        open_tasks = [
            task
            for task in tasks
            if not task.get('repeat')
            and task.get('kind') != 'appt'
            and task.get('status') not in ('done', 'cancelled')
        ]
        moved_often = [
            {'id': x['id'], 'title': x.get('title') or '', 'moves': int(x.get('moves') or 0)}
            for x in open_tasks
            if int(x.get('moves') or 0) >= 2
        ]
        delayed = sorted(moved_often, key=lambda x: -x['moves'])[:5]
        past_due = sum(1 for task in open_tasks if task.get('date') and task['date'] < today)
        heat_days = [(last - timedelta(days=83 - i)).isoformat() for i in range(84)]

        return dict(
            ok=True,
            range={
                'from': first.isoformat(),
                'to': last.isoformat(),
                'days': (last - first).days + 1,
            },
            prev={
                'from': _iso_of(prev_start, zone),
                'to': (first - timedelta(days=1)).isoformat(),
            },
            minutes=minutes,
            me={
                'done': mine_n,
                'prev_done': mine_prev_n,
                'by_day': charts['by_day'],
                'on_time': _on_time_rate(mine),
                'prev_on_time': _on_time_rate(mine_prev),
                'overdue': past_due,
                'habit_done': sum(1 for e in mine if e['kind'] == 'habit'),
                'appts': sum(1 for e in mine if e['kind'] == 'appt'),
                'naota_ticks': sum(1 for e in mine if e.get('by') == 'naota'),
                'heat': [{'d': iso, 'n': charts['heat'].get(iso, 0)} for iso in heat_days],
                'gold': charts['gold'],
                'hours': charts['hours'],
                'habits': habit_rows,
                'projects': _project_rows(owner_store),
                'delayed': delayed,
            },
            ai={
                'done': naota_n,
                'prev_done': naota_prev_n,
                'share': _share(mine_n, naota_n),
                'prev_share': _share(mine_prev_n, naota_prev_n),
                'saved': _minutes_won(naota, minutes),
                'prev_saved': _minutes_won(naota_prev, minutes),
                'by_kind': by_kind,
                'agents': _agent_rows(naota, names, minutes),
                'hours': naota_hours,
                'night': night,
                'rel': reliability,
                'avg_seconds': round(sum(durations) / len(durations)) if durations else 0,
                'handoffs': len(_between_times(handoffs, start, end)),
                'prev_handoffs': len(_between_times(handoffs, prev_start, start)),
            },
            weeks=self._week_bars(brain, last, zone, ai_all, mine_all, prev_start, minutes),
            ideas=_handover_ideas(tasks, delayed, minutes, moment),
        )

    def _finished_job_count(self, brain: str) -> int:
        store = self._store()
        if store is None:
            return 0
        try:
            return store.done_event_count(self._root(brain))
        except Exception as exc:  # noqa: BLE001 - like kanban_events: unreadable means no jobs
            _report_unreadable('kanban count', exc)
            return 0

    def saved_total(self, brain: str) -> int:
        """Every minute handed back since the first record."""
        minutes = self.minutes(brain)
        # Each finished Kanban job is exactly one "ok" event, so the store's running count replaces
        # reading, joining and parsing every event the brain ever logged (2.6 s for a brain with
        # 200,000 jobs, on each open of the stats). Every other source is read as usual.
        finished_jobs = self._finished_job_count(brain)
        others = self.ai_events(brain, 0, time.time() + 60, kanban=False)
        return minutes.get('kanban', 0) * finished_jobs + _minutes_won(others, minutes)

    def _add_routes(self, router: APIRouter) -> None:
        # A plain `def` runs on a worker thread: compute() and saved_total() read logs and SQLite
        # synchronously.
        @router.get('/tasks/stats')
        def tasks_stats(
            brain: str = Query('brain'), from_: str = Query('', alias='from'), to: str = Query('')
        ):
            last = to if _DATE.match(to or '') else datetime.now(self._zone()).date().isoformat()
            first = (
                from_
                if _DATE.match(from_ or '')
                else (_parse_day(last) - timedelta(days=6)).isoformat()
            )
            try:
                answer = self.compute(brain, first, last)
                answer['ai']['saved_total'] = self.saved_total(brain)
            except Exception as exc:  # noqa: BLE001 - the page shows the error instead of breaking
                print(f'[task-stats] failed: {type(exc).__name__}: {exc}')
                return {'ok': False, 'error': f'{type(exc).__name__}: {str(exc)[:200]}'}
            return answer

        @router.post('/tasks/stats/minutes')
        async def tasks_stats_minutes(payload: dict = Body(None)):
            body = payload or {}
            brain = str(body.get('brain') or 'brain')
            given = (body.get('minutes') or {}).items()
            accepted = {kind: int(amount) for kind, amount in given if _valid_minutes(kind, amount)}
            feature = self.deps.my_tasks()
            async with feature._io:
                saved = feature.load(brain)
                owner_prefs = saved.setdefault('prefs', {})
                owner_prefs['minutes'] = {**(owner_prefs.get('minutes') or {}), **accepted}
                feature.save(brain, saved)
            return dict(ok=True, minutes=self.minutes(brain))


def _valid_minutes(kind, amount) -> bool:
    if kind not in MINUTES:
        return False
    with contextlib.suppress(TypeError, ValueError):
        return 0 <= int(amount) <= _MINUTES_CAP
    return False


def register(app, deps: TaskStatsDeps) -> TaskStats:
    feature = TaskStats(deps)
    app.include_router(feature.router)
    return feature
