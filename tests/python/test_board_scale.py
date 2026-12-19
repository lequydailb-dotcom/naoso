"""The Work board, the per-team job counts and the team search stay fast however long the history.

A load test with 200,000 jobs, 300 teams and 1.5 million team messages turned up reads that walked
everything ever stored:

  - the board fingerprint (polled every three seconds by an open Work page), its totals and its
    health each counted every job of the brain; the brain's job list sorted all of them to keep a
    few thousand, then fetched each job's dependencies with a query of its own;
  - the all-time "time saved" figure read, joined and parsed every event ever recorded;
  - counting each assistant's jobs read every team once per member and opened the team store once
    per job;
  - a team chat search walked the chat by id, which no index serves, so every batch read and
    sorted the whole chat and folded each message once per query word.

The store now keeps the totals in two small trigger-maintained tables and reads the rest along
indexes. Checked here: every new read answers exactly what the old one did, the kept totals follow
every kind of write, and the work no longer grows with the finished jobs:

1. each board read equals the query it replaced, on two brains with a team lane alongside;
2. the kept totals equal a fresh count after every write path, including a write that bypasses
   the module, and get rebuilt when they fell behind;
3. the fingerprint, the totals and the newest-first reads cost the same on a board four times as
   old;
4. the mirror file is the same document, one job per line;
5. a team is read once for all its members, and each assistant's result is unchanged;
6. the team search returns what the walk by id returned, and folds text exactly as before.

    python tests/run.py board_scale
"""

import _paths  # noqa: F401  (adds server/ to sys.path)
import contextlib
import json
import os
import random
import sqlite3
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

state_dir = Path(tempfile.mkdtemp(prefix='naota-board-scale-'))
os.environ['NAOTA_STATE_DIR'] = str(state_dir)
os.environ['NAOTA_SESSIONS_DB'] = str(state_dir / 'sessions.db')
os.environ['BRAINS_DIR'] = str(state_dir / 'brains')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import agent_jobs  # noqa: E402
import sessions  # noqa: E402
import task_stats  # noqa: E402
import task_store  # noqa: E402
import tasks  # noqa: E402
import team_store  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = '  ' + str(detail)[:600] if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def brain(name):
    return str(state_dir / 'brains' / name)


rng = random.Random(20261214)
BRAIN_A, BRAIN_B = brain('a'), brain('b')
KANBAN_DB = state_dir / 'kanban.sqlite3'
store = task_store.TaskStore(KANBAN_DB)
db = store._db
NOW = time.time()
DAY = 86400
STATUSES = sorted(task_store.VALID_STATUS)
SOURCES = ['user', 'chat', 'voice', 'loop:daily', 'bot:shop', 'reminder']
TITLES = ['Daily revenue report', 'Reply to customers', 'Check the ads', 'Weekly plan']
TEAM_STATUSES = ['team_queued', 'team_running', 'done', 'cancelled']

INSERT_JOB = (
    'INSERT INTO tasks (id, brain_root, title, normalized_title, intent, priority, status, '
    'created_by, result, metadata_json, created_at, updated_at, lane, team_id, team_seq) '
    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
)


def seed_jobs(root, count, first_number, team=''):
    """Writes `count` jobs straight into the store, like a board with a history: every status,
    three priorities, distinct times, some dependencies, a completed event for most finished ones.

    The random draws happen in a fixed order, so the same seed always builds the same board."""
    written = []
    for index in range(count):
        job_id = f't_{first_number + index:07d}'
        status = rng.choice(TEAM_STATUSES if team else STATUSES)
        created = NOW - 90 * DAY + (first_number + index) * 7.0 + rng.random()
        updated = created + rng.uniform(1, 80 * DAY if status == 'archived' else 3600)
        title = f'{rng.choice(TITLES)} {index % 9}/{index % 12 + 1}'
        priority = rng.choice([1, 2, 2, 3])
        source = rng.choice(SOURCES)
        result = 'result ' * rng.randint(0, 5)
        row = (
            job_id,
            root,
            title,
            task_store.norm_title(title),
            'do ' + title,
            priority,
            status,
            source,
            result,
            json.dumps({'n': index}),
            created,
            updated,
            'team' if team else '',
            team,
            index + 1,
        )
        db.execute(INSERT_JOB, row)
        db.execute(
            'INSERT INTO task_events(task_id, event_type, message, created_at) '
            "VALUES (?, 'created', '', ?)",
            (job_id, created),
        )
        if status in ('done', 'archived', 'review') and index % 5:
            completions = 1 + (index % 7 == 0)
            for back in range(completions):
                db.execute(
                    'INSERT INTO task_events(task_id, event_type, message, metadata_json, created_at) '
                    "VALUES (?, 'completed', 'done', ?, ?)",
                    (job_id, json.dumps({'run_seconds': 5 + back}), updated - back),
                )
        if written and index % 6 == 0:
            how_many = min(len(written), rng.randint(1, 3))
            for parent in rng.sample(written, how_many):
                db.execute(
                    'INSERT OR IGNORE INTO task_dependencies VALUES (?, ?)', (job_id, parent)
                )
        written.append(job_id)
    db.commit()
    return written


