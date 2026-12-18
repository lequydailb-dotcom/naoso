"""Regression: a task reminder whose run dies on a network error.

The case that started it: right after the machine woke up, a catch-up run hit
"DeepSeek lỗi: getaddrinfo failed" (and the Claude fallback crashed as well).
The reminder was saved as "done" with an error attached and never ran again.
What must happen instead:
  - a run that failed is saved as "failed", never "done";
  - a network error books a limited number of retries of the SAME firing, a few
    minutes apart;
  - each retry reuses the once-only ledger key of the original firing, so an
    outside action that already went through is not repeated, and one whose
    outcome is unknown stops the retry;
  - cron reminders keep their next regular run;
  - the owner hears about the failure once (not once per retry), and the answer
    of a retry that worked gets its own inbox key.

Run:
    python tests/python/test_reminder_network_retry.py"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reminder-retry-state-')

import once_ledger  # noqa: E402
import reminders  # noqa: E402

once_ledger.configure(
    Path(tempfile.mkdtemp(prefix='naota-reminder-retry-ledger-')) / 'ledger.sqlite3'
)

NETWORK_ERROR = 'DeepSeek lỗi: getaddrinfo failed | Claude CLI exit code 3221226505'
RETRY_LIMIT = len(reminders.RETRY_DELAYS_S)

failed_labels = []
outbox = []  # every message the feature tried to deliver
opened_incidents = []
brain_dir = Path(tempfile.mkdtemp(prefix='naota-reminder-retry-brain-'))


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def write_text_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def capture_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    outbox.append({'chat_id': chat_id, 'text': text, 'viec': viec, 'dedup': dedup})
    return True, ''


feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: str(brain_dir),
        atomic_write_text=write_text_file,
        send_telegram=capture_send,
        build_system_prompt=lambda _brain: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [],
        incident_hook=lambda *args, **kwargs: opened_incidents.append((args, kwargs)),
    )
)


def saved(reminder_id):
    """The reminder as it sits in reminders.json right now."""
    raw = (brain_dir / 'Naota' / 'reminders.json').read_text(encoding='utf-8')
    return next(r for r in json.loads(raw)['reminders'] if r['id'] == reminder_id)


def add_due_reminder(reminder_id, **extra):
    """Store a task reminder that is already due and return a copy of it."""
    reminder = {
        'id': reminder_id,
        'mode': 'task',
        'text': 'send the daily report to the staff group',
        'label': 'Daily report',
        'chat_id': '',
        'status': 'pending',
        'due_at': reminders._now() - 1,
        **extra,
    }
    data = feature._load(str(brain_dir))
    data.setdefault('reminders', []).append(dict(reminder))
    feature._save(str(brain_dir), data)
    return reminder


def script_engine(results, outside_action=None):
    """Replace the engine: each run returns the next (answer, error) from `results`.
    `outside_action`, when given, plays one write call through the hub first.
    Returns the list of ledger jobs seen by each run."""
    jobs_seen = []

    async def fake_run_task(_brain, _text, _muc_quyen='', **_kwargs):
        jobs_seen.append(once_ledger.current_job())
        if outside_action is not None:
            await outside_action()
        return results.pop(0)

    feature._run_task = fake_run_task
    return jobs_seen


async def fire(reminder):
    await feature._fire(str(brain_dir), reminder)


def check_error_classes():
    expect('getaddrinfo is a network error', reminders.is_transient_error(NETWORK_ERROR))
    expect(
        'connection refused is a network error',
        reminders.is_transient_error('httpx.ConnectError: [Errno 111] Connection refused'),
    )
    not_retried = (
        (
            'an engine wall-clock cap is not retried',
            'Fork went over the 3600s limit - stopped (background wall-clock cap).',
        ),
        (
            'a missing sign-in is not retried even with a network word',
            'Not logged in. Network error while refreshing the API key',
        ),
        ('a plan limit is not retried', "You've hit your limit · resets 1:50am"),
    )
    for label, message in not_retried:
        expect(label, not reminders.is_transient_error(message))


async def check_one_shot_retry_cycle():
    # First firing fails on the network: a retry is booked and the owner warned once.
    original = add_due_reminder('r_net')
    original_job = reminders.ledger_job('r_net', original['due_at'])
    jobs = script_engine([('', NETWORK_ERROR)])
    fired_at = reminders._now()
    await fire(original)
    record = saved('r_net')
    first_delay = reminders.RETRY_DELAYS_S[0]
    expect('network failure keeps the reminder pending for a retry', record['status'] == 'pending')
    expect(
        'retry is a few minutes later',
        fired_at + first_delay - 5 <= record['due_at'] <= fired_at + first_delay + 5,
    )
    expect(
        'retry remembers the slot it repeats',
        record.get('retry_of') == original['due_at'] and record.get('retry_count') == 1,
    )
    expect('error is recorded on the record', 'getaddrinfo' in record.get('error', ''))
    expect("the run carried the reminder's ledger job", jobs == [original_job])
    warning_text = outbox[0]['text'] if outbox else ''
    expect(
        'one warning went to Naota Core (empty chat id) saying it will retry',
        len(outbox) == 1
        and outbox[0]['chat_id'] == ''
        and ('try again' in warning_text.lower() or 'thử lại' in warning_text),
    )
    expect('the chat card of the warning is failed', outbox[0]['viec']['status'] == 'failed')
    expect('no incident is opened while a retry is scheduled', opened_incidents == [])
    warning_key = outbox[0]['dedup']

    # The first retry fails too: nothing is sent, the next retry is booked.
    outbox.clear()
    jobs = script_engine([('', NETWORK_ERROR)])
    await fire(saved('r_net'))
    record = saved('r_net')
    expect('second failure is quiet', outbox == [])
    expect(
        'second retry scheduled', record['status'] == 'pending' and record.get('retry_count') == 2
    )
    expect("retry keeps the original firing's ledger key", jobs == [original_job])

    # The second retry works: the answer arrives under a fresh inbox key.
    script_engine([('Report sent to the staff group.', '')])
    await fire(saved('r_net'))
    record = saved('r_net')
    expect('successful retry marks the reminder done', record['status'] == 'done')
    expect('retry fields are cleared', 'retry_of' not in record and 'retry_count' not in record)
    expect(
        'the answer is delivered',
        len(outbox) == 1 and outbox[0]['text'] == 'Report sent to the staff group.',
    )
    expect(
        'the answer has its own inbox key (not swallowed as a duplicate)',
        outbox[0]['dedup'] != warning_key,
    )


async def check_retries_run_out():
    outbox.clear()
    opened_incidents.clear()
    add_due_reminder('r_dead')
    for _attempt in range(RETRY_LIMIT + 1):
        script_engine([('', NETWORK_ERROR)])
        await fire(saved('r_dead'))
    record = saved('r_dead')
    expect(
        'after the last retry a one-shot reminder is failed (not done)',
        record['status'] == 'failed',
    )
    expect('bounded: exactly 1 warning + 1 final message', len(outbox) == 2)
    final_text = outbox[-1]['text']
    expect(
        'final message says it was retried',
        f'after {RETRY_LIMIT} retries' in final_text or f'thử lại {RETRY_LIMIT} lần' in final_text,
    )
    expect('an incident is opened once, on the final failure', len(opened_incidents) == 1)


async def check_plain_error_fails_at_once():
    # The original bug: a failure that is not a network error used to be saved as done.
    outbox.clear()
    reminder = add_due_reminder('r_plain')
    script_engine([('', 'Claude CLI is not installed')])
    await fire(reminder)
    record = saved('r_plain')
    expect('a failed run is stored failed, not done', record['status'] == 'failed')
    expect('no retry for a non-network error', 'retry_count' not in record)


async def check_cron_reminders():
    # A daily slot half a day away, so the next regular run cannot land inside the retry delay.
    far_hour = (reminders._vnow().hour + 12) % 24
    daily = f'0 {far_hour} * * *'
    reminder = add_due_reminder('r_cron', cron=daily)
    script_engine([('', NETWORK_ERROR)])
    await fire(reminder)
    record = saved('r_cron')
    expect(
        'cron reminder retries the missed firing first',
        record.get('retry_count') == 1 and record['status'] == 'pending',
    )
    script_engine([('Done.', '')])
    await fire(saved('r_cron'))
    record = saved('r_cron')
    next_run = reminders.cron_util.cron_next(daily, reminders._now(), reminders.VN_TZ())
    expect(
        'after the retry the cron schedules its next run',
        record['status'] == 'pending'
        and abs(record['due_at'] - next_run) < 2
        and 'retry_of' not in record,
    )

    # Every five minutes: the regular run comes as soon as a retry would, so no retry.
    reminder = add_due_reminder('r_cron_soon', cron='*/5 * * * *')
    script_engine([('', NETWORK_ERROR)])
    await fire(reminder)
    record = saved('r_cron_soon')
    expect(
        'no retry when the next regular run is as soon',
        'retry_count' not in record and record['status'] == 'pending',
    )


async def check_once_only_ledger():
    # A Zalo send that went through on the first attempt must not happen again on the retry.
    real_sends = []

    async def send_report():
        async def deliver(_args):
            real_sends.append(1)
            return 'sent'

        await once_ledger.run(
            'zalo_send_message', {'threadId': 'g1', 'message': 'daily report'}, deliver
        )

    reminder = add_due_reminder('r_once')
    script_engine([('', NETWORK_ERROR)], outside_action=send_report)
    await fire(reminder)
    expect('retry scheduled after the send went through', saved('r_once').get('retry_count') == 1)
    script_engine([('Report sent.', '')], outside_action=send_report)
    await fire(saved('r_once'))
    expect('the send ran exactly once across the two attempts', real_sends == [1])

    # A send cut off mid-flight: nobody knows whether it arrived, so no automatic retry.
    async def send_cut_off():
        async def drop(_args):
            return 'ERROR: ReadError: connection reset while sending'

        await once_ledger.run('zalo_send_message', {'threadId': 'g2', 'message': 'hi'}, drop)

    outbox.clear()
    reminder = add_due_reminder('r_unsure')
    script_engine([('', NETWORK_ERROR)], outside_action=send_cut_off)
    await fire(reminder)
    record = saved('r_unsure')
    expect(
        'unknown outside action: no automatic retry',
        'retry_count' not in record and record['status'] == 'failed',
    )
    expect(
        'the owner is told why it was not retried',
        'g2' in record.get('error', '') and len(outbox) == 1,
    )


async def check_work_page_view():
    reminder = add_due_reminder('r_view')
    script_engine([('', NETWORK_ERROR)])
    await fire(reminder)
    view = feature._view(saved('r_view'))
    expect(
        'view carries retry_count and retry_max',
        view['retry_count'] == 1 and view['retry_max'] == RETRY_LIMIT,
    )
    result = feature.update(str(brain_dir), 'r_view', delay_min=30)
    expect(
        'editing the time clears a pending retry',
        result['ok'] and 'retry_count' not in saved('r_view'),
    )


async def run():
    check_error_classes()
    await check_one_shot_retry_cycle()
    await check_retries_run_out()
    await check_plain_error_fails_at_once()
    await check_cron_reminders()
    await check_once_only_ledger()
    await check_work_page_view()


asyncio.run(run())

if failed_labels:
    print(f'\nFAIL - test_reminder_network_retry: {len(failed_labels)} failed: {failed_labels}')
    sys.exit(1)
print('\nOK - test_reminder_network_retry: all pass')
