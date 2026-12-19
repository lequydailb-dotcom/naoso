"""The curl recipe for POST /reminders in channel_context must carry the session's 'brain'.

The bug behind this file: someone chatting in a different brain (for example
"My Second Brain") still had their reminders land in Brain Default. The old
recipe left `brain` out, and /reminders quietly falls back to the default brain
when the field is missing.

Run by hand or in CI (no pytest, no network):

    python tests/run.py channel_reminder_brain

Covered: with a brain_root, the /reminders recipe (Telegram and dashboard)
holds the right `brain` path and valid JSON, even when the path has spaces; the
send-file recipe gets no brain; without a brain_root there is no brain field
(older behaviour kept) plus a note that it will land in Brain Default; the block
points to the naota_schedule tool.
"""

import _paths  # noqa: F401
import json
import os
import re
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-chanbrain-'))

import channel_context as cc  # noqa: E402

_failed_names = []
# The space in the path makes sure the brain is quoted as a proper JSON string.
BRAIN = '/brains/My Second Brain'
BRAIN_FIELD = f'"brain":{json.dumps(BRAIN)}'


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failed_names.append(name)


def curl_bodies(block):
    """Every `-d '{...}'` body in the block, after joining its lines into one."""
    return re.findall(r"-d '(\{.*?\})'", ' '.join(block.split('\n')))


def reminder_body(block):
    """The parsed JSON body of the /reminders recipe, or None if missing or not JSON."""
    for body in curl_bodies(block):
        if '"delay_min"' in body and '"path"' not in body:
            try:
                return json.loads(body)
            except json.JSONDecodeError:
                return
    return


# Telegram, with the session's brain known.
telegram_block = cc.build_channel_block(
    'telegram', {'chat_id': '12345'}, telegram_running=True, port=7777, brain_root=BRAIN
)
check('Telegram: /reminders recipe names the brain path', BRAIN_FIELD in telegram_block)
telegram_body = reminder_body(telegram_block)
check('Telegram: /reminders body is valid JSON', isinstance(telegram_body, dict))
check(
    'Telegram: brain in the body is the session path', (telegram_body or {}).get('brain') == BRAIN
)
check(
    'Telegram: chat_id still points at the right person',
    (telegram_body or {}).get('chat_id') == '12345',
)
check('Telegram: points to the naota_schedule tool', 'naota_schedule' in telegram_block)
check(
    'Telegram: cancelling falls back to POST /reminders/cancel',
    'POST http://127.0.0.1:7777/reminders/cancel' in telegram_block,
)
check(
    'Telegram: the cancel fallback sends id and brain as form data',
    '--data-urlencode "id=<r_id>"' in telegram_block
    and f'--data-urlencode "brain={BRAIN}"' in telegram_block,
)
forbidden_paths = [
    'do NOT call DELETE',
    'do NOT guess a JSON body',
    'NEVER edit `Naota/reminders.json` directly',
]
check(
    'Telegram: DELETE, a guessed JSON body and editing reminders.json are all ruled out',
    all(warning in telegram_block for warning in forbidden_paths),
)
send_file_bodies = [body for body in curl_bodies(telegram_block) if '"path"' in body]
check(
    'Telegram: the send-file recipe gets no brain',
    send_file_bodies and all('"brain"' not in body for body in send_file_bodies),
)

# Telegram without a brain_root: the old shape, no brain, plus a warning.
plain_telegram_block = cc.build_channel_block(
    'telegram', {'chat_id': '1'}, telegram_running=True, port=7777
)
plain_telegram_body = reminder_body(plain_telegram_block)
check(
    'Telegram without brain_root: body has no brain field',
    isinstance(plain_telegram_body, dict) and 'brain' not in plain_telegram_body,
)
check(
    'Telegram without brain_root: notes that it lands in Brain Default',
    'Brain Default' in plain_telegram_block,
)

# Dashboard, with the session's brain known.
dashboard_block = cc.build_channel_block(
    'dashboard', telegram_running=True, port=7777, brain_root=BRAIN
)
check('Dashboard: /reminders recipe names the brain path', BRAIN_FIELD in dashboard_block)
dashboard_body = reminder_body(dashboard_block)
check(
    'Dashboard: /reminders body is valid JSON with the right brain',
    isinstance(dashboard_body, dict) and dashboard_body.get('brain') == BRAIN,
)

# Dashboard without a brain_root: no brain, as before.
plain_dashboard_body = reminder_body(
    cc.build_channel_block('dashboard', telegram_running=True, port=7777)
)
check(
    'Dashboard without brain_root: body has no brain field',
    isinstance(plain_dashboard_body, dict) and 'brain' not in plain_dashboard_body,
)

print()
if _failed_names:
    print('FAILED (%d): %s' % (len(_failed_names), ', '.join(_failed_names)))
    sys.exit(1)
print('ALL PASS')
