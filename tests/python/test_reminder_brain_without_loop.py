"""Regression guard: a reminder fires even in a brain that never had a loop.

The reminder scheduler once took its brain list from the loop scheduler, and that list only
holds the default brain plus brains where a loop was created or switched at some point. A notify
reminder in a brain without loops sat at "pending" forever, while the same reminder in a brain
with one disabled loop went off on the next tick.

This file checks that:
- a due reminder in a loop-free brain under BRAINS_DIR goes off on the next tick;
- a due reminder in a brain folder outside BRAINS_DIR goes off too, and the scheduler keeps
  knowing that folder (it is registered at creation, so it survives a restart);
- the default brain, reachable as "brain" and by its path, is only ticked once.

    python tests/run.py reminder_brain_without_loop
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# main looks at BRAINS_DIR and the state folder while importing, so both are set beforehand.
brains_dir = Path(tempfile.mkdtemp(prefix='naota-rem-noloop-brains-'))
os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-rem-noloop-state-')
os.environ['BRAINS_DIR'] = str(brains_dir)

import main  # noqa: E402

failed_labels = []
sent_messages = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


async def record_send(chat_id, text, *args, **kwargs):
    sent_messages.append((chat_id, text))
    return True, ''


scheduler = main.reminders_feature
scheduler.deps.send_telegram = record_send
scheduler.deps.make_voice = None
scheduler.deps.send_file = None


def real_root(brain):
    return str(Path(main._brain_root(brain)).resolve())


def roots_of(brains):
    return [real_root(brain) for brain in brains]


def status_of(brain, reminder_id):
    store_file = Path(brain) / 'Naota' / 'reminders.json'
    rows = json.loads(store_file.read_text(encoding='utf-8'))['reminders']
    return next(row['status'] for row in rows if row['id'] == reminder_id)


def add_overdue(brain, text):
    """Create the reminder the usual way, then move its due time into the past."""
    new_id = scheduler._create(brain, text, due_at=main.time.time() + 60, allow_no_channel=True)[
        'id'
    ]
    stored = scheduler._load(brain)
    for row in stored['reminders']:
        if row['id'] == new_id:
            row['due_at'] = main.time.time() - 5
    scheduler._save(brain, stored)
    return new_id


def new_brain(folder):
    (folder / 'Naota').mkdir(parents=True)
    return folder


loopless_brain = new_brain(brains_dir / 'TEST-NoLoop')
check(
    'precondition: the test brain has no loops',
    not main.loop_feature.list_loops(str(loopless_brain)),
)
external_brain = new_brain(Path(tempfile.mkdtemp(prefix='naota-rem-noloop-outside-')))

# One reminder per kind of brain: where it lives, and the text that will be sent.
plan = {
    'inside': (str(loopless_brain), 'call the supplier'),
    'outside': (str(external_brain), 'pay the rent'),
    'default': ('brain', 'drink water'),
}
ids = {case: add_overdue(brain, text) for case, (brain, text) in plan.items()}

asyncio.run(scheduler.tick())
asyncio.run(scheduler.cho_viec_nen())

check(
    'the reminder in a loop-free BRAINS_DIR brain went off',
    status_of(str(loopless_brain), ids['inside']) != 'pending',
)
check(
    'the reminder in a loop-free outside brain went off',
    status_of(str(external_brain), ids['outside']) != 'pending',
)
check(
    'the reminder in the default brain still goes off',
    status_of(main._brain_root('brain'), ids['default']) != 'pending',
)


def times_sent(text):
    return sum(text in message for _chat, message in sent_messages)


check(
    'every reminder was sent exactly one time',
    all(times_sent(text) == 1 for _brain, text in plan.values()),
)

check(
    'after a reminder is created the outside brain stays on the scheduler list',
    str(external_brain.resolve()) in set(roots_of(main._background_brains())),
)
check(
    'a brain under BRAINS_DIR is not added to the loop registry',
    str(loopless_brain.resolve()) not in set(roots_of(main.loop_feature.scheduler_brains())),
)
visited = roots_of(scheduler._tick_brains())
check('a tick goes through each brain root only once', len(visited) == len(set(visited)))

print()
if failed_labels:
    print(f'FAILED {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('all passed')
