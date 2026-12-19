"""wait_idle() has to return even when a task is already finished but still sits in its task set.

The incident: on CI, test_webhook_spec_matrix hit the runner's 1200 second cap 6 times in roughly
830 runs, always at the same spot and with no output at all. The webhook worker tracks its pump and
its runs in `_tasks`; a done callback removes each one, and that callback only fires one loop pass
after the task ends. `wait_idle` used `asyncio.gather()` over the whole set. From Python 3.12 on, a
gather over tasks that are all done hands back a future that is done already, and awaiting it never
yields to the loop. The callback therefore never ran and the loop spun forever. Python 3.11 did
yield once there, which is why only 3.12 (CI and the Docker image) showed it. The incident desk
carried the same loop.

In a real run this state is rare (the waiter must wake in the very pass the task ends, queued just
behind it), so the test sets it up directly: a task that is done but still listed. Before the fix,
both waits below hung; a loop that never yields cannot time itself out, so a watchdog thread kills
the process instead.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import threading
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wait-idle-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'

import incident_desk as idk  # noqa: E402
import webhook_triggers as wt  # noqa: E402

failures = []
HANG_LIMIT_S = 20
# How long the short jobs below run, and how long the pump that starts mid-wait takes.
SHORT_RUN_S = 0.05
LATE_PUMP_S = 0.1
current_step = {'label': 'start'}


def check(name, cond, more=''):
    if cond:
        print('ok   ' + name, flush=True)
        return
    print('FAIL ' + name + (f'  [{more}]' if more else ''), flush=True)
    failures.append(name)


def kill_if_hung():
    time.sleep(HANG_LIMIT_S)
    print(
        f'FAIL {current_step["label"]}: still waiting after {HANG_LIMIT_S} s'
        ' (a loop that never gives the event loop a pass)',
        flush=True,
    )
    os._exit(1)


threading.Thread(target=kill_if_hung, daemon=True).start()


def enter_step(label):
    current_step['label'] = label


def track(tasks: set, coro):
    """Start `coro` as a task registered in `tasks` the same way the worker and the desk do it."""
    task = asyncio.get_running_loop().create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


async def finish_at_once():
    return None


async def done_but_still_listed(tasks: set):
    """Return a task that finished in this loop pass, before its done callback could unlist it."""
    task = track(tasks, finish_at_once())
    await asyncio.sleep(0)  # the task runs first, then we resume, all within one pass
    return task


async def run_ok(*args, **kwargs):
    return 'ok', ''


async def send_ok(*args, **kwargs):
    return True, ''


def make_webhook_feature():
    deps = wt.WebhookDeps(
        state_dir=lambda: STATE,
        run_task=run_ok,
        run_workflow=run_ok,
        send=send_ok,
        base_url=lambda r: '',
    )
    feature = wt.WebhookFeature(deps)
    feature.store()
    return feature


async def webhook_finished_task(feature):
    enter_step('webhook wait_idle with a finished task in the set')
    task = await done_but_still_listed(feature._tasks)
    check(
        'the state under test: the task is done and still in the set',
        task.done() and task in feature._tasks,
    )
    await feature.wait_idle()
    check(
        'webhook wait_idle returns, and the finished task has left the set',
        task not in feature._tasks,
    )


async def webhook_real_event(feature):
    # The fix must not turn wait_idle into a no-op: an accepted event still runs to the end first.
    enter_step('webhook wait_idle with a real event')
    executed = []

    async def slow_run_task(brain, text, level):
        await asyncio.sleep(SHORT_RUN_S)
        executed.append(text)
        return 'done', ''

    feature.deps.run_task = slow_run_task
    hook, token, _ = feature.create('/b1', name='Idle', target='task', text='x')
    status, reply = await feature.accept(hook['id'], token, b'{}', 'application/json', '')
    await feature.wait_idle()
    event = feature.store().get(reply['event_id'])
    check(
        'webhook wait_idle still waits for a run to finish',
        status == 202
        and len(executed) == 1
        and event['status'] == 'done'
        and not feature._running(),
        (status, executed, event['status']),
    )


async def webhook_pump_started_mid_wait(feature):
    # If a run ends while wait_idle is querying the store, a new pump is spawned; that one counts too.
    enter_step('webhook wait_idle with a pump started behind its back')
    event_loop = asyncio.get_running_loop()
    store = feature.store()
    original_has_claimable = store.has_claimable
    late_pump = {}

    async def slow_pump():
        await asyncio.sleep(LATE_PUMP_S)
        late_pump['ended'] = True

    async def spawn_pump():
        return track(feature._tasks, slow_pump())

    def has_claimable_spawning_once(*args, **kwargs):
        if not late_pump:
            late_pump['task'] = asyncio.run_coroutine_threadsafe(spawn_pump(), event_loop).result()
        return original_has_claimable(*args, **kwargs)

    store.has_claimable = has_claimable_spawning_once
    await feature.wait_idle()
    store.has_claimable = original_has_claimable
    check(
        'webhook wait_idle waits for a task that started while it asked the store',
        late_pump.get('ended') is True,
    )


async def incident_desk_waits():
    deps = idk.IncidentDeps(
        state_dir=lambda: STATE, ask=None, post=None, retry={}, enabled=lambda: True
    )
    incident_desk = idk.IncidentDesk(deps)

    enter_step('incident desk wait_idle with a finished task in the set')
    task = await done_but_still_listed(incident_desk._tasks)
    check(
        'incident desk: the task is done and still in the set',
        task.done() and task in incident_desk._tasks,
    )
    await incident_desk.wait_idle()
    check(
        'incident desk wait_idle returns, and the finished task has left the set',
        not incident_desk._tasks,
    )

    enter_step('incident desk wait_idle with a running task')
    finished_marks = []

    async def short_job():
        await asyncio.sleep(SHORT_RUN_S)
        finished_marks.append(1)

    track(incident_desk._tasks, short_job())
    await incident_desk.wait_idle()
    check(
        'incident desk wait_idle still waits for a running task',
        finished_marks == [1] and not incident_desk._tasks,
    )


async def run_all():
    feature = make_webhook_feature()
    await webhook_finished_task(feature)
    await webhook_real_event(feature)
    await webhook_pump_started_mid_wait(feature)
    await incident_desk_waits()


asyncio.run(run_all())
print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
