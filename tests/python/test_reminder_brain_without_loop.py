"""Regression: reminders fire in brains that have never had a loop.

The reminder scheduler used to borrow its list of brains from the loop scheduler, which only
knows the default brain and brains where a loop was once created or toggled. A notify
reminder in a loop-free brain therefore stayed "pending" forever, while the very same
reminder in a brain holding one disabled loop fired on the next tick.

Covered:
- a due reminder in a loop-free brain under BRAINS_DIR fires on the next tick;
- a due reminder in a brain folder OUTSIDE BRAINS_DIR fires as well, and that folder stays
  known to the scheduler (it is registered on create, so a restart keeps it);
- the default brain, reachable both as "brain" and by its path, is ticked only once.

Run:
    python tests/python/test_reminder_brain_without_loop.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# main reads BRAINS_DIR and the state dir at import time, so set both first.
STATE_DIR = tempfile.mkdtemp(prefix='naota-rem-noloop-state-')
BRAINS_DIR = tempfile.mkdtemp(prefix='naota-rem-noloop-brains-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['BRAINS_DIR'] = BRAINS_DIR

import main  # noqa: E402

failures = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


delivered = []


async def capture_send(chat_id, text, *args, **kwargs):
    delivered.append((chat_id, text))
    return True, ''


feature = main.reminders_feature
feature.deps.send_telegram = capture_send
feature.deps.make_voice = None
feature.deps.send_file = None


def resolved_root(brain):
    return str(Path(main._brain_root(brain)).resolve())


def reminder_status(brain, reminder_id):
    data = json.loads((Path(brain) / 'Naota' / 'reminders.json').read_text(encoding='utf-8'))
    return next(item for item in data['reminders'] if item['id'] == reminder_id)['status']


def create_overdue_reminder(brain, text):
    """Create a reminder normally, then backdate it so the next tick finds it due."""
    created = feature._create(brain, text, due_at=main.time.time() + 60, allow_no_channel=True)
    data = feature._load(brain)
    for item in data['reminders']:
        if item['id'] == created['id']:
            item['due_at'] = main.time.time() - 5
    feature._save(brain, data)
    return created['id']


def make_brain_folder(path):
    (path / 'Naota').mkdir(parents=True)
    return path


inside_brain = make_brain_folder(Path(BRAINS_DIR) / 'TEST-NoLoop')
expect(
    'setup: the loop-free brain has no loop', not main.loop_feature.list_loops(str(inside_brain))
)
outside_brain = make_brain_folder(Path(tempfile.mkdtemp(prefix='naota-rem-noloop-outside-')))

# (brain, reminder text) for each case; ids are filled in once created.
CASES = {
    'inside': (str(inside_brain), 'call the supplier'),
    'outside': (str(outside_brain), 'pay the rent'),
    'default': ('brain', 'drink water'),
}
reminder_ids = {key: create_overdue_reminder(brain, text) for key, (brain, text) in CASES.items()}

asyncio.run(feature.tick())
asyncio.run(feature.cho_viec_nen())

expect(
    'a due reminder in a BRAINS_DIR brain without loops fires',
    reminder_status(str(inside_brain), reminder_ids['inside']) != 'pending',
)
expect(
    'a due reminder in an outside brain without loops fires',
    reminder_status(str(outside_brain), reminder_ids['outside']) != 'pending',
)
expect(
    'a due reminder in the default brain still fires',
    reminder_status(main._brain_root('brain'), reminder_ids['default']) != 'pending',
)
expect(
    'each reminder is delivered exactly once',
    all(
        sum(text in message for _chat, message in delivered) == 1 for _brain, text in CASES.values()
    ),
)

scheduled_roots = {resolved_root(brain) for brain in main._background_brains()}
expect(
    'the outside brain stays on the scheduler list after creating a reminder',
    str(outside_brain.resolve()) in scheduled_roots,
)
loop_registry_roots = {resolved_root(brain) for brain in main.loop_feature.scheduler_brains()}
expect(
    'a BRAINS_DIR brain is not written to the loop registry',
    str(inside_brain.resolve()) not in loop_registry_roots,
)
ticked_roots = [resolved_root(brain) for brain in feature._tick_brains()]
expect('one tick visits each brain root once', len(ticked_roots) == len(set(ticked_roots)))

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    sys.exit(1)
print('all passed')
