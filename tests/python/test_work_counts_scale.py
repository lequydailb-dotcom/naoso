"""Stats, assistant job counts and team history read only what they display, not the whole store.

This is round two of the load test behind test_board_scale.py (200,000 jobs, 300 teams, 1.5
million team messages). Each faster read below is held to the answer of the slow one it replaced:

1. Stats used to read every event (with metadata) of twelve weeks of finished Kanban jobs. The
   weeks before the compared range are now counted inside the store; `compute` must not change.
2. The badge on each assistant card built the full board to keep the handful of open jobs.
   `live_tasks` must return that list, filtered the same way and in the same order.
3. A team's newest finished jobs came from reading and sorting every job it ever finished.
   `team_history` must return the same jobs through the new index, at the same cost on a team
   that has four times the history.
4. Counting every assistant's jobs read each team in turn, idle or not. `team_live_rows` must give
   the busy teams exactly what the per-team reads gave, and the counts must match that path.
5. Whitespace in each result was squeezed with a regex; `_excerpt` must cut exactly the same.
6. One team job's messages were found by reading the whole chat; now a seek finds the same ones.

    python tests/run.py work_counts_scale
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
import time
from datetime import date, timedelta, timezone
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-work-counts-')
os.environ['NAOTA_STATE_DIR'] = STATE
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE) / 'sessions.db')
os.environ['BRAINS_DIR'] = str(Path(STATE) / 'brains')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import agent_jobs  # noqa: E402
import sessions as sessions_mod  # noqa: E402
import task_stats  # noqa: E402
import task_store as TS  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = ''
    if detail and not passed:
        suffix = '  ' + str(detail)[:600]
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def section(title):
    print('\n' + title)


DAY = 86400
rng = random.Random(2026121402)
BRAIN_A = str(Path(STATE) / 'brains' / 'a')
BRAIN_B = str(Path(STATE) / 'brains' / 'b')
for brain_dir in (BRAIN_A, BRAIN_B):
    (Path(brain_dir) / 'Naota').mkdir(parents=True)
store = TS.TaskStore(Path(STATE) / 'kanban.sqlite3')
db = store._db
NOW = time.time()
MARK = '[[NEEDS_INPUT]]'
STATUSES = sorted(TS.VALID_STATUS)


def vm_steps(work):
    """Thousands of SQLite virtual machine steps spent while `work()` runs."""
    ticks = [0]

    def tick():
        ticks[0] += 1
        return 0

    db.set_progress_handler(tick, 1000)
    try:
        work()
    finally:
        db.set_progress_handler(None, 0)
    return ticks[0]


TASK_INSERT = """INSERT INTO tasks (id, brain_root, title, normalized_title, intent, priority, status, created_by, result,
                                  idempotency_key, block_kind, metadata_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'do it', ?, ?, 'user', ?, ?, ?, ?, ?, ?)"""
EVENT_INSERT = (
    'INSERT INTO task_events(task_id, event_type, message, metadata_json, created_at) '
    'VALUES (?, ?, ?, ?, ?)'
)
LATER_EVENTS = ['completed', 'completed', 'completed', 'blocked', 'retry_scheduled', 'progress']


def seed_board(brain, count, first_number):
    """Write `count` jobs spread over a hundred days: every status, finished, stopped and retried.

    The random draws happen in a fixed order so the board is the same on every run."""
    for index in range(count):
        task_id = f't_{first_number + index:07d}'
        status = rng.choice(STATUSES)
        created = NOW - rng.uniform(0, 100 * DAY)
        updated = min(NOW - 1, created + rng.uniform(1, 5 * DAY))
        result = rng.choice(
            ['', 'done ' * 4, 'see the file', f'which week? {MARK}', MARK + ' which shop?']
        )
        priority = rng.choice([1, 2, 2, 3])
        idempotency = rng.choice(['', f'agent:writer:{task_id}', f'agent:planner:{task_id}'])
        block_kind = rng.choice(['', 'needs_input', 'error'])
        db.execute(
            TASK_INSERT,
            (
                task_id,
                brain,
                f'Job {index}',
                f'job {index}',
                priority,
                status,
                result,
                idempotency,
                block_kind,
                json.dumps({'n': index}),
                created,
                updated,
            ),
        )
        db.execute(
            'INSERT INTO task_events(task_id, event_type, message, created_at) '
            "VALUES (?, 'created', 'made', ?)",
            (task_id, created),
        )
        for back in range(rng.choice([0, 1, 1, 2])):
            event_type = rng.choice(LATER_EVENTS)
            meta = {'run_seconds': rng.choice([0, 12, 340])}
            if event_type == 'blocked' and rng.random() < 0.5:
                meta['qa'] = [{'asked_at': updated - back * 3600}]
            if rng.random() < 0.3:
                meta['agent'] = {'slug': 'writer', 'name': 'The writer'}
            at = updated - back * 3600
            db.execute(EVENT_INSERT, (task_id, event_type, event_type, json.dumps(meta), at))
        if index and index % 7 == 0:
            db.execute(
                'INSERT OR IGNORE INTO task_dependencies VALUES (?, ?)',
                (task_id, f't_{first_number + index - 1:07d}'),
            )
    db.commit()


for brain_dir in (BRAIN_A, BRAIN_B):
    store.ensure_board(brain_dir)
seed_board(BRAIN_A, 2400, 0)
seed_board(BRAIN_B, 300, 50_000)

# ---- 1. Stats ----
section('1. the stats are the ones built from every event')


class NoPersonalTasks:
    @staticmethod
    def load(brain):
        return {'tasks': [], 'projects': [], 'prefs': {'minutes': {'kanban': 17}}, 'log': {}}


# Other things Naota did, old weeks included; these still arrive through the event list.
reminders = [
    {'id': f'r{number}', 'title': 'A reminder', 'fired_at': NOW - number * 5 * DAY - 3600}
    for number in range(18)
]
(Path(BRAIN_A) / 'Naota' / 'reminders.json').write_text(
    json.dumps({'reminders': reminders}), encoding='utf-8'
)


def stats_in(zone):
    brains = {'a': BRAIN_A, 'b': BRAIN_B}
    return task_stats.TaskStats(
        task_stats.TaskStatsDeps(
            brain_root=lambda key: brains[key],
            my_tasks=lambda: NoPersonalTasks,
            task_store=lambda: store,
            tz=lambda: zone,
        )
    )


def compute_like_before(stats, brain, first_day, last_day, now):
    """`compute` the old way: every Kanban event of the span read through `kanban_events`,
    nothing counted on the side."""
    real_events = stats.ai_events
    real_count = task_stats.kanban_done_count

    def every_event(brain, since, until, kanban=True, kanban_from=None):
        return real_events(brain, since, until, kanban)

    stats.ai_events = every_event
    task_stats.kanban_done_count = lambda *args, **kwargs: 0
    try:
        return stats.compute(brain, first_day, last_day, now)
    finally:
        del stats.ai_events
        task_stats.kanban_done_count = real_count


def iso_days_ago(days):
    return (today - timedelta(days=days)).isoformat()


today = date.fromtimestamp(NOW)
RANGES = ((0, 7), (0, 1), (0, 30), (0, 90), (20, 7), (45, 14), (3, 60), (0, 365))
for zone in (
    timezone(timedelta(hours=7)),
    timezone(timedelta(hours=5, minutes=30)),
    timezone(timedelta(hours=-8)),
):
    stats = stats_in(zone)
    for ago, length in RANGES:
        last_day = iso_days_ago(ago)
        first_day = iso_days_ago(ago + length - 1)
        fast = stats.compute('a', first_day, last_day, NOW)
        slow = compute_like_before(stats, 'a', first_day, last_day, NOW)
        if fast != slow:
            check(
                f'stats of {length} days ending {ago} days ago ({zone}) are the old stats',
                False,
                [key for key in slow if fast.get(key) != slow[key]],
            )
            break
    else:
        check(f'the stats of eight ranges equal the stats built from every event ({zone})', True)

stats = stats_in(timezone(timedelta(hours=7)))
week = stats.compute('a', iso_days_ago(6), today.isoformat(), NOW)
check(
    'the weekly bars count jobs in the weeks before the compared range',
    sum(bar['ai'] for bar in week['weeks'][:5]) > 50 and week['ai']['done'] > 5,
    week['weeks'],
)
early_week = week['weeks'][2]
week_bounds = [
    time.mktime(date.fromisoformat(early_week[key]).timetuple()) for key in ('from', 'to')
]
early_jobs = task_stats.kanban_done_count(store, BRAIN_A, *week_bounds)
check(
    "each job the store counts is worth the brain's own minutes per job (17 here)",
    early_jobs > 3 and early_week['saved'] >= 17 * early_jobs and early_week['ai'] >= early_jobs,
    (early_week, early_jobs),
)
event_queries = []


def remember_event_query(sql):
    if 'task_events' in sql:
        event_queries.append(sql)


db.set_trace_callback(remember_event_query)
try:
    stats.compute('a', iso_days_ago(6), today.isoformat(), NOW)
finally:
    db.set_trace_callback(None)
with_metadata = [sql for sql in event_queries if 'metadata_json' in sql]
check(
    'only one query fetches events with metadata, the rest count',
    len(with_metadata) == 1
    and len(event_queries) > 1
    and all('COUNT(*)' in sql for sql in event_queries if sql not in with_metadata),
    event_queries[:3],
)
check(
    'an unreadable store counts as no jobs, as before',
    task_stats.kanban_done_count(None, BRAIN_A, 0, NOW) == 0
    and task_stats.kanban_done_count(store, BRAIN_A, NOW, NOW - 5) == 0,
)
span = (NOW - 40 * DAY, NOW - 9 * DAY)
ok_events = sum(
    1 for event in task_stats.kanban_events(store, BRAIN_A, *span) if event['status'] == 'ok'
)
check(
    'the count equals the `ok` events of the same span',
    task_stats.kanban_done_count(store, BRAIN_A, *span) == ok_events > 20,
)

# ---- 2. A board's open jobs ----
section("2. the jobs in hand are the board's list, filtered the same way")


def live_like_before(brain, since, limit=5000):
    board = store.list_tasks(brain, include_archived=False, limit=limit)

    def still_relevant(task):
        if task.get('status') not in ('done', 'cancelled', 'archived'):
            return True
        if MARK in str(task.get('result') or ''):
            return True
        return task.get('status') == 'done' and float(task.get('updated_at') or 0) >= since

    return [task for task in board if still_relevant(task)]


def ids(tasks, count=4):
    return [task['id'] for task in tasks][:count]


for brain, name in ((BRAIN_A, 'A'), (BRAIN_B, 'B'), (str(Path(STATE) / 'none'), 'an empty brain')):
    for since in (NOW - DAY, NOW - 30 * DAY, 0, NOW + 60):
        fast = store.live_tasks(brain, since, MARK, 5000)
        slow = live_like_before(brain, since)
        if fast != slow:
            check(
                f'{name}: live_tasks since {since - NOW:.0f}s is the filtered list',
                False,
                (len(fast), len(slow), ids(fast), ids(slow)),
            )
            break
    else:
        check(
            f'{name}: live_tasks equals the filtered list for four cut-off times, dependencies included',
            True,
        )
in_hand = store.live_tasks(BRAIN_A, NOW - DAY, MARK, 5000)
check(
    'it keeps open jobs, jobs done in the last day and finished jobs that left a question',
    {task['status'] for task in in_hand}
    >= {'triage', 'todo', 'ready', 'running', 'review', 'blocked', 'done', 'cancelled'}
    and any(task['status'] == 'cancelled' and MARK in task['result'] for task in in_hand)
    and not any(task['status'] == 'archived' for task in in_hand)
    and any(task['deps'] for task in in_hand),
)
capped_before = live_like_before(BRAIN_A, NOW - DAY, 150)
check(
    'a board with more jobs than the limit is cut where the list was cut',
    store.live_tasks(BRAIN_A, NOW - DAY, MARK, 150) == capped_before and len(capped_before) > 20,
)

# ---- 3. A team's finished jobs ----
section("3. a team's newest finished jobs")
teams = team_store.TeamStore(Path(STATE) / 'team.sqlite3')
members = [('ag_1', 'one'), ('ag_2', 'two'), ('ag_3', 'three')]
AGENTS = {'one': 'ag_1', 'two': 'ag_2', 'three': 'ag_3', 'nobody': ''}


def new_team(number, people=members):
    created = teams.create_team(
        BRAIN_A, f'Team {number}', '', f'sess{number}', members=people, leader_key='ag_1'
    )
    return created['team_id']


TEAM_TASK_INSERT = """INSERT INTO tasks (id, brain_root, title, normalized_title, intent, status, result, lane, team_id, team_seq,
                              assignee_key, coordinator_key, created_at, updated_at)
           VALUES (?, ?, ?, ?, 'do it', ?, ?, 'team', ?, ?, ?, 'ag_1', ?, ?)"""


def add_finished_jobs(team_id, count, first_seq, newest_age=0.0):
    """Write `count` finished team jobs straight to the store; the newest is `newest_age` seconds old."""
    rows = []
    for index in range(count):
        seq = first_seq + index
        rows.append(
            (
                f'tt_{team_id}_{seq}',
                BRAIN_A,
                f'Old {index}',
                f'old {index}',
                'cancelled' if index % 5 == 0 else 'done',
                'word  \n\t word ' * (index % 9),
                team_id,
                seq,
                members[index % 3][0],
                NOW - 9e6,
                NOW - newest_age - seq * 61.0 - rng.random(),
            )
        )
    db.executemany(TEAM_TASK_INSERT, rows)
    db.commit()


def history_like_before(team_id, limit):
    cursor = db.execute(
        """SELECT id FROM tasks NOT INDEXED WHERE lane='team' AND team_id=? AND status IN ('done','cancelled')
           ORDER BY updated_at DESC LIMIT ?""",
        (team_id, max(1, min(500, int(limit)))),
    )
    return [row[0] for row in cursor.fetchall()]


veteran = new_team(0)
add_finished_jobs(veteran, 700, 0)
for limit in (1, 4, 31, 500, 9999):
    history = store.team_history(veteran, limit)
    check(
        f'team_history({limit}) is the old newest-first list',
        [task['id'] for task in history] == history_like_before(veteran, limit)
        and all('metadata' in task for task in history),
        len(history),
    )
check('a team with no finished job has no history', store.team_history('tm_none', 5) == [])
latest_done = store.team_last_done(veteran)
newest_done_id = db.execute(
    "SELECT id FROM tasks NOT INDEXED WHERE lane='team' AND team_id=? AND status='done' ORDER BY updated_at DESC LIMIT 1",
    (veteran,),
).fetchone()[0]
check(
    'team_last_done is the newest job that is done, not a cancelled one',
    latest_done and latest_done['id'] == newest_done_id,
)
cost_before = vm_steps(lambda: store.team_history(veteran, 31))
add_finished_jobs(veteran, 2800, 700)
cost_after = vm_steps(lambda: store.team_history(veteran, 31))
check(
    f'no more work on a team with five times the finished jobs ({cost_before}k -> {cost_after}k steps)',
    cost_after <= cost_before + 2,
)
check(
    'and still the old list',
    [task['id'] for task in store.team_history(veteran, 31)] == history_like_before(veteran, 31),
)

# ---- 4. Every assistant's jobs ----
section('4. the jobs of every assistant, with most teams idle')
busy_teams = []
for number in range(1, 7):
    team_id = new_team(number, members[: 2 + number % 2])
    busy_teams.append(team_id)
    for job in range(7):
        task_id, _ = store.enqueue_team(
            BRAIN_A,
            team_id,
            f'Team {number} job {job}',
            'do it',
            source_ref=f'm{number}{job}',
            assignee_key=members[job % 3][0],
            coordinator_key='ag_1',
        )
        for seq, step_kind in enumerate(('plan', 'work', 'help')[: 1 + job % 3]):
            teams.add_step(task_id, team_id, step_kind, members[(job + seq) % 3][0], 1, 'b', [])
        if job < 4:
            claimed = store.claim_team_next(team_id, 'w', max_running=None)
            if claimed and job < 3:
                store.team_finish(claimed['id'], 'the  result\n of it ' * 40)
    first_waiting = store.team_queue(team_id)['waiting'][:1]
    if first_waiting and number % 2:
        db.execute(
            "UPDATE tasks SET status='team_blocked', block_kind='needs_input', block_reason='which one?' WHERE id=?",
            (first_waiting[0]['id'],),
        )
        db.commit()
# Finished jobs of mixed ages: some teams finished nothing lately, one only before the cut-off.
db.execute(
    "UPDATE tasks SET updated_at=? WHERE lane='team' AND team_id=? AND status='done'",
    (NOW - 3 * DAY, busy_teams[1]),
)
db.execute(
    "UPDATE tasks SET status='cancelled' WHERE id=(SELECT id FROM tasks WHERE lane='team' AND team_id=? AND status='done' LIMIT 1)",
    (busy_teams[2],),
)
db.commit()
long_quiet = new_team(50)
add_finished_jobs(long_quiet, 12, 0, newest_age=5 * DAY)  # all done long ago, nothing open
recent_only = new_team(51)
add_finished_jobs(recent_only, 9, 0, newest_age=600)  # nothing open, a few done today
never_used = [new_team(100 + number, members[:2]) for number in range(40)]
all_teams = [veteran] + busy_teams + [long_quiet, recent_only] + never_used


def live_rows_like_before(team_ids, since, per_team):
    """What per-team reads gave a count: the queue plus the newest `per_team` finished jobs
    no older than `since`, for the teams that have either."""
    found = {}
    for team_id in team_ids:
        queue = store.team_queue(team_id)
        recent = [
            task
            for task in store.team_history(team_id, per_team)
            if float(task['updated_at']) >= since
        ]
        if queue['running'] or queue['waiting'] or queue['blocked'] or recent:
            found[team_id] = {'queue': queue, 'history': recent}
    return found


for since, label in (
    (NOW - DAY, 'the last day'),
    (NOW - 4 * DAY, 'four days'),
    (0, 'ever'),
    (NOW + 60, 'the future'),
):
    for per_team in (3, 1, 50):
        # An unknown team and a repeated one must not disturb the bulk read.
        fast = store.team_live_rows(all_teams + ['tm_none', all_teams[1]], since, per_team)
        slow = live_rows_like_before(all_teams, since, per_team)
        if fast != slow:
            check(
                f'team_live_rows since {label}, {per_team} per team, equals the per-team reads',
                False,
                (
                    sorted(fast) == sorted(slow),
                    [key for key in slow if fast.get(key) != slow[key]][:3],
                ),
            )
            break
    else:
        check(
            f'team_live_rows since {label} equals the queue and history of each team read alone',
            True,
        )
last_day_rows = store.team_live_rows(all_teams, NOW - DAY, 3)
check(
    'idle teams and teams that finished long ago are left out; a team with only fresh results is kept',
    not (set(never_used) | {long_quiet}) & set(last_day_rows)
    and {recent_only, veteran} | set(busy_teams) == set(last_day_rows)
    and len(last_day_rows[recent_only]['history']) == 3
    and not last_day_rows[recent_only]['queue']['running'],
)
check(
    'a queue comes with its version',
    all(
        row['queue']['version'] == store.team_queue(team_id)['version']
        for team_id, row in last_day_rows.items()
    )
    and any(row['queue']['version'] for row in last_day_rows.values()),
)


class CallCounter:
    """Wrap a store and count how often each of its methods is called."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = {}

    def __getattr__(self, name):
        method = getattr(self.inner, name)

        def counted(*args, **kwargs):
            self.calls[name] = self.calls.get(name, 0) + 1
            return method(*args, **kwargs)

        return counted


