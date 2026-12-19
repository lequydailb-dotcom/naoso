"""A pending reminder can be handed to another assistant through an update, or back to Naota.

What this file pins down:
  - update(agent=<slug>) saves the slug, the live view reports it, the other fields stay put;
  - update(agent=AGENT_CLEAR) drops the assistant, so the job runs as Naota once more;
  - a slug shaped like a path is rejected and the job is left as it was;
  - an update without `agent` keeps whichever assistant is set;
  - the /reminders/update route reads an `agent` form field and forwards it.

    python tests/run.py reminder_agent_handoff
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import inspect
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reminder-agent-state-')

import once_ledger  # noqa: E402
import reminders  # noqa: E402

ledger_dir = Path(tempfile.mkdtemp(prefix='naota-reminder-agent-ledger-'))
once_ledger.configure(ledger_dir / 'ledger.sqlite3')

failures = []
BRAIN_DIR = str(Path(tempfile.mkdtemp(prefix='naota-reminder-agent-brain-')))
HELPER = 'sales-helper'


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def no_model():
    return None


def no_brains():
    return []


no_tools = []


async def silent_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    return True, ''


feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: BRAIN_DIR,
        atomic_write_text=write_file,
        send_telegram=silent_send,
        build_system_prompt=lambda _brain: '',
        aux_model=no_model,
        safe_tools=no_tools,
        readonly_tools=no_tools,
        scheduler_brains=no_brains,
    )
)

created = feature._create(
    'b',
    'Remind the customer list',
    cron='0 9 * * *',
    chat_id='web:s1',
    mode='task',
    label='Care',
    allow_no_channel=True,
)
reminder_id = created['id']
expect('a new job runs as Naota', not created.get('agent'))


def update(**fields):
    return feature.update('b', reminder_id, **fields)


def assigned(result, slug):
    return result['ok'] and result['reminder']['agent'] == slug


result = update(agent=HELPER)
expect('agent is stored and shown', assigned(result, HELPER))
expect(
    'other fields stay',
    result['reminder']['chat_id'] == 'web:s1' and result['reminder']['cron'] == '0 9 * * *',
)

expect('an update without agent keeps the assistant', assigned(update(label='Care 2'), HELPER))

result = update(agent='../etc/passwd')
expect('a path is refused', not result['ok'] and result['error'])
expect('and nothing changed', feature.live_views('b')[0]['agent'] == HELPER)

# The sentinel must never collide with a real slug, while a slug spelled "none" is legitimate.
expect('AGENT_CLEAR can never be a real slug', reminders.agent_slug(reminders.AGENT_CLEAR) == '')
expect(
    "an assistant named 'none' is assigned, not read as clear",
    assigned(update(agent='none'), 'none'),
)
expect('AGENT_CLEAR gives the job back to Naota', assigned(update(agent=reminders.AGENT_CLEAR), ''))

feature_source = inspect.getsource(reminders.RemindersFeature)
expect(
    'the route takes an agent form field',
    'agent: str = Form(None)' in feature_source
    and 'call=call,\n                agent=agent,\n            )' in feature_source,
)

if failures:
    print(f'\nFAIL - {len(failures)}: {failures}')
    sys.exit(1)
print('\nOK - test_reminder_agent_handoff')
