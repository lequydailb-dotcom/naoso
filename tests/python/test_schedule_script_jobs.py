"""Script jobs created from chat, full last result on disk, and a count of skipped slots.

Run alone: python tests/run.py schedule_script_jobs

Before the fix three things went wrong. `naota_schedule` had no way to make a script job, so the
model posted to /reminders itself. A run's result was trimmed to 2,000 characters when saved and
trimmed again, without a word, before the following run read it. And a repeating job that woke up
late jumped over the slots in between without noting it anywhere, so a job meant to run each
minute could drift to once every few minutes and nobody would know.
"""

from _paths import ROOT  # noqa: E402
import asyncio
import importlib.util
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-script-jobs-'))

import reminders  # noqa: E402

failures = []


def check(label, passed, detail=''):
    tail = f'  [{detail}]' if detail and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{tail}')
    if not passed:
        failures.append(label)


def load_schedule_plugin():
    path = ROOT / 'system/plugins/naota-schedule/plugin.py'
    loader_spec = importlib.util.spec_from_file_location('naota_schedule_plugin', path)
    module = importlib.util.module_from_spec(loader_spec)
    loader_spec.loader.exec_module(module)
    return module


sched = load_schedule_plugin()

# Part 1 (1563.1): the naota_schedule tool builds a script job
posted = []


async def capture_post(payload, brain_name=''):
    posted.append(dict(payload))
    return 'ok (id fake)'


sched._post_reminder = capture_post
vault = tempfile.mkdtemp(prefix='naota-script-vault-')


def create(args):
    return asyncio.run(sched._do_create(vault, args))


reply = create({'name': 'Canh don', 'script': 'check_shop.py', 'schedule': '1m'})
last = posted[-1] if posted else {}
check(
    'script job goes to the reminder store as mode script',
    last.get('mode') == 'script' and last.get('script') == 'check_shop.py',
    last,
)
check(
    'a one-minute interval repeats every minute (no 5-minute floor for a script)',
    last.get('repeat_min') == 1 and last.get('delay_min') == 1,
    last,
)
check('no prompt needed for a script job', 'ERROR' not in reply, reply)

create({'name': 'Canh don 2', 'script': 'check.sh', 'schedule': 'mỗi 2 tiếng'})
check("'mỗi 2 tiếng' repeats every 120 minutes", posted[-1].get('repeat_min') == 120, posted[-1])

create({'name': 'Bao cao', 'script': 'report.py', 'schedule': '0 7 * * *'})
check(
    'a cron schedule stays a cron',
    posted[-1].get('cron') == '0 7 * * *' and 'repeat_min' not in posted[-1],
    posted[-1],
)

count_before = len(posted)
refusal = create({'script': 'x.py', 'schedule': '1m'})
check(
    'a script job without a name is refused before reaching the server',
    refusal.startswith('ERROR') and len(posted) == count_before,
    refusal,
)

create({'name': 'Viec thuong', 'prompt': 'lam gi do', 'schedule': '30 phut nua'})
check(
    'without `script` a job is still a model task',
    posted[-1].get('mode') == 'task' and 'script' not in posted[-1],
    posted[-1],
)

# Part 2: the real reminder store, with the script runner and Telegram faked out
brain = Path(tempfile.mkdtemp(prefix='naota-script-brain-'))
scripts_dir = brain / 'Naota' / 'scripts'
scripts_dir.mkdir(parents=True)
(scripts_dir / 'check_shop.py').write_text("print('ok')\n", encoding='utf-8')


def atomic_write(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def fake_send(chat_id, text):
    return True, ''


deps = reminders.RemindersDeps(
    brain_root=lambda _b: str(brain),
    atomic_write_text=atomic_write,
    send_telegram=fake_send,
    build_system_prompt=lambda _b: '',
    aux_model=lambda: None,
    safe_tools=[],
    readonly_tools=[],
    scheduler_brains=lambda: [str(brain)],
)
feature = reminders.RemindersFeature(deps)

LONG = 'x' * 7000


async def long_output(_brain, _script):
    return LONG, '', 0


feature._run_script = long_output


def stored(rid):
    jobs = feature._load(str(brain))['reminders']
    return next(job for job in jobs if job['id'] == rid)


async def fire_script_job():
    job = feature._create(
        str(brain), '', mode='script', script='check_shop.py', repeat_min=1, delay_min=1
    )
    check(
        'the store accepts the script job',
        job.get('mode') == 'script' and job.get('script') == 'check_shop.py',
    )

    # 1480: a 10:00 firing that only ran at 10:03:30 jumped over 10:01, 10:02 and 10:03.
    late_due = reminders._now() - 210
    await feature._fire(str(brain), dict(job, due_at=late_due))
    saved = stored(job['id'])
    check(
        'skipped slots are counted on the job',
        saved.get('missed_last') == 3 and saved.get('missed_total') == 3,
        saved,
    )
    check('the next run is still set from now', saved['due_at'] > reminders._now())
    check('the job view carries the count', feature._view(saved).get('missed_total') == 3)

    await feature._fire(str(brain), dict(saved, due_at=reminders._now() - 1))
    saved = stored(job['id'])
    check('an on-time run adds nothing', saved.get('missed_total') == 3, saved)

    # 1563.2: up to RESULT_KEEP characters stay on disk, not the old 2,000
    kept = len(saved.get('result') or '')
    check('a 7,000-character result is kept whole', kept == 7000, kept)


asyncio.run(fire_script_job())

handed_on = reminders.previous_result_text(LONG)
check(
    'the next run sees at most PREVIOUS_RESULT_CAP, with a line saying it was cut',
    handed_on.startswith('x' * reminders.PREVIOUS_RESULT_CAP)
    and '5000 more characters' in handed_on,
)
check('a short result is passed as is', reminders.previous_result_text('short') == 'short')

# Part 3: missed_slots for cron schedules and the corner cases
DAY = 86400
start = 1_700_000_000.0
check(
    'cron: three daily slots skipped over three days late',
    reminders.missed_slots({'cron': '0 7 * * *'}, start, start + 3 * DAY + 60) == 3,
)
check('one-shot job: nothing skipped', reminders.missed_slots({}, 100.0, 10_000.0) == 0)
check('no slot: nothing skipped', reminders.missed_slots({'repeat_min': 1}, 0, 10_000.0) == 0)
check(
    'the count is capped',
    reminders.missed_slots({'repeat_min': 1}, 1.0, 1e9) == reminders.MISSED_COUNT_CAP,
)

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
if failures:
    raise SystemExit(1)