class WithoutMethods:
    """A store with some methods hidden, so callers fall back to the path they took before."""

    def __init__(self, inner, hide):
        self.inner = inner
        self.hide = hide

    def __getattr__(self, name):
        if name in self.hide:
            raise AttributeError(name)
        return getattr(self.inner, name)


def card_counts(tasks, team_side):
    return agent_jobs.active_counts(AGENTS, BRAIN_A, teams=team_side, tasks=tasks, now=NOW)


expected_counts = card_counts(WithoutMethods(store, {'team_live_rows', 'live_tasks'}), teams)
counted_teams = CallCounter(teams)
counted_store = CallCounter(store)
bulk_counts = card_counts(counted_store, counted_teams)
check(
    'the counts of every assistant equal the counts read one team at a time',
    bulk_counts == expected_counts
    and len(expected_counts) == 3
    and all(entry['running'] or entry['waiting'] for entry in expected_counts.values())
    and any(entry['needs_you'] for entry in expected_counts.values())
    and any(entry['done'] for entry in expected_counts.values()),
    (bulk_counts, expected_counts),
)
store_calls = counted_store.calls
team_calls = counted_teams.calls
check(
    'no team was read alone: one read for the queues, one for the steps',
    store_calls.get('team_live_rows') == 1
    and team_calls.get('steps_of') == 1
    and 'team_queue' not in store_calls
    and 'team_history' not in store_calls
    and 'steps' not in team_calls
    and 'list_tasks' not in store_calls,
    (store_calls, team_calls),
)
check(
    'the teams of every assistant were listed in one read',
    team_calls.get('teams_of_agents') == 1 and 'teams_of_agent' not in team_calls,
    team_calls,
)
check(
    'teams_of_agents is teams_of_agent for each member',
    teams.teams_of_agents(['ag_1', 'ag_3', 'ag_none', '', 'ag_1'])
    == {key: teams.teams_of_agent(key) for key in ('ag_1', 'ag_3', 'ag_none')}
    and len(teams.teams_of_agent('ag_3')) > 3,
)
COUNT_FIELDS = ('running', 'needs_you', 'waiting')
fresh_cutoff = NOW - agent_jobs.DONE_FRESH
for slug, agent_key in AGENTS.items():
    if not agent_key:
        continue
    page_counts = agent_jobs.collect(
        agent_key,
        slug,
        BRAIN_A,
        teams=teams,
        tasks=store,
        history=False,
        limit=1,
        resolve=False,
        done_since=fresh_cutoff,
        kanban_rows=store.live_tasks(BRAIN_A, fresh_cutoff, MARK, agent_jobs.KANBAN_LIMIT),
        now=NOW,
    )['counts']
    check(
        f"{slug}: the card shows the counts of the assistant's own page",
        {field: bulk_counts[slug][field] for field in COUNT_FIELDS}
        == {field: page_counts[field] for field in COUNT_FIELDS},
    )
