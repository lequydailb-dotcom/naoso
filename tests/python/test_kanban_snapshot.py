"""Kanban snapshot: no more N+1 queries, and off the event loop without the
mirror file going stale.

    python tests/run.py kanban_snapshot     (no network)

Background: _snapshot fetched list_tasks(limit=5000) and then called
list_events once PER task (the classic N+1), serialised everything and wrote
the file, all synchronously on the event loop. That runs after every queued job,
every finished worker, every 5-second sweep and inside ten async route
handlers. Boards were empty at the time so nobody noticed, but the cost grows
linearly up to the 5000 cap.

This test pins two goals that pull against each other:
- FAST: one query instead of N, and the event loop is never held.
- CORRECT: once the work moves to a thread, two snapshots running side by side
  could finish in the wrong order and leave an outdated mirror behind. That is
  why there is a per-brain lock, and the test has to prove the lock works.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-kbsnap-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from tasks import TasksDeps  # noqa: E402
from tasks import TasksFeature  # noqa: E402

failed_labels = []


def verify(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-kbsnap-brain-'))
BRAIN_DIR = WORK_DIR / 'Brain X'
BRAIN_DIR.mkdir(parents=True, exist_ok=True)


def _write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def _empty_workflow_stream(*_args, **_kwargs):
    if False:
        yield {}


feature = TasksFeature(
    TasksDeps(
        brain_root=lambda vault: str(BRAIN_DIR),
        atomic_write_text=_write_file,
        execute_workflow=_empty_workflow_stream,
        workflows_dir=lambda name: BRAIN_DIR / 'workflows',
        build_system_prompt=lambda name: 'system',
        aux_model=lambda: None,
        safe_tools=['Read'],
        state_dir=WORK_DIR / 'state',
        scheduler_brains=lambda: [str(BRAIN_DIR)],
    )
)
store = feature.store
BRAIN_ROOT = str(BRAIN_DIR.resolve())

# Fill a board: many jobs, each with a few log lines -------------------------
TASK_COUNT = 120
NOTES_PER_TASK = 5
task_ids = []
for number in range(TASK_COUNT):
    # Positional arguments on purpose, as the older callers pass them.
    task_id = store.enqueue(
        BRAIN_ROOT,
        f'Việc {number}',
        f'làm việc {number}',
        'auto',
        2,
        None,
        False,
        'user',
        '',
        'auto',
        'auto',
        '',
        'todo',
    )
    task_ids.append(task_id)
    for note in range(NOTES_PER_TASK):
        store._event(task_id, 'note', f'ghi chú {number}-{note}')

all_tasks = store.list_tasks(BRAIN_ROOT, include_archived=True, limit=5000)
verify(f'board holds {TASK_COUNT} jobs', len(all_tasks) == TASK_COUNT)

# 1. The bulk read matches the one-by-one read exactly ------------------------
bulk_events = store.list_events_bulk(task_ids, 20)
mismatched = [tid for tid in task_ids if bulk_events.get(tid) != store.list_events(tid, 20)]
verify(
    f'bulk read equals single reads for all {TASK_COUNT} jobs'
    + (f' ({len(mismatched)} DIFFER)' if mismatched else ''),
    not mismatched,
)

# 2. The per-job cap holds and order stays oldest -> newest -------------------
capped = store.list_events_bulk(task_ids[:3], 2)
verify(
    'a cap of 2 events per job is respected', all(len(events) == 2 for events in capped.values())
)
capped_messages = [event['message'] for event in capped[task_ids[0]]]
single_messages = [event['message'] for event in store.list_events(task_ids[0], 2)]
verify(
    'events per job run oldest -> newest, as list_events does', capped_messages == single_messages
)

# 3. Batching: still right past 500 ids in one call --------------------------
many_ids = task_ids * 6  # 720 ids with repeats, forcing several batches
many_events = store.list_events_bulk(many_ids, 20)
distinct_count = len(set(many_ids))
verify(
    f'past 500 ids every key is returned ({len(many_events)} keys for {distinct_count} distinct ids)',
    len(many_events) == distinct_count,
)
verify(
    'an unknown id comes back with an empty list rather than missing',
    store.list_events_bulk(['khong-co-that'], 20) == {'khong-co-that': []},
)
verify('an empty id list gives an empty dict', store.list_events_bulk([], 20) == {})

# 4. Count the queries: the N+1 must be gone ---------------------------------
# sqlite3.Connection.execute is read-only and cannot be patched. The trace
# callback is the more honest gauge anyway: it sees every statement the engine
# actually runs.
event_queries = {'count': 0}


def count_event_queries(sql):
    if 'task_events' in sql:
        event_queries['count'] += 1


store._db.set_trace_callback(count_event_queries)
try:
    event_queries['count'] = 0
    feature._snapshot(BRAIN_ROOT)
    queries_used = event_queries['count']
finally:
    store._db.set_trace_callback(None)
verify(
    f'one snapshot of {TASK_COUNT} jobs costs {queries_used} task_events queries'
    f' (it used to be {TASK_COUNT})',
    queries_used <= 2,
)

# 5. The mirror file has the right content -----------------------------------
mirror = json.loads((BRAIN_DIR / 'Naota' / 'kanban.json').read_text(encoding='utf-8'))
verify(f'the mirror lists all {TASK_COUNT} jobs', len(mirror['tasks']) == TASK_COUNT)
jobs_with_log = [job for job in mirror['tasks'] if job.get('log')]
verify(
    f'every job carries its log in the mirror ({len(jobs_with_log)}/{TASK_COUNT})',
    len(jobs_with_log) == TASK_COUNT,
)
verify(
    f"each job keeps {NOTES_PER_TASK + 1} log lines ({NOTES_PER_TASK} notes + the 'created' from enqueue)",
    all(len(job['log']) == NOTES_PER_TASK + 1 for job in mirror['tasks']),
)


# 6. _asnapshot leaves the event loop free -----------------------------------
async def worst_loop_lag_ms(take_snapshot):
    """Run a 5 ms heartbeat while `take_snapshot` runs; return its worst delay."""
    delays = []

    async def heartbeat():
        while True:
            started = time.perf_counter()
            await asyncio.sleep(0.005)
            delays.append((time.perf_counter() - started) * 1000)

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.05)
    await take_snapshot()
    # Give the loop a turn before cancelling. A synchronous call has no await
    # inside, so the heartbeat can only record its delay AFTER the loop resumes;
    # cancelling at once would drop the very sample we need and both paths
    # would pass, making the test meaningless.
    await asyncio.sleep(0.02)
    beat.cancel()
    try:
        await beat
    except asyncio.CancelledError:
        pass
    return max(delays) if delays else 0.0


async def threaded_path():
    return await feature._asnapshot(BRAIN_ROOT)


async def blocking_path():
    # What the code did before the fix: run straight on the loop.
    return feature._snapshot(BRAIN_ROOT)


# Make the WRITE step slow in a fixed, predictable way instead of hoping 120
# jobs are heavy enough. An earlier version relied on a relative threshold and
# went red on CI: the runner was fast, a snapshot took 20 ms, and there was no
# margin left to tell the paths apart. How heavy real work is depends on the
# machine; a sleep does not.
FORCED_WRITE_DELAY = 0.15
real_write = feature.deps.atomic_write_text


def slow_write(path, text):
    time.sleep(FORCED_WRITE_DELAY)  # pretend the disk is slow or the board is huge
    real_write(path, text)


try:
    feature.deps.atomic_write_text = slow_write
    threaded_lag = asyncio.run(worst_loop_lag_ms(threaded_path))
    blocking_lag = asyncio.run(worst_loop_lag_ms(blocking_path))
finally:
    feature.deps.atomic_write_text = real_write

delay_ms = FORCED_WRITE_DELAY * 1000
print(
    f'     (each write takes {delay_ms:.0f} ms | heartbeat lag: via to_thread '
    f'{threaded_lag:.0f} ms, called on the loop {blocking_lag:.0f} ms)'
)
# Control check: without it a small number above could just mean the work was
# too light, not that the code is right.
verify(
    f'the measurement has teeth: calling on the loop blocks it >= {delay_ms:.0f} ms'
    f' ({blocking_lag:.0f} ms)',
    blocking_lag >= delay_ms,
)
# The bar is set relative to the blocking path, not as a fixed number. This
# test was once wrongly red in each direction. With a relative bar and no forced
# sleep, a fast runner made both paths look alike and nothing was measured (the
# forced delay above fixes that). With a fixed 75 ms bar, a machine busy running
# the whole suite delayed the heartbeat through CPU contention rather than a
# blocked loop: 133 ms was measured and CI failed although nothing was wrong.
# Comparing with `blocking_lag` cures both. The forced sleep guarantees a margin,
# and under heavy load BOTH numbers grow, so their ratio still answers the one
# question that matters: does the real path release the loop? The control check
# already ensures blocking_lag >= 150 ms, so this ratio is never empty.
verify(
    f'the real path does NOT block the loop even though each write takes {delay_ms:.0f} ms'
    f' ({threaded_lag:.0f} ms, must stay under half the blocking path {blocking_lag / 2:.0f} ms)',
    threaded_lag < blocking_lag / 2,
)

# 7. Concurrent snapshots run one after another, never overlapping ------------
overlap = {'running': 0, 'peak': 0}
real_snapshot = feature._snapshot


def slow_snapshot(root):
    overlap['running'] += 1
    overlap['peak'] = max(overlap['peak'], overlap['running'])
    time.sleep(0.05)
    real_snapshot(root)
    overlap['running'] -= 1


async def fire_six_at_once():
    feature._snapshot = slow_snapshot
    try:
        await asyncio.gather(*(feature._asnapshot(BRAIN_ROOT) for _ in range(6)))
    finally:
        feature._snapshot = real_snapshot


asyncio.run(fire_six_at_once())
verify(
    f"6 simultaneous snapshots run strictly one at a time (peak {overlap['peak']})",
    overlap['peak'] == 1,
)

# 8. Different brains do not wait on each other (one lock per brain) ----------
SECOND_BRAIN_DIR = WORK_DIR / 'Brain Y'
SECOND_BRAIN_DIR.mkdir(parents=True, exist_ok=True)
SECOND_BRAIN_ROOT = str(SECOND_BRAIN_DIR.resolve())
feature._snap_locks.clear()
asyncio.run(feature._asnapshot(BRAIN_ROOT))
asyncio.run(feature._asnapshot(SECOND_BRAIN_ROOT))
verify('each brain gets its own lock', set(feature._snap_locks) == {BRAIN_ROOT, SECOND_BRAIN_ROOT})

print()
if failed_labels:
    print(f'FAIL {len(failed_labels)} test: ' + ', '.join(failed_labels))
    sys.exit(1)
print('TẤT CẢ PASS')
