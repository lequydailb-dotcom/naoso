"""Naota can ring you at a scheduled time.

A reminder made with `call` keeps that flag, shows it, lets it be turned off, and when it fires its
NAOTA_VIEC block includes "call" so an open dashboard starts ringing (dashboard/incoming-call.js).
Failed runs and script jobs never ring. The naota_schedule tool forwards `call` on both create and
update.

Run:
    python tests/run.py scheduled_call
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-call-')
SCHEDULE_PLUGIN_DIR = ROOT / 'system' / 'plugins' / 'naota-schedule'
sys.path.insert(0, str(SCHEDULE_PLUGIN_DIR))

import reminders  # noqa: E402
import plugin as sched  # noqa: E402

failed_names = []


def check(name, passed):
    print(('ok   ' if passed else 'FAIL ') + name)
    if not passed:
        failed_names.append(name)


brain = Path(tempfile.mkdtemp(prefix='naota-call-brain-'))
brain_path = str(brain)
outbox = []


async def record_send(chat_id, text, viec=None, web=None, **kw):
    outbox.append({'text': text, 'viec': viec, 'web': web})
    return True, ''


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def last_block():
    return outbox[-1]['viec'] or {}


feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _b: brain_path,
        atomic_write_text=write_file,
        send_telegram=record_send,
        build_system_prompt=lambda _b: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [brain_path],
    )
)


def new_reminder(text, delay, **options):
    return feature._create(
        brain_path, text, delay_min=delay, mode='notify', allow_no_channel=True, **options
    )


async def reminder_checks():
    ringing = new_reminder('đọc báo cáo doanh thu', 1, call=True, label='Báo cáo sáng')
    check(
        'call stored and shown',
        ringing['call'] is True and feature._view(ringing)['call'] is True,
    )
    await feature._fire(brain_path, dict(ringing, chat_id='123'))
    block = last_block()
    check(
        'fired message marked as a call',
        block.get('kind') == 'reminder' and block.get('call') == '1',
    )

    silent = new_reminder('uống nước', 1)
    await feature._fire(brain_path, dict(silent, chat_id='123'))
    check('plain reminder does not ring', 'call' not in last_block())
    check('old records read as no call', feature._view({'id': 'x'})['call'] is False)

    meeting = new_reminder('họp', 30)
    for flag, expected, label in (
        ('true', True, 'update turns call on'),
        ('false', False, 'update turns call off'),
    ):
        result = feature.update(brain_path, meeting['id'], call=flag)
        check(label, result['ok'] and result['reminder']['call'] is expected)


asyncio.run(reminder_checks())

import main as app_main  # noqa: E402

call_block = app_main.khoi_viec(
    {'kind': 'reminder', 'status': 'done', 'title': 'T', 'id': 'r', 'call': '1'}
)
check('NAOTA_VIEC block keeps the call flag', '"call": "1"' in call_block)
check(
    'block without call stays as before',
    'call' not in app_main.khoi_viec({'kind': 'reminder', 'status': 'done'}),
)

# The naota_schedule tool: capture what create and update would send to the server.
sent_fields = {}


def remember(fields):
    sent_fields.clear()
    sent_fields.update(fields)
    return 'ok'


async def capture_post(payload, brain_name=''):
    return remember(payload)


async def capture_update(vault_root, rid, fields):
    return remember(fields)


vault = tempfile.mkdtemp(prefix='naota-call-vault-')
original_hooks = (sched._post_reminder, sched._update_reminder)
sched._post_reminder = capture_post
sched._update_reminder = capture_update
try:
    ringing_job = {
        'name': 'Gọi báo cáo',
        'prompt': 'Đọc báo cáo doanh thu',
        'schedule': '7h sáng mai',
        'call': True,
    }
    asyncio.run(sched._do_create(vault, ringing_job))
    check('tool create sends call', sent_fields.get('call') is True)
    quiet_job = {'name': 'Nhắc', 'prompt': 'x', 'schedule': '30 phut nua'}
    asyncio.run(sched._do_create(vault, quiet_job))
    check('tool create without call sends none', 'call' not in sent_fields)
    asyncio.run(sched._do_update(vault, {'id': 'r_1', 'call': False}))
    check('tool update can switch call alone', sent_fields.get('call') == 'false')
finally:
    sched._post_reminder, sched._update_reminder = original_hooks

plugin_source = (SCHEDULE_PLUGIN_DIR / 'plugin.py').read_text(encoding='utf-8')
check('tool schema documents call', '"call": {"type": "boolean"' in plugin_source)

print()
print('FAIL' if failed_names else 'PASS', f'({len(failed_names)} failed)')
raise SystemExit(1 if failed_names else 0)