check(
    'a team store with only the per-job and per-member reads gives the same counts',
    card_counts(store, WithoutMethods(teams, {'steps_of', 'teams_of_agents'})) == expected_counts,
)


class LockedBulkRead(WithoutMethods):
    def team_live_rows(self, *args, **kwargs):
        raise sqlite3.OperationalError('database is locked')


check(
    'when the bulk read fails the teams are read one at a time, same counts',
    card_counts(LockedBulkRead(store, set()), teams) == expected_counts,
)


def every_page(**extra):
    return {
        slug: agent_jobs.collect(
            agent_key,
            slug,
            BRAIN_A,
            teams=teams,
            tasks=store,
            limit=100,
            resolve=False,
            now=NOW,
            **extra,
        )
        for slug, agent_key in AGENTS.items()
        if agent_key
    }


plain_pages = every_page()
read_ahead = agent_jobs.team_live(AGENTS, BRAIN_A, teams, store, fresh_cutoff)
pages_with_ahead = every_page(team_live=read_ahead)
check(
    'a page with its history never uses the rows read ahead for a count',
    plain_pages == pages_with_ahead
    and sum(page['counts']['done'] for page in plain_pages.values()) > 20,
)
page_teams = CallCounter(teams)
agent_jobs.collect(
    'ag_1', 'one', BRAIN_A, teams=page_teams, tasks=store, limit=100, resolve=False, now=NOW
)
check(
    'a page reads the steps of all its teams in one read',
    page_teams.calls.get('steps_of') == 1 and 'steps' not in page_teams.calls,
    page_teams.calls,
)
active_ids = teams.active_team_ids('ag_3')
check(
    'active_team_ids is is_active_member for every team at once',
    active_ids == {team_id for team_id in all_teams if teams.is_active_member(team_id, 'ag_3')}
    and 0 < len(active_ids) < len(all_teams)
    and teams.active_team_ids('ag_none') == set(),
)

