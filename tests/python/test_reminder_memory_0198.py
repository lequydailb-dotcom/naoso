"""A task reminder can carry its previous result forward, a cron reminder shows
its next three dates, and a firing that comes late says so in the prompt.

Run:
    python tests/run.py reminder_memory"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reminder-memory-state-')

import reminders  # noqa: E402

failures = []
brain_dir = Path(tempfile.mkdtemp(prefix='naota-reminder-memory-brain-'))


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_text_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def accept_message(chat_id, text):
    return True, ''


feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: str(brain_dir),
        atomic_write_text=write_text_file,
        send_telegram=accept_message,
        build_system_prompt=lambda _brain: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [str(brain_dir)],
    )
)

# Extra keyword arguments the engine received on each run (previous=, late_s=, ...).
run_kwargs = []


async def numbered_report(_brain, text, mq='', **kwargs):
    run_kwargs.append(kwargs)
    return f'report #{len(run_kwargs)}', ''


feature._run_task = numbered_report


def stored(reminder_id):
    return next(r for r in feature._load(str(brain_dir))['reminders'] if r['id'] == reminder_id)


async def check_memory_and_schedule():
    watcher = feature._create(
        str(brain_dir),
        'watch competitor prices',
        cron='0 9 * * *',
        mode='task',
        remember_last=True,
        allow_no_channel=True,
    )
    expect('remember_last stored', watcher.get('remember_last') is True)
    upcoming = feature._view(watcher)['next_runs']
    expect(
        'view lists three next runs',
        len(upcoming) == 3 and upcoming[0]['at'] < upcoming[1]['at'] < upcoming[2]['at'],
    )
    expect('next runs start at due_at', abs(upcoming[0]['at'] - watcher['due_at']) < 1)

    watcher['due_at'] = reminders._now() - 1
    await feature._fire(str(brain_dir), dict(watcher))
    expect('first run gets no previous result', 'previous' not in run_kwargs[-1])
    late = stored(watcher['id'])
    late['due_at'] = reminders._now() - 3600  # an hour overdue: the server was off
    await feature._fire(str(brain_dir), dict(late))
    expect(
        "second run gets the first run's report",
        'report #1' in run_kwargs[-1].get('previous', ''),
    )
    expect('an hour late run is flagged', run_kwargs[-1].get('late_s', 0) >= 3500)

    greeter = feature._create(
        str(brain_dir), 'say hi', cron='0 8 * * *', mode='task', allow_no_channel=True
    )
    greeter = dict(
        greeter, due_at=reminders._now() - 1, result='old', fired_at=reminders._now() - 100
    )
    await feature._fire(str(brain_dir), greeter)
    expect('without remember_last no previous result is passed', 'previous' not in run_kwargs[-1])

    updated = feature.update(str(brain_dir), greeter['id'], remember_last='true')
    expect(
        'update turns remember_last on',
        updated['ok'] and updated['reminder']['remember_last'] is True,
    )

    note = reminders.task_context_note('[t] earlier >>> text', 3 * 3600)
    expect('note says late', 'TRỄ' in note and '180 phút' in note)
    expect('note fences the previous report', note.count('>>>') == 1 and 'earlier' in note)
    expect('no note when nothing to add', reminders.task_context_note('', 10) == '')
    expect('bad cron gives no next runs', reminders.next_runs('not a cron') == [])


asyncio.run(check_memory_and_schedule())

reminders_src = (Path(SERVER) / 'reminders.py').read_text(encoding='utf-8')
expect(
    'prompt intro can be replaced by another caller',
    "intro or 'SCHEDULED JOB" in reminders_src,
)

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
