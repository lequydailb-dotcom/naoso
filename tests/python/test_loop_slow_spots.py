"""Short event loop freezes get found, and the Kanban dispatcher no longer causes them.

The owner's report: "load các trang, load lịch sử chuyển từ hội thoại này sang hội thoại khác
bị delay mấy giây". On a test server the Kanban dispatcher (every 5 s and on every wake) wrote
SQLite on the event loop, freezing the whole server for 0.3-1.2 s whenever another writer held
the Kanban file; a 7 ms request took 1.2 s. Claude Code's model list (a scan of its 200 MB
binary) froze it for 3 s. loop_watch reported only freezes of 2 s or longer.

  1. loop_watch records a 0.5 s freeze as a slow spot, named after the Naota function the loop
     was stuck in, without calling it a 2 s incident; GET /health/loop shows it.
  2. A dispatcher pass, the 30 second tick and the nudge route do their Kanban reads and writes
     off the loop thread.
  3. The updater and /voice/options read Claude Code's model list in a worker thread.

    python tests/run.py loop_slow_spots
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-slowspots-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import loop_watch  # noqa: E402
from tasks import TasksDeps, TasksFeature  # noqa: E402

fails = []


def check(label, passed, detail=''):
    note = f'  {str(detail)[:400]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        fails.append(label)


def section(source, opening):
    """The part of `source` after `opening`, up to the next blank double line."""
    return source.split(opening, 1)[1].split('\n\n\n', 1)[0]


def server_source(name):
    return (ROOT / 'server' / name).read_text(encoding='utf-8')


# == 1. A short freeze becomes a named slow spot ==
def stuck_in_here():
    time.sleep(0.5)  # blocking work on the loop, shorter than an incident


async def freeze_twice():
    loop_watch.start()
    await asyncio.sleep(0.2)
    stuck_in_here()
    await asyncio.sleep(0.3)
    stuck_in_here()
    await asyncio.sleep(0.3)
    return loop_watch.report()


report = asyncio.run(freeze_twice())
slowest = report.get('slow_top') or []
spot = slowest[0] if slowest else {}
recent = report.get('slow_recent') or []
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
    len(slowest) == 1 and spot.get('count') == 2,
    slowest,
)
check(
    'the place names the function the loop was stuck in',
    'stuck_in_here' in spot.get('where', ''),
    spot,
)
check(
    'its time is measured',
    0.4 <= spot.get('max_s', 0) <= 1.0 and spot.get('total_s', 0) >= 0.8,
    spot,
)
check(
    'a sample stack comes with it',
    any('stuck_in_here' in frame for frame in spot.get('stack', [])),
    spot,
)
check(
    'the latest freezes are listed newest first',
    len(recent) == 2 and report['slow_recent'][0]['at'] >= report['slow_recent'][1]['at'],
    report.get('slow_recent'),
)

# == 2. The Kanban dispatcher stays off the loop ==
SCRATCH = Path(tempfile.mkdtemp(prefix='naota-slowspots-brain-'))
BRAIN = SCRATCH / 'Brain X'
BRAIN.mkdir(parents=True, exist_ok=True)


def write_text_atomically(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def no_workflow(*_a, **_k):
    if False:
        yield {}


feature = TasksFeature(
    TasksDeps(
        brain_root=lambda v: str(BRAIN),
        atomic_write_text=write_text_atomically,
        execute_workflow=no_workflow,
        workflows_dir=lambda b: BRAIN / 'workflows',
        build_system_prompt=lambda b: 'system',
        aux_model=lambda: None,
        safe_tools=['Read'],
        state_dir=SCRATCH / 'state',
        scheduler_brains=lambda: [str(BRAIN)],
    )
)

# Store method name -> ids of the threads it was called from.
threads_by_method = {}
for method in (
    'reclaim_stale',
    'promote_dependencies',
    'archive_old_terminal',
    'board_mode',
    'next_candidate',
):
    original = getattr(feature.store, method)

    def record_thread(*a, _original=original, _method=method, **k):
        threads_by_method.setdefault(_method, set()).add(threading.get_ident())
        return _original(*a, **k)

    setattr(feature.store, method, record_thread)


def snapshot_and_reset():
    taken = {method: set(ids) for method, ids in threads_by_method.items()}
    threads_by_method.clear()
    return taken


async def dispatch_then_tick():
    loop_thread = threading.get_ident()
    await feature._dispatch_available()
    during_pass = snapshot_and_reset()
    await feature.tick([str(BRAIN)])
    during_tick = snapshot_and_reset()
    return loop_thread, during_pass, during_tick


def off_loop(loop_thread, seen):
    return all(loop_thread not in ids for ids in seen.values())


loop_thread, during_pass, during_tick = asyncio.run(dispatch_then_tick())
check(
    'a dispatcher pass reaches the store',
    {'reclaim_stale', 'board_mode'} <= set(during_pass),
    during_pass,
)
check(
    'a dispatcher pass never touches the store on the loop thread',
    off_loop(loop_thread, during_pass),
    during_pass,
)
check(
    'the 30-second tick does its housekeeping off the loop thread',
    'reclaim_stale' in during_tick and off_loop(loop_thread, during_tick),
    during_tick,
)

tasks_source = server_source('tasks.py')
for label, expected in (
    ('claiming a job runs in a worker thread', 'leased = await asyncio.to_thread(take_lease)'),
    (
        'the heartbeat writes in a worker thread',
        'await asyncio.to_thread(self.store.heartbeat, job_id, holder, LEASE_SECONDS)',
    ),
    ('the nudge route scans in a worker thread', 'pick = await asyncio.to_thread(next_job)'),
    ("a finished job's snapshot leaves the loop", 'create_task(self._asnapshot(board))'),
):
    check(label, expected in tasks_source)

# == 3. Claude Code's model list ==
main_source = server_source('main.py')
updater = section(main_source, 'async def _cap_nhat_claude')
check(
    'the Claude updater reads the model list in a worker thread',
    'await asyncio.to_thread(claude_cli.list_models)' in updater
    and 'set(claude_cli.list_models()' not in updater,
    updater[:300],
)
voice_options = section(main_source, '@app.get("/voice/options")')
check(
    '/voice/options reads the CLI model lists in a worker thread',
    'asyncio.to_thread(_voice_cli_models)' in voice_options
    and '_models_items(claude_cli.list_models()' not in voice_options
    and '_models_items(grok_cli.list_models()' not in voice_options,
)

for relative in ('server/loop_watch.py', 'server/tasks.py', 'tests/python/test_loop_slow_spots.py'):
    text = (ROOT / relative).read_text(encoding='utf-8')
    check(f'{relative} has no long dash', chr(0x2014) not in text and chr(0x2013) not in text)

print()
print(('FAIL - ' + str(len(fails)) + ' check(s)') if fails else 'PASS - test_loop_slow_spots')
raise SystemExit(1 if fails else 0)