# ---- 5. Cutting a long text ----
section('5. the excerpt of a text')


def excerpt_like_before(text, limit=agent_jobs.RESULT_CHARS):
    squeezed = re.sub(r'\s+', ' ', str(text or '')).strip()
    if len(squeezed) <= limit:
        return squeezed
    return squeezed[: limit - 1].rstrip() + '…'


whitespace = [
    chr(code)
    for code in range(sys.maxunicode + 1)
    if chr(code).isspace() or re.fullmatch(r'\s', chr(code))
]
check(
    'split and the pattern agree on which characters are whitespace',
    all(
        char.isspace()
        and re.fullmatch(r'\s', char)
        and not ('a' + char + 'b').split()[0].endswith(char)
        for char in whitespace
    )
    and len(whitespace) > 20,
)
samples = [
    '',
    None,
    0,
    12.5,
    '   ',
    'a',
    ' a  b\n\nc\t',
    'x' * 279,
    'x' * 280,
    'x' * 281,
    'x ' * 300,
    '   '.join('abc'),
    'một kết quả\r\n\r\n- dòng 1 - dòng 2\x1c\x1dhết',
    ('word ' * 55 + ' ' * 400 + 'tail'),
]
alphabet = whitespace + list('abcdefghij kết quả 😀…')
for _ in range(4000):
    length = rng.randint(0, 420)
    samples.append(''.join(rng.choice(alphabet) for _ in range(length)))
