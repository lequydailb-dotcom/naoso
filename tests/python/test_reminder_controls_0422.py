"""The Tasks page controls for reminders: pause/resume, skip next, run now, stop a run.

Behaviour pinned here:
  - Pausing keeps the reminder, lists it as paused, keeps the tick from firing it, and still
    lets it be edited or cancelled.
  - Resuming a reminder whose due time passed during the pause moves it to the next regular
    run counted from now.
  - Skip pushes a repeating reminder to the run after next; a one-shot refuses.
  - Run now fires a live reminder immediately under its own ledger slot, not the slot of the
    next scheduled run.
  - Stop ends the run in progress: no retry and nothing posted; a repeating reminder keeps
    its schedule while a one-shot ends cancelled. The engine is tagged per reminder id.

Run:
    python tests/python/test_reminder_controls_0422.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reminder-controls-state-')

import once_ledger  # noqa: E402
import reminders  # noqa: E402

once_ledger.configure(
    Path(tempfile.mkdtemp(prefix='naota-reminder-controls-ledger-')) / 'ledger.sqlite3'
)

failures = []
outbox = []
brain_dir = Path(tempfile.mkdtemp(prefix='naota-reminder-controls-brain-'))
BRAIN = str(brain_dir)
DAY = 86400


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def capture_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    outbox.append({'chat_id': chat_id, 'text': text, 'dedup': dedup})
    return True, ''


feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: BRAIN,
        atomic_write_text=write_file,
        send_telegram=capture_send,
        build_system_prompt=lambda _brain: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [],
    )
)


def saved(reminder_id):
    """The reminder as persisted on disk right now."""
    data = json.loads((brain_dir / 'Naota' / 'reminders.json').read_text(encoding='utf-8'))
    return next(item for item in data['reminders'] if item['id'] == reminder_id)


def add_reminder(reminder_id, **overrides):
    reminder = {
        'id': reminder_id,
        'mode': 'task',
        'text': 'post the daily sales figure',
        'label': 'Sales',
        'chat_id': '',
        'status': 'pending',
        'due_at': reminders._now() + 3600,
        **overrides,
    }
    data = feature._load(BRAIN)
    data.setdefault('reminders', []).append(dict(reminder))
    feature._save(BRAIN, data)
    return reminder


def still_scheduled(record, now):
    return record['status'] == 'pending' and record['due_at'] > now


async def check_pause_and_resume(now):
    add_reminder('r_rep', repeat_min=60, due_at=now - 30)
    answer = feature.pause(BRAIN, 'r_rep', True)
    expect('pause answers ok', answer.get('ok') and answer['reminder']['status'] == 'paused')
    expect(
        'a paused reminder is in live_views',
        [view['id'] for view in feature.live_views(BRAIN)] == ['r_rep'],
    )
    expect('a paused reminder is not in pending_views', feature.pending_views(BRAIN) == [])

    fired = []

    async def record_fire(_brain, reminder):
        fired.append(reminder['id'])

    real_fire = feature._fire
    feature._fire = record_fire
    await feature._tick_brain(BRAIN)
    await feature.cho_viec_nen()
    expect('the tick skips a paused reminder even when due', fired == [])
    feature._fire = real_fire

    expect(
        'a paused reminder can be edited',
        feature.update(BRAIN, 'r_rep', label='Sales report').get('ok'),
    )
    answer = feature.pause(BRAIN, 'r_rep', False)
    record = saved('r_rep')
    expect('resume makes it pending', answer.get('ok') and record['status'] == 'pending')
    expect(
        'resume moves a passed due time to the next run from now',
        now < record['due_at'] <= now + 3600 + 5,
    )


async def check_skip(now):
    daily = '0 7 * * *'
    add_reminder(
        'r_cron',
        cron=daily,
        due_at=reminders.cron_util.cron_next(daily, now, reminders.VN_TZ()),
    )
    due_before = saved('r_cron')['due_at']
    answer = feature.skip(BRAIN, 'r_cron')
    shift = saved('r_cron')['due_at'] - due_before
    expect(
        'skip moves a cron reminder one day on', answer.get('ok') and DAY - 5 <= shift <= DAY + 5
    )

    add_reminder('r_once')
    answer = feature.skip(BRAIN, 'r_once')
    expect('skip refuses a one-shot reminder', not answer.get('ok') and answer.get('error'))


async def check_run_now(now):
    engine_runs = []

    async def quick_engine(_brain, _text, _mq='', **_kw):
        engine_runs.append((reminders._RUN_RID.get(), once_ledger.current_job()))
        return 'Sales today: 12 orders.', ''

    feature._run_task = quick_engine
    scheduled_due = saved('r_cron')['due_at']
    answer = await feature.run_now(BRAIN, 'r_cron')
    await feature.cho_viec_nen()
    record = saved('r_cron')
    expect('run now answers ok', answer.get('ok'))
    expect(
        'run now ran the engine once with the reminder id',
        len(engine_runs) == 1 and engine_runs[0][0] == 'r_cron',
    )
    expect(
        'run now used its own slot, not the next scheduled one',
        engine_runs[0][1] != reminders.ledger_job('r_cron', scheduled_due),
    )
    expect('run now delivered the answer', any('12 orders' in msg['text'] for msg in outbox))
    expect('a cron reminder keeps its schedule after run now', still_scheduled(record, now))
    answer = await feature.run_now(BRAIN, 'nope')
    expect('run now refuses an unknown id', not answer.get('ok'))


async def check_stop(now):
    expect('stop refuses a reminder that is not running', not feature.stop('r_cron').get('ok'))
    engine_started = asyncio.Event()
    engine_may_finish = asyncio.Event()

    async def blocking_engine(_brain, _text, _mq='', **_kw):
        engine_started.set()
        await engine_may_finish.wait()
        return '', 'engine killed'

    feature._run_task = blocking_engine

    async def start_then_stop(reminder_id, check_running=None):
        engine_started.clear()
        engine_may_finish.clear()
        await feature.run_now(BRAIN, reminder_id)
        await engine_started.wait()
        if check_running:
            check_running()
        answer = feature.stop(reminder_id)
        engine_may_finish.set()
        await feature.cho_viec_nen()
        return answer

    def view_shows_running():
        view = next(item for item in feature.live_views(BRAIN) if item['id'] == 'r_cron')
        expect('the view reports a running reminder', view['running'])

    outbox.clear()
    answer = await start_then_stop('r_cron', view_shows_running)
    expect('stop answers ok while running', answer.get('ok'))
    record = saved('r_cron')
    expect('a stopped run posts nothing', outbox == [])
    expect(
        'a stopped run is not retried',
        not record.get('retry_of') and not record.get('retry_count'),
    )
    expect('a stopped cron reminder keeps its schedule', still_scheduled(record, now))
    expect('the stopped run is noted on the record', record.get('error'))

    add_reminder('r_one', due_at=now + 7200)
    await start_then_stop('r_one')
    expect('a stopped one-shot reminder ends cancelled', saved('r_one')['status'] == 'cancelled')


async def check_cancel_while_paused():
    add_reminder('r_p')
    feature.pause(BRAIN, 'r_p', True)
    expect(
        'a paused reminder can be cancelled',
        feature.cancel(BRAIN, 'r_p') and saved('r_p')['status'] == 'cancelled',
    )



def check_engine_tag():
    source = (Path(SERVER) / 'reminders.py').read_text(encoding='utf-8')
    expect(
        'the reminder engine is tagged per id',
        source.count('tag=_engine_tag()') == source.count('claude_engine(') >= 1,
    )
    import aux_engine

    expect(
        'a per-id reminder tag still counts as scheduled background work',
        aux_engine.la_viec_nen_theo_lich('reminder:r_x')
        and aux_engine.la_viec_nen_theo_lich('reminder'),
    )


async def run_all():
    now = reminders._now()
    await check_pause_and_resume(now)
    await check_skip(now)
    await check_run_now(now)
    await check_stop(now)
    await check_cancel_while_paused()
    check_engine_tag()


asyncio.run(run_all())
print(f'\n{len(failures)} failed' if failures else '\nall passed')
raise SystemExit(1 if failures else 0)
