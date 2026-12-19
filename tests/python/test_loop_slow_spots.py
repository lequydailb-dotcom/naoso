"""Brief event-loop stalls are detected, and the Kanban dispatcher no longer causes them.

Run with `python tests/run.py loop_slow_spots`.

The owner noticed that opening pages and switching from one conversation's history to another
lagged by several seconds ("load các trang, load lịch sử chuyển từ hội thoại này sang hội
thoại khác bị delay mấy giây"). On a test server the Kanban dispatcher, which runs every 5 s
and on every wake-up, wrote SQLite on the event loop; whenever another writer held the Kanban
file the whole server stalled for 0.3-1.2 s, and a 7 ms request took 1.2 s. Reading Claude
Code's model list (a scan of its 200 MB binary) stalled it for 3 s. loop_watch only reported
stalls of 2 s and up.

Pinned here:
  1. a 0.5 s stall is recorded by loop_watch as a slow spot named after the Naota function the
     loop was stuck in, not as a 2 s incident, and GET /health/loop shows it;
  2. a dispatcher pass, the 30-second tick and the nudge route do their Kanban reads and
     writes away from the loop thread;
  3. the updater and /voice/options read Claude Code's model list in a worker thread.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import asyncio
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-slowspots-'))
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import loop_watch  # noqa: E402
from tasks import TasksDeps  # noqa: E402
from tasks import TasksFeature  # noqa: E402

REPO = _paths.ROOT
failures = []


def check(label, passed, detail=''):
    tail = '  ' + str(detail)[:400] if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


def block_after(text, marker):
    """The text following `marker` up to the next pair of blank lines."""
    _, after = text.split(marker, 1)
    return after.split('\n\n\n', 1)[0]


def read_server(file_name):
    return (_paths.SERVER / file_name).read_text(encoding='utf-8')


# Part 1: a short stall shows up as a named slow spot.
def block_the_loop():
    time.sleep(0.5)  # blocking work on the loop, below the incident threshold


async def stall_twice():
    loop_watch.start()
    for pause in (0.2, 0.3):
        await asyncio.sleep(pause)
        block_the_loop()
    await asyncio.sleep(0.3)
    return loop_watch.report()


report = asyncio.run(stall_twice())
top = report.get('slow_top') or []
worst = top[0] if top else {}
latest = report.get('slow_recent') or []
check(
    'the report carries the slow-spot threshold', report.get('slow_s') == loop_watch.SLOW_S, report
)
check(
    'a 0.5 s freeze is not a 2 s incident',
    report.get('incidents') == [],
    report.get('incidents'),
)
check(
    'both freezes are counted against one place',
    len(top) == 1 and worst.get('count') == 2,
    top,
)
check(
    'the place names the function the loop was stuck in',
    'block_the_loop' in worst.get('where', ''),
    worst,
)
check(
    'its time is measured',
    0.4 <= worst.get('max_s', 0) <= 1.0 and worst.get('total_s', 0) >= 0.8,
    worst,
)
check(
    'a sample stack comes with it',
    any('block_the_loop' in frame for frame in worst.get('stack', [])),
    worst,
)
check(
    'the latest freezes are listed newest first',
    len(latest) == 2 and latest[0]['at'] >= latest[1]['at'],
    report.get('slow_recent'),
)

# Part 2: the Kanban dispatcher keeps its store work off the loop thread.
WORK = Path(tempfile.mkdtemp(prefix='naota-slowspots-brain-'))
BRAIN = WORK / 'Brain X'
BRAIN.mkdir(parents=True, exist_ok=True)


def save_text(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def empty_workflow(*args, **kwargs):
    return
    yield {}


feature = TasksFeature(
    TasksDeps(
        brain_root=lambda name: str(BRAIN),
        atomic_write_text=save_text,
        execute_workflow=empty_workflow,
        workflows_dir=lambda brain: BRAIN / 'workflows',
        build_system_prompt=lambda brain: 'system',
        aux_model=lambda: None,
        safe_tools=['Read'],
        state_dir=WORK / 'state',
        scheduler_brains=lambda: [str(BRAIN)],
    )
)

WATCHED = (
    'reclaim_stale',
    'promote_dependencies',
    'archive_old_terminal',
    'board_mode',
    'next_candidate',
)
calling_threads = {}  # store method name -> ids of the threads that called it


def watch(method_name):
    wrapped = getattr(feature.store, method_name)

    def note_thread(*args, **kwargs):
        calling_threads.setdefault(method_name, set()).add(threading.get_ident())
        return wrapped(*args, **kwargs)

    setattr(feature.store, method_name, note_thread)


for method_name in WATCHED:
    watch(method_name)


def take_calls():
    """Return what was recorded so far and start a new recording."""
    recorded = {name: set(ids) for name, ids in calling_threads.items()}
    calling_threads.clear()
    return recorded


async def pass_then_tick():
    loop_thread = threading.get_ident()
    await feature._dispatch_available()
    in_pass = take_calls()
    await feature.tick([str(BRAIN)])
    in_tick = take_calls()
    return loop_thread, in_pass, in_tick


def never_on(thread_id, recorded):
    return not any(thread_id in ids for ids in recorded.values())


loop_thread, in_pass, in_tick = asyncio.run(pass_then_tick())
check(
    'a dispatcher pass reaches the store',
    {'reclaim_stale', 'board_mode'} <= set(in_pass),
    in_pass,
)
check(
    'a dispatcher pass never touches the store on the loop thread',
    never_on(loop_thread, in_pass),
    in_pass,
)
check(
    'the 30-second tick does its housekeeping off the loop thread',
    'reclaim_stale' in in_tick and never_on(loop_thread, in_tick),
    in_tick,
)

tasks_py = read_server('tasks.py')
TASKS_OFF_LOOP = (
    ('claiming a job runs in a worker thread', 'leased = await asyncio.to_thread(take_lease)'),
    (
        'the heartbeat writes in a worker thread',
        'await asyncio.to_thread(self.store.heartbeat, job_id, holder, LEASE_SECONDS)',
    ),
    ('the nudge route scans in a worker thread', 'pick = await asyncio.to_thread(next_job)'),
    ("a finished job's snapshot leaves the loop", 'create_task(self._asnapshot(board))'),
)
for label, snippet in TASKS_OFF_LOOP:
    check(label, snippet in tasks_py)

# Part 3: reading Claude Code's model list.
main_py = read_server('main.py')
claude_updater = block_after(main_py, 'async def _cap_nhat_claude')
check(
    'the Claude updater reads the model list in a worker thread',
    'await asyncio.to_thread(claude_cli.list_models)' in claude_updater
    and 'set(claude_cli.list_models()' not in claude_updater,
    claude_updater[:300],
)
voice_route = block_after(main_py, '@app.get("/voice/options")')
check(
    '/voice/options reads the CLI model lists in a worker thread',
    'asyncio.to_thread(_voice_cli_models)' in voice_route
    and '_models_items(claude_cli.list_models()' not in voice_route
    and '_models_items(grok_cli.list_models()' not in voice_route,
)

for rel_path in ('server/loop_watch.py', 'server/tasks.py', 'tests/python/test_loop_slow_spots.py'):
    content = (REPO / rel_path).read_text(encoding='utf-8')
    check(f'{rel_path} has no long dash', chr(0x2014) not in content and chr(0x2013) not in content)

print()
print(f'FAIL - {len(failures)} check(s)' if failures else 'PASS - test_loop_slow_spots')
raise SystemExit(1 if failures else 0)