mismatches = [
    sample
    for sample in samples
    for limit in (280, 200, 1, 2)
    if agent_jobs._excerpt(sample, limit) != excerpt_like_before(sample, limit)
]
check(
    f'_excerpt cuts {len(samples)} texts exactly as the pattern did, at four lengths',
    not mismatches,
    repr(mismatches[:1]),
)
check(
    'with its default length too',
    all(agent_jobs._excerpt(sample) == excerpt_like_before(sample) for sample in samples[:200]),
)

# ---- 6. Messages of one team job ----
section('6. the messages of one team job')
session_store = sessions_mod.SessionStore(os.environ['NAOTA_SESSIONS_DB'])
team_chat = session_store.create_session(brain='brain', channel='team:tm_s', title='Team chat')
other_chat = session_store.create_session(brain='brain', channel='team:tm_o', title='Other team')
for number in range(1200):
    job = None if number % 3 == 0 else f'job{number % 7}'
    session_store.append_team_message(
        team_chat,
        'assistant',
        f'message {number}',
        author_kind='agent',
        author_ref='ag_1',
        task_id=job,
    )
    if number % 5 == 0:
        session_store.append_team_message(
            other_chat,
            'assistant',
            f'other {number}',
            author_kind='agent',
            author_ref='ag_2',
            task_id='job1',
        )