for root in (BRAIN_A, BRAIN_B):
    store.ensure_board(root)
seed_jobs(BRAIN_A, 1500, 0)
seed_jobs(BRAIN_B, 400, 10_000)
seed_jobs(BRAIN_A, 300, 20_000, team='tm_one')
seed_jobs(BRAIN_B, 120, 30_000, team='tm_two')


# ---- reference: the queries the new reads replaced ----
NOT_TEAM = "lane<>'team'"


def reference_fingerprint(root):
    totals = db.execute(
        'SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS u FROM tasks '
        f'WHERE brain_root=? AND {NOT_TEAM}',
        (root,),
    ).fetchone()
    board = db.execute(
        'SELECT orchestration, updated_at FROM boards WHERE brain_root=?', (root,)
    ).fetchone()
    board_part = f"{board['orchestration']}:{board['updated_at']}" if board else ''
    return f"{int(totals['n'])}:{float(totals['u']):.6f}:{board_part}"


def reference_counts(root):
    rows = db.execute(
        f'SELECT status, COUNT(*) AS n FROM tasks WHERE brain_root=? AND {NOT_TEAM} GROUP BY status',
        (root,),
    ).fetchall()
    return {row['status']: int(row['n']) for row in rows}


def reference_deps(job_id):
    rows = db.execute(
        'SELECT depends_on_id FROM task_dependencies WHERE task_id=? ORDER BY depends_on_id',
        (job_id,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def reference_list(root, include_archived, limit):
    query = f'SELECT id FROM tasks WHERE brain_root=? AND {NOT_TEAM}'
    if not include_archived:
        query += " AND status <> 'archived'"
    query += ' ORDER BY priority, created_at LIMIT ?'
    capped = max(1, min(5000, int(limit)))
    return [row[0] for row in db.execute(query, (root, capped)).fetchall()]


def reference_history(root, history_limit):
    rows = db.execute(
        f'SELECT id FROM tasks WHERE brain_root=? AND {NOT_TEAM} '
        "AND status IN ('done', 'cancelled') ORDER BY updated_at DESC LIMIT ?",
        (root, history_limit + 1),
    ).fetchall()
    return [row[0] for row in rows]


def reference_health(root=None):
    where = f' WHERE {NOT_TEAM}' + (' AND brain_root=?' if root else '')
    params = (root,) if root else ()
    by_status = db.execute(
        f'SELECT status, COUNT(*) AS n FROM tasks{where} GROUP BY status', params
    ).fetchall()
    finished_today = db.execute(
        f"SELECT COUNT(*) AS n FROM tasks{where} AND status='done' AND updated_at>=?",
        (*params, time.time() - DAY),
    ).fetchone()
    counts = dict.fromkeys(task_store.VALID_STATUS, 0)
    counts.update({str(row['status']): int(row['n']) for row in by_status})
    return {'counts': counts, 'completed_24h': int(finished_today['n'])}


def reference_open_texts():
    rows = db.execute(
        'SELECT title, intent, metadata_json FROM tasks '
        "WHERE status NOT IN ('done', 'cancelled', 'archived')"
    ).fetchall()
    return sorted(' '.join(str(part or '') for part in row) for row in rows)


def reference_completed_events(root):
    return int(
        db.execute(
            'SELECT COUNT(*) FROM task_events e JOIN tasks t ON t.id = e.task_id '
            "WHERE t.brain_root = ? AND COALESCE(t.lane, '') <> 'team' "
            "AND e.event_type = 'completed'",
            (root,),
        ).fetchone()[0]
    )


def totals_match(after):
    """The kept totals equal a fresh count of jobs and of completed events, for every brain."""
    kept = {
        (row[0], row[1]): int(row[2])
        for row in db.execute('SELECT brain_root, status, n FROM board_counts').fetchall()
    }
    fresh = {
        (row[0], row[1]): int(row[2])
        for row in db.execute(
            f'SELECT brain_root, status, COUNT(*) FROM tasks WHERE {NOT_TEAM} '
            'GROUP BY brain_root, status'
        ).fetchall()
    }
    kept_events = {
        row[0]: int(row[1])
        for row in db.execute('SELECT brain_root, n FROM board_done_events').fetchall()
    }
    roots = {row[0] for row in db.execute('SELECT DISTINCT brain_root FROM tasks').fetchall()}
    roots |= set(kept_events)
    off = [root for root in roots if kept_events.get(root, 0) != reference_completed_events(root)]
    check(
        f'the kept totals equal a fresh count after {after}',
        kept == fresh and not off,
        {
            'counts': {
                key: (kept.get(key), fresh.get(key))
                for key in set(kept) | set(fresh)
                if kept.get(key) != fresh.get(key)
            },
            'events': {
                root: (kept_events.get(root, 0), reference_completed_events(root)) for root in off
            },
        },
    )


def ids(jobs):
    return [job['id'] for job in jobs]


# ---- 1. each read equals the query it replaced ----
print('\n1. the board reads equal the queries they replaced')
totals_match('the fill')
for root, name in ((BRAIN_A, 'A'), (BRAIN_B, 'B'), (str(state_dir / 'none'), 'an empty brain')):
    check(
        f'{name}: the fingerprint is the old fingerprint',
        store.board_rev(root) == reference_fingerprint(root),
        (store.board_rev(root), reference_fingerprint(root)),
    )
    check(f'{name}: health equals the old count', store.health(root) == reference_health(root))
    for history_limit in (1, 20, 500):
        lists = store.board_lists(root, history_limit=history_limit)
        expected_history = reference_history(root, history_limit)
        check(
            f'{name}: the newest {history_limit} finished jobs, and whether more exist',
            ids(lists['history']) == expected_history[:history_limit]
            and lists['history_more'] == (len(expected_history) > history_limit),
        )
        check(
            f'{name}: the board totals (history {history_limit})',
            lists['counts'] == reference_counts(root),
        )
        check(
            f'{name}: every listed job carries its dependencies (history {history_limit})',
            all(
                job['deps'] == reference_deps(job['id']) for job in lists['open'] + lists['history']
            ),
        )
    for archived in (False, True):
        for limit in (1, 37, 500, 5000):
            listed = store.list_tasks(root, include_archived=archived, limit=limit)
            check(
                f'{name}: list_tasks(archived={archived}, limit={limit}) is the old list, in the old order',
                ids(listed) == reference_list(root, archived, limit),
                len(listed),
            )
            if limit == 500:
                check(
                    f'{name}: each listed job has the dependencies a query per job returned '
                    f'(archived={archived})',
                    all(job['deps'] == reference_deps(job['id']) for job in listed),
                )
check('health of every brain together equals the old count', store.health() == reference_health())
check(
    'the open job texts are the ones the old read returned, team lane included',
    sorted(store.open_task_texts()) == reference_open_texts() and len(reference_open_texts()) > 100,
)
for root in (BRAIN_A, BRAIN_B):
    check(
        'the count of completed events equals the join it stands in for',
        store.done_event_count(root) == reference_completed_events(root) > 0,
        (store.done_event_count(root), reference_completed_events(root)),
    )
    ok_events = [
        event
        for event in task_stats.kanban_events(store, root, 0, time.time() + 60)
        if event['status'] == 'ok'
    ]
    check(
        "and equals the number of 'ok' events the stats read builds",
        store.done_event_count(root) == len(ok_events),
    )
check('a brain with no job has no completed event', store.done_event_count('nowhere') == 0)

# repeat_hints: the same rows as the plain query, read along the new index.
HINT_SINCE = NOW - 90 * DAY + 2000  # inside the seeded range, so the time bound cuts some jobs off
HINT_SCAN = (
    "SELECT id FROM tasks {index} WHERE brain_root=? AND lane<>'team' AND created_at>=? "
    "AND (created_by IN ('user','chat','voice') OR created_by LIKE 'bot:%') "
    'ORDER BY created_at DESC LIMIT 300'
)
along_index = db.execute(
    HINT_SCAN.format(index='INDEXED BY idx_tasks_board_created'), (BRAIN_A, HINT_SINCE)
).fetchall()
full_scan = db.execute(HINT_SCAN.format(index='NOT INDEXED'), (BRAIN_A, HINT_SINCE)).fetchall()
check(
    'the hint scan reads the same 300 newest jobs along its index',
    [row[0] for row in along_index] == [row[0] for row in full_scan] and len(full_scan) == 300,
)
check('repeat_hints still answers', isinstance(store.repeat_hints(BRAIN_A), list))


def run_sql(statement, params=()):
    db.execute(statement, params)
    db.commit()


# ---- 2. the totals follow every write ----
print('\n2. the kept totals follow every kind of write')
BRAIN_C = brain('c')
first = store.enqueue(BRAIN_C, 'First job', 'do it')
second = store.enqueue(BRAIN_C, 'Second job', 'do it', deps=[first], status='todo')
third = store.enqueue(BRAIN_C, 'Third job', 'do it')
totals_match('enqueue')
claimed_first = store.claim(first, 'w1')
totals_match('claim')
check('a job was claimed', bool(claimed_first))
store.complete(claimed_first['id'], 'w1', 'the result')
totals_match('complete')
check('one completed event is counted for the brain', store.done_event_count(BRAIN_C) == 1)
store.promote_dependencies(BRAIN_C)
totals_match('promote_dependencies')
claimed_third = store.claim(third, 'w1')
store.block(claimed_third['id'], 'w1', 'needs_input', 'which week?')
totals_match('block')
store.answer(claimed_third['id'], 'this week')
totals_match('answer')
fourth = store.enqueue(BRAIN_C, 'Fourth job', 'do it')
store.move(fourth, 'cancelled')
totals_match('move')
claimed_second = store.claim(second, 'w1')
check('the job whose parent finished was promoted and claimed', bool(claimed_second))
store.cancel_running(second)
totals_match('cancel_running')
store.enqueue_team(BRAIN_C, 'tm_c', 'A team job', 'do it', source_ref='m1')
totals_match('a team job (never counted on the board)')
check(
    'the team job is not in the board totals',
    'team_queued' not in store.board_lists(BRAIN_C)['counts'],
)
run_sql(
    "UPDATE tasks SET updated_at=? WHERE brain_root=? AND status IN ('done','cancelled')",
    (NOW - 10 * DAY, BRAIN_C),
)
archived_count = store.archive_old_terminal(BRAIN_C, 3.0)
totals_match(f'archive_old_terminal ({archived_count} archived)')
check(
    'the finished jobs past the cutoff were archived',
    archived_count >= 2 and store.board_lists(BRAIN_C)['counts'].get('archived') == archived_count,
)
check(
    'the completed event is still counted after its job was archived',
    store.done_event_count(BRAIN_C) == 1,
)
# Writes that do not go through the module.
moved_id = claimed_first['id']
run_sql('UPDATE tasks SET brain_root=? WHERE id=?', (BRAIN_B, moved_id))
totals_match('a job moved to another brain by plain SQL')
check('its completed event moved with it', store.done_event_count(BRAIN_C) == 0)
run_sql("UPDATE tasks SET lane='team' WHERE id=?", (moved_id,))
totals_match('a job moved into the team lane by plain SQL')
db.execute("UPDATE tasks SET lane='', brain_root=? WHERE id=?", (BRAIN_C, moved_id))
db.execute(
    "INSERT INTO task_events(task_id, event_type, created_at) VALUES (?, 'completed', ?)",
    (moved_id, NOW),
)
run_sql(
    "INSERT INTO task_events(task_id, event_type, created_at) VALUES ('t_gone', 'completed', ?)",
    (NOW,),
)
totals_match('events added by plain SQL, one of them for a job that does not exist')
run_sql(
    "UPDATE task_events SET event_type='progress' "
    'WHERE id=(SELECT MAX(id) FROM task_events WHERE task_id=?)',
    (moved_id,),
)
totals_match('an event that stopped being a completed one')
run_sql('DELETE FROM tasks WHERE id=?', (moved_id,))  # its events stay behind
totals_match('a job deleted with its events left behind')
run_sql('DELETE FROM task_events WHERE task_id=?', (moved_id,))
totals_match('those events deleted afterwards')
purged = store.purge_terminal(BRAIN_A, statuses=('archived', 'cancelled'))
totals_match(f'purge_terminal ({purged} jobs)')
check(
    'the fingerprint follows the purge', store.board_rev(BRAIN_A) == reference_fingerprint(BRAIN_A)
)
cleared = store.clear_board(BRAIN_B)
totals_match(f'clear_board ({cleared} jobs)')
check(
    'list_tasks after the clear is the old list',
    ids(store.list_tasks(BRAIN_B, True, 5000)) == reference_list(BRAIN_B, True, 5000),
)

# Fallen behind, then rebuilt at the next open.
store.close()
direct = sqlite3.connect(str(KANBAN_DB))
direct.execute('DROP TRIGGER board_counts_ins')
direct.execute(
    'INSERT INTO tasks (id, brain_root, title, normalized_title, created_at, updated_at) '
    "VALUES ('t_raw', ?, 'x', 'x', 1, 1)",
    (BRAIN_C,),
)
direct.commit()
direct.close()
store = task_store.TaskStore(KANBAN_DB)
db = store._db
totals_match('a start that found a trigger missing (rebuilt)')
check('a second start leaves the totals alone', store._board_count_schema() is False)
db.execute("UPDATE board_counts SET n=n+5 WHERE brain_root=? AND status='archived'", (BRAIN_A,))
run_sql("INSERT INTO board_counts VALUES ('ghost', 'done', 4)")
check('totals that no longer add up are rebuilt', store._board_count_schema() is True)
db.commit()
totals_match('that rebuild')

# ---- 3. the work does not grow with the history ----
print('\n3. the cost does not follow the finished jobs')


def vm_steps(action):
    """Thousands of SQLite virtual-machine steps spent inside `action`."""
    ticks = [0]

    def tick():
        ticks[0] += 1
        return 0

    db.set_progress_handler(tick, 1000)
    try:
        action()
    finally:
        db.set_progress_handler(None, 0)
    return ticks[0]


BRAIN_D = brain('d')
store.ensure_board(BRAIN_D)


def add_archived(count, first_number):
    rows = [
        (
            f't_old{first_number + n:07d}',
            BRAIN_D,
            f'Old job {first_number + n}',
            f'old job {first_number + n}',
            NOW - DAY * 200 + first_number + n,
            NOW - DAY * 100 + first_number + n,
        )
        for n in range(count)
    ]
    db.executemany(
        'INSERT INTO tasks (id, brain_root, title, normalized_title, priority, status, created_by, '
        "created_at, updated_at) VALUES (?, ?, ?, ?, 2, 'archived', 'loop:x', ?, ?)",
        rows,
    )
    db.commit()


for n in range(60):
    store.enqueue(BRAIN_D, f'Open job number {n}', 'do it', dedupe_title=False)
first_25 = db.execute('SELECT id FROM tasks WHERE brain_root=? LIMIT 25', (BRAIN_D,)).fetchall()
for (job_id,) in first_25:
    store.move(job_id, 'done')
add_archived(5000, 0)
READS = {
    'the fingerprint': lambda: store.board_rev(BRAIN_D),
    'the board lists': lambda: store.board_lists(BRAIN_D, history_limit=20),
    'health': lambda: store.health(BRAIN_D),
    'the hint scan': lambda: store.repeat_hints(BRAIN_D),
    'the jobs still shown': lambda: store.list_tasks(BRAIN_D),
    'the open job texts': lambda: store.open_task_texts(),
    'a new job (the title check)': lambda: store.enqueue(BRAIN_D, f'Fresh job {time.time()}', 'x'),
    'the archive pass': lambda: store.archive_old_terminal(BRAIN_D, 3.0),
}
cost_small = {name: vm_steps(action) for name, action in READS.items()}
fingerprint_before = store.board_rev(BRAIN_D)
add_archived(15000, 5000)
cost_large = {name: vm_steps(action) for name, action in READS.items()}
for name in READS:
    check(
        f'{name}: no more work with four times the archived jobs '
        f'({cost_small[name]}k -> {cost_large[name]}k steps)',
        cost_large[name] <= cost_small[name] + 3,
    )
check(
    'the fingerprint did change when jobs were added',
    store.board_rev(BRAIN_D) != fingerprint_before
    and store.board_rev(BRAIN_D) == reference_fingerprint(BRAIN_D),
)
title_check_plan = ' '.join(
    row[3]
    for row in db.execute(
        'EXPLAIN QUERY PLAN SELECT id FROM tasks INDEXED BY idx_tasks_board_status '
        "WHERE brain_root=? AND normalized_title=? AND lane<>'team' AND status IN ('todo','triage') "
        'ORDER BY created_at LIMIT 1',
        (BRAIN_D, 'x'),
    ).fetchall()
)
check(
    'the title check stays on the status index',
    'idx_tasks_board_status' in title_check_plan,
    title_check_plan,
)

# ---- 4. the mirror file ----
print('\n4. the mirror file is the same document')


class FileWriter:
    @staticmethod
    def atomic_write_text(path, text):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text, encoding='utf-8')


feature = tasks.TasksFeature.__new__(tasks.TasksFeature)
feature.store = store
feature.deps = FileWriter()
feature._legacy_path = lambda root: Path(root) / 'Naota' / 'kanban.json'


def mirror_of(root):
    return (Path(root) / 'Naota' / 'kanban.json').read_text(encoding='utf-8')


def reference_log(job_ids):
    """The mirror's log lines as they used to be built from whole events (list_events_bulk)."""
    events = store.list_events_bulk(job_ids, 20)

    def line(event):
        stamp = time.localtime(float(event.get('created_at') or 0))
        message = event.get('message') or event.get('event_type') or ''
        return {'ts': time.strftime('%Y-%m-%d %H:%M', stamp), 'msg': message}

    return {job_id: [line(event) for event in events.get(job_id, [])] for job_id in job_ids}


# A board under the mirror limit: every job, as list_tasks returns them.
feature._snapshot_locked(BRAIN_A)
mirror_text = mirror_of(BRAIN_A)
mirror = json.loads(mirror_text)
check(
    'the mirror parses, with the same keys in the same order',
    list(mirror) == ['schema', 'source', 'orchestration', 'tasks', 'updated']
    and mirror['schema'] == 2
    and mirror['source'] == 'kanban.sqlite3'
    and isinstance(mirror['updated'], float),
)
expected_jobs = store.list_tasks(BRAIN_A, include_archived=True, limit=5000)
check(
    'it holds the jobs list_tasks returns, in that order, each with its log',
    ids(mirror['tasks']) == ids(expected_jobs)
    and len(expected_jobs) > 500
    and all('log' in job and 'normalized_title' not in job for job in mirror['tasks']),
)
check('one job per line', len(mirror_text.splitlines()) == len(mirror['tasks']) + 2)
expected_logs = reference_log(ids(expected_jobs))
check(
    "each job's log lines are the ones built from whole events",
    all(job['log'] == expected_logs[job['id']] for job in mirror['tasks'])
    and sum(len(job['log']) for job in mirror['tasks']) > len(expected_jobs),
)
without_log = [
    {key: value for key, value in job.items() if key != 'log'} for job in mirror['tasks']
]
listed_plain = [
    {key: value for key, value in job.items() if key != 'normalized_title'} for job in expected_jobs
]
check(
    'apart from the log, each job is the job list_tasks returns',
    without_log == json.loads(json.dumps(listed_plain)),
)

# A board with more jobs than the mirror holds. Ordering by priority then age then gives the
# OLDEST jobs, so a brain with a long history mirrored thousands of archived jobs and none of the
# work at hand. It now holds every job not archived and fills the rest with the most recently
# archived ones.
feature.MIRROR_LIMIT = 300
feature._snapshot_locked(BRAIN_D)
large_mirror = json.loads(mirror_of(BRAIN_D))
mirrored = ids(large_mirror['tasks'])
not_archived = ids(store.list_tasks(BRAIN_D, include_archived=False, limit=300))
latest_archived = [
    row[0]
    for row in db.execute(
        "SELECT id FROM tasks WHERE brain_root=? AND status='archived' AND lane<>'team' "
        'ORDER BY updated_at DESC LIMIT ?',
        (BRAIN_D, 300 - len(not_archived)),
    ).fetchall()
]
check(
    'a board past the limit: the mirror is full, and no larger',
    len(mirrored) == 300 == len(set(mirrored)),
)
check(
    'it holds every job not archived',
    0 < len(not_archived) < 300 and set(not_archived) <= set(mirrored),
)
check(
    'and fills the rest with the most recently archived jobs',
    set(mirrored) - set(not_archived) == set(latest_archived),
)
order_keys = [(job['priority'], job['created_at']) for job in large_mirror['tasks']]
check('still by priority, then age', order_keys == sorted(order_keys))
check(
    'the oldest jobs of the board, which the list by age starts with, are not what it holds',
    mirrored != ids(store.list_tasks(BRAIN_D, include_archived=True, limit=300)),
)
feature.MIRROR_LIMIT = 2
feature._snapshot_locked(BRAIN_D)
check(
    'a limit below the jobs not archived keeps the first of those, as the board orders them',
    ids(json.loads(mirror_of(BRAIN_D))['tasks']) == not_archived[:2],
)
del feature.MIRROR_LIMIT

# ---- 5. a team is read once for all its members ----
print('\n5. the jobs of every assistant: one read per team')
teams = team_store.TeamStore(state_dir / 'team.sqlite3')
TEAM_BRAIN = BRAIN_C
MEMBERS = [('ag_1', 'one'), ('ag_2', 'two'), ('ag_3', 'three')]
STEP_KINDS = ('plan', 'work', 'help')
team_ids = []
for team_number in range(4):
    team = teams.create_team(
        TEAM_BRAIN,
        f'Team {team_number}',
        '',
        f'sess{team_number}',
        members=MEMBERS[: 2 + team_number % 2],
        leader_key='ag_1',
    )
    team_ids.append(team['team_id'])
    for job_number in range(6):
        job_id, _ = store.enqueue_team(
            TEAM_BRAIN,
            team['team_id'],
            f'Team {team_number} job {job_number}',
            'do it',
            source_ref=f'm{team_number}{job_number}',
            assignee_key=MEMBERS[job_number % 2][0],
            coordinator_key='ag_1',
        )
        for seq, kind in enumerate(STEP_KINDS[: 1 + job_number % 3]):
            member_key = MEMBERS[(job_number + seq) % 3][0]
            teams.add_step(job_id, team['team_id'], kind, member_key, 1, 'b', [])
        if job_number < 3:
            picked = store.claim_team_next(team['team_id'], 'w', max_running=None)
            if picked and job_number < 2:
                store.team_finish(picked['id'], 'done')
team_job_ids = [
    row[0]
    for row in db.execute(
        "SELECT id FROM tasks WHERE lane='team' AND brain_root=?", (TEAM_BRAIN,)
    ).fetchall()
]
bulk_steps = teams.steps_of(team_job_ids + ['t_none', team_job_ids[0]])
check(
    'steps_of returns for each job what steps returns, in order',
    all(bulk_steps[job_id] == teams.steps(job_id) for job_id in team_job_ids)
    and bulk_steps['t_none'] == []
    and sum(map(len, bulk_steps.values())) > 20,
)


class CallCounter:
    """Wraps a store and counts calls per method name."""

    def __init__(self, wrapped):
        self.wrapped = wrapped
        self.calls = {}

    def __getattr__(self, name):
        method = getattr(self.wrapped, name)

        def counted(*args, **kwargs):
            self.calls[name] = self.calls.get(name, 0) + 1
            return method(*args, **kwargs)

        return counted


ASSISTANTS = {'one': 'ag_1', 'two': 'ag_2', 'three': 'ag_3'}


def jobs_page(key, slug, team_source, task_source, **extra):
    return agent_jobs.collect(
        key,
        slug,
        TEAM_BRAIN,
        teams=team_source,
        tasks=task_source,
        limit=100,
        resolve=False,
        now=NOW,
        **extra,
    )


separate = {slug: jobs_page(key, slug, teams, store) for slug, key in ASSISTANTS.items()}
counted_teams, counted_tasks = CallCounter(teams), CallCounter(store)
shared_memo = {}
together = {
    slug: jobs_page(key, slug, counted_teams, counted_tasks, team_memo=shared_memo)
    for slug, key in ASSISTANTS.items()
}
check(
    'the jobs of each assistant are the same with the shared read',
    separate == together and sum(page['total'] for page in separate.values()) > 20,
    {slug: (separate[slug]['total'], together[slug]['total']) for slug in ASSISTANTS},
)
check(
    "each team's queue and history were read once, not once per member",
    counted_tasks.calls.get('team_queue') == len(team_ids)
    and counted_tasks.calls.get('team_history') == len(team_ids),
    counted_tasks.calls,
)
check(
    'the steps of every job of every team came in one read, not one per team or per job',
    counted_teams.calls.get('steps_of') == 1 and 'steps' not in counted_teams.calls,
    counted_teams.calls,
)
active = agent_jobs.active_counts(ASSISTANTS, TEAM_BRAIN, teams=teams, tasks=store, now=NOW)
ACTIVE_KEYS = ('running', 'needs_you', 'waiting')
expected_active = {}
for slug, key in ASSISTANTS.items():
    page_counts = agent_jobs.collect(
        key,
        slug,
        TEAM_BRAIN,
        teams=teams,
        tasks=store,
        history=False,
        limit=1,
        resolve=False,
        done_since=NOW - agent_jobs.DONE_FRESH,
        kanban_rows=[],
    )['counts']
    if any(page_counts[name] for name in (*ACTIVE_KEYS, 'done')):
        expected_active[slug] = {name: page_counts[name] for name in ACTIVE_KEYS}
reported_active = {
    slug: {name: numbers[name] for name in ACTIVE_KEYS} for slug, numbers in active.items()
}
check(
    'active_counts gives each assistant the counts of its own page',
    reported_active == expected_active and expected_active,
    (active, expected_active),
)


class WithoutBulkRead:
    """A team store lacking the bulk read (an older stand-in): the per-job read still serves."""

    def __init__(self, wrapped):
        self.wrapped = wrapped

    def __getattr__(self, name):
        if name == 'steps_of':
            raise AttributeError(name)
        return getattr(self.wrapped, name)


check(
    'a team store that only has the per-job read gives the same jobs',
    jobs_page('ag_1', 'one', WithoutBulkRead(teams), store) == separate['one'],
)

# ---- 6. the team search ----
print('\n6. the team search')
session_store = sessions.SessionStore(os.environ['NAOTA_SESSIONS_DB'])


def reference_fold(text):
    decomposed = unicodedata.normalize('NFD', str(text or ''))
    stripped = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    return stripped.replace('đ', 'd').replace('Đ', 'D').casefold()


PAGE_FIRST = 'SELECT id, content FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?'
PAGE_NEXT = (
    'SELECT id, content FROM messages WHERE session_id = ? AND id < ? ORDER BY id DESC LIMIT ?'
)


def reference_search(session_id, query, limit=50, scan_max=20000, batch=2000):
    """The search as it used to be: a walk by id, every message folded for every word."""
    words = [word for word in reference_fold(query).split() if word]
    if not words:
        return []
    wanted = max(1, min(int(limit), 200))
    hits, cursor, scanned = [], None, 0
    connection = sqlite3.connect(os.environ['NAOTA_SESSIONS_DB'])
    while len(hits) < wanted and scanned < scan_max:
        size = max(1, min(int(batch), int(scan_max) - scanned))
        if cursor is None:
            page = connection.execute(PAGE_FIRST, (session_id, size)).fetchall()
        else:
            page = connection.execute(PAGE_NEXT, (session_id, cursor, size)).fetchall()
        if not page:
            break
        for message_id, content in page:
            if all(word in reference_fold(content or '') for word in words):
                hits.append(int(message_id))
                if len(hits) >= wanted:
                    break
        scanned += len(page)
        cursor = int(page[-1][0])
    connection.close()
    return hits


def random_character():
    """One character from a spread of scripts. The draws run in a fixed order for the seed."""
    latin = rng.randint(32, 0x24F)
    combining = rng.randint(0x300, 0x36F)
    vietnamese = rng.randint(0x1E00, 0x1EFF)
    other_scripts = rng.randint(0x590, 0xFFF)
    hangul = rng.randint(0xAC00, 0xD7A3)
    astral_or_ascii = rng.randint(0x10000, 0x1FFFF) if rng.random() < 0.2 else rng.randint(97, 122)
    variation_or_space = rng.randint(0xE0100, 0xE01EF) if rng.random() < 0.05 else 32
    pool = [
        latin,
        combining,
        vietnamese,
        other_scripts,
        hangul,
        astral_or_ascii,
        variation_or_space,
    ]
    return chr(rng.choice(pool))


def random_text():
    length = rng.randint(1, 50)
    return ''.join(random_character() for _ in range(length))


fold_samples = [
    '',
    None,
    123,
    'abc DEF',
    'Việt Nam ĐẶNG đường',
    'é ấ ß İ straße',
    'tiếng Việṭ̀ 😀 ｆｕｌｌ',
    '́ͅa-]\\^',
    'a\U000e0100b\U0001e130c',
    '한국어 कि',
    'x́\U0001f600ỳ',
]
fold_samples += [random_text() for _ in range(3000)]
mismatched = [
    sample
    for sample in fold_samples
    if sessions.SessionStore.fold_text(sample) != reference_fold(sample)
]
check(
    f'fold_text gives the old result on {len(fold_samples)} texts '
    '(accents, other scripts, emoji, marks past the BMP)',
    not mismatched,
    repr(mismatched[:2]),
)

CHAT_WORDS = [
    'doanh thu',
    'quảng cáo',
    'khách hàng',
    'Đơn hàng',
    'báo cáo',
    'tuần này',
    'ngân sách',
    'Zalo',
    'kế hoạch',
    '😀',
]
searched = session_store.create_session(brain='brain', channel='team:tm_s', title='Search')
neighbour = session_store.create_session(brain='brain', channel='team:tm_o', title='Other')
for n in range(900):
    word_count = rng.randint(2, 7)
    text = ' '.join(rng.choice(CHAT_WORDS) for _ in range(word_count))
    if n % 50 == 0:
        text += f' mã{n}'
    from_agent = bool(n % 3)
    session_store.append_team_message(
        searched,
        'assistant' if from_agent else 'user',
        text,
        author_kind='agent' if from_agent else 'owner',
        author_ref='ag_1' if from_agent else '',
    )
    if n % 4 == 0:
        session_store.append_team_message(
            neighbour, 'user', 'doanh thu ' + text, author_kind='owner'
        )

QUERIES = (
    'doanh thu',
    'DOANH THU',
    'don hang',
    'đơn hàng zalo',
    'bao cao tuan nay ngan sach',
    'mã50',
    'ma50',
    '😀 zalo',
    'khongcotunay',
    'ke hoach quang cao khach hang',
    '   ',
    'z',
)
SEARCH_SHAPES = ((50, 20000, 2000), (5, 20000, 7), (200, 300, 64), (3, 10, 4))
for query in QUERIES:
    mismatch = None
    for limit, scan, batch in SEARCH_SHAPES:
        found = ids(
            session_store.team_search(searched, query, limit=limit, scan_max=scan, batch=batch)
        )
        expected = reference_search(searched, query, limit=limit, scan_max=scan, batch=batch)
        if found != expected:
            mismatch = (limit, scan, batch, found, expected)
            break
    if mismatch:
        limit, scan, batch, found, expected = mismatch
        check(
            f'search {query!r} (limit {limit}, scan {scan}, batch {batch}) returns the old hits '
            'in the old order',
            False,
            (found[:5], expected[:5]),
        )
    else:
        check(f'search {query!r} returns the old hits in the old order, under four limits', True)
check('a search finds something', len(session_store.team_search(searched, 'doanh thu')) == 50)
walk_plan = ' '.join(
    row[3]
    for row in sqlite3.connect(os.environ['NAOTA_SESSIONS_DB'])
    .execute(
        'EXPLAIN QUERY PLAN SELECT id, content, ts FROM messages WHERE session_id = ? '
        'AND (ts < ? OR (ts = ? AND id < ?)) ORDER BY ts DESC, id DESC LIMIT ?',
        (searched, 1.0, 1.0, 1, 10),
    )
    .fetchall()
)
check(
    'a batch of the walk follows the index, with no sort of the whole chat',
    'idx_messages_session' in walk_plan and 'TEMP B-TREE' not in walk_plan,
    walk_plan,
)

print()
if failed:
    print(f'{len(failed)} FAILED:')
    for label in failed:
        print('  - ' + label)
    sys.exit(1)
print('ALL OK')
