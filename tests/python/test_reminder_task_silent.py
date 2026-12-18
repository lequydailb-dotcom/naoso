"""Regression: a mode=task reminder whose answer starts or ends with [SILENT] posts nothing.

Script jobs already stayed quiet on [SILENT], but task reminders kept pushing the empty
"[SILENT] ..." answer to Telegram or the web chat on every idle run of a 10-minute watcher.
The answer still has to be stored on the reminder record so each run can be reviewed later.

Run:
    python tests/run.py reminder_task_silent
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reminder-silent-state-')

import reminders  # noqa: E402

failures = []
outbox = []
brain_dir = Path(tempfile.mkdtemp(prefix='naota-reminder-silent-brain-'))
BRAIN = str(brain_dir)
CHAT = 'web:abc'


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def capture_send(chat_id, text):
    outbox.append((chat_id, text))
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
    data = json.loads((brain_dir / 'Naota' / 'reminders.json').read_text(encoding='utf-8'))
    return next(item for item in data['reminders'] if item['id'] == reminder_id)


async def fire_with_answer(reminder_id, engine_answer, cron=None):
    """Store a due task reminder, fire it with a canned engine answer, return what was sent."""
    reminder = {
        'id': reminder_id,
        'mode': 'task',
        'text': 'watch the incident inbox',
        'label': 'Incident watcher',
        'chat_id': CHAT,
        'status': 'pending',
        'due_at': reminders._now() - 1,
    }
    if cron:
        reminder['cron'] = cron
    data = feature._load(BRAIN)
    data['reminders'].append(dict(reminder))
    feature._save(BRAIN, data)

    async def canned_engine(_brain, _text, _muc_quyen=''):
        return engine_answer, ''

    feature._run_task = canned_engine
    already_sent = len(outbox)
    await feature._fire(BRAIN, reminder)
    return outbox[already_sent:]


async def run_all():
    # Flag at the start of the answer.
    idle_answer = '[SILENT] no new incident tickets'
    posted = await fire_with_answer('r_silent', idle_answer, cron='*/10 7-22 * * *')
    expect('task answering [SILENT] sends nothing', posted == [])
    record = saved('r_silent')
    expect('silent task result is still saved on the record', record.get('result') == idle_answer)
    expect('silent task records no error', record.get('error') == '')
    expect('silent cron task is rescheduled', record.get('status') == 'pending')

    posted = await fire_with_answer('r_silent_md', '  **[SILENT]** nothing to do')
    expect('[SILENT] wrapped in markdown emphasis also stays quiet', posted == [])

    # Real answers, including one that only mentions the flag, still go out.
    real_answer = 'Opened ticket su-co-42 and asked the staff group to confirm.'
    posted = await fire_with_answer('r_normal', real_answer)
    expect('ordinary task result is still sent', posted == [(CHAT, real_answer)])
    expect(
        'ordinary task result is saved on the record',
        saved('r_normal').get('result') == real_answer,
    )

    mentions_flag = 'Found 1 ticket. Idle runs answer [SILENT], this one did not.'
    posted = await fire_with_answer('r_mention', mentions_flag)
    expect(
        '[SILENT] mentioned mid-answer does not mute the result',
        posted == [(CHAT, mentions_flag)],
    )

    # Flag at the end. Seen in practice: the model wrote a sentence and put the flag LAST,
    # and the bell received "Tôi sẽ đọc quy trình và kiểm tra các lượt POSCake bị lỗi. [SILENT]".
    trailing_flag = 'Tôi sẽ đọc quy trình và kiểm tra các lượt POSCake bị lỗi.\n\n[SILENT]'
    posted = await fire_with_answer('r_trailing', trailing_flag)
    expect('[SILENT] closing the answer also stays quiet', posted == [])
    expect(
        'trailing-flag result is still saved on the record',
        saved('r_trailing').get('result') == trailing_flag,
    )
    posted = await fire_with_answer('r_trailing_inline', 'Không có lượt lỗi mới. **[SILENT]**')
    expect('[SILENT] at the end of the last line stays quiet', posted == [])


asyncio.run(run_all())

if failures:
    print(f'\nFAIL - test_reminder_task_silent: {len(failures)} failed: {failures}')
    sys.exit(1)
print('\nOK - test_reminder_task_silent: all pass')