raw = sqlite3.connect(os.environ['NAOTA_SESSIONS_DB'])


def count_messages(sql):
    return raw.execute(sql).fetchone()[0]


for job, limit in (('job1', 200), ('job1', 7), ('job6', 500), ('job0', 99999), ('none', 50)):
    newest_first = raw.execute(
        'SELECT id FROM messages NOT INDEXED WHERE session_id=? AND task_id=? ORDER BY id DESC LIMIT ?',
        (team_chat, job, max(1, min(limit, 500))),
    ).fetchall()
    expected_ids = [row[0] for row in reversed(newest_first)]
    found = session_store.team_messages_of_task(team_chat, job, limit)
    check(
        f'the messages of {job} (limit {limit}) are the same, oldest first',
        [message['id'] for message in found] == expected_ids
        and (job == 'none' or len(expected_ids) > 5),
    )
plan_rows = raw.execute(
    'EXPLAIN QUERY PLAN SELECT id FROM messages WHERE session_id = ? AND task_id = ? ORDER BY id DESC LIMIT ?',
    (team_chat, 'job1', 200),
).fetchall()
plan = ' '.join(row[3] for row in plan_rows)
check(
    'they are found along the index of messages tied to a job, with no sort',
    'idx_messages_team_task' in plan and 'TEMP B-TREE' not in plan,
    plan,
)
in_index = count_messages(
    'SELECT COUNT(*) FROM messages INDEXED BY idx_messages_team_task WHERE task_id IS NOT NULL'
)
check(
    'the index holds only messages tied to a job',
    in_index
    == count_messages('SELECT COUNT(*) FROM messages NOT INDEXED WHERE task_id IS NOT NULL')
    < count_messages('SELECT COUNT(*) FROM messages'),
)
raw.close()

print()
if failures:
    print(f'{len(failures)} FAILED:')
    for label in failures:
        print('  - ' + label)
    sys.exit(1)
print('ALL OK')
