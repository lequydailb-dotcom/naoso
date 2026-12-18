"""Memory written by background work does not get the source of a chat that was open meanwhile.

    python tests/run.py memory_stamp_background

The bug: after a chat turn, `stamp_new_facts` attached the chat's source to every memory
changed since the turn started, including ones that a Kanban job, reminder or loop wrote in
the same brain during that time. Background work now announces itself
(`memory_control.background_writer`), and a memory changed while such work ran is left
without a source.

Pinned here:
  1. nothing else running: the chat stamps its memory;
  2. an `auto` or `full` writer in the same brain: a memory changed during its run is not
     stamped;
  3. a writer in another brain, a `suggest` writer, or one that finished before the change:
     the chat stamps;
  4. Kanban jobs, reminders and loops all run inside a writer span.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-mem-bg-'))

import memory_control as mc  # noqa: E402

failures = []


def check(label, passed, note=''):
    detail = f'  {str(note)[:300]}' if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


brains_dir = Path(tempfile.mkdtemp(prefix='naota-mem-bg-brains-'))
shop_brain = brains_dir / 'Shop'
home_brain = brains_dir / 'Home'
shop_memory = shop_brain / 'memory'
(shop_memory / 'facts').mkdir(parents=True)
(home_brain / 'memory' / 'facts').mkdir(parents=True)


def write_fact(slug, mtime=None):
    path = shop_memory / 'facts' / f'{slug}.md'
    path.write_text('---\ntype: business\n---\nKhách sỉ lấy hàng thứ Hai.\n', encoding='utf-8')
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def chat_stamp():
    """What the chat turn would stamp: facts changed in the last minute."""
    return mc.stamp_new_facts(
        shop_memory, source='chat 2026-11-09 (abc12345)', since=time.time() - 60
    )


def fresh_spans():
    mc._WRITER_SPANS.clear()


# ---- 1. Alone ----
fresh_spans()
write_fact('mot')
check('1. nothing else running: the chat stamps its memory', 'mot' in chat_stamp())

# ---- 2. A writer in the same brain ----
for mode in ('auto', 'full'):
    fresh_spans()
    slug = 'hai-' + mode
    with mc.background_writer(str(shop_brain), mode):
        write_fact(slug)
        stamped = chat_stamp()
    check(
        f'2. a {mode} job writing in this brain: its memory is not stamped',
        slug not in stamped,
        stamped,
    )

fresh_spans()
with mc.background_writer(str(shop_brain), 'auto'):
    write_fact('sau')
stamped = chat_stamp()
check(
    '2. still unstamped after the job ended, when the change fell inside its run',
    'sau' not in stamped,
    stamped,
)

# ---- 3. No overlap with this brain's writes ----
fresh_spans()
with mc.background_writer(str(home_brain), 'full'):
    write_fact('ba')
    stamped = chat_stamp()
check(
    "3. a job in another brain does not hold this brain's memories back", 'ba' in stamped, stamped
)

fresh_spans()
with mc.background_writer(str(shop_brain), 'suggest'):
    write_fact('bon')
    stamped = chat_stamp()
check(
    '3. a suggest job only reads: no span, the chat stamps',
    'bon' in stamped and not mc._WRITER_SPANS,
    stamped,
)

fresh_spans()
with mc.background_writer(str(shop_brain), 'auto'):
    pass
write_fact('nam', mtime=time.time() + 5)
stamped = chat_stamp()
check('3. a job that ended before the change does not hold it back', 'nam' in stamped, stamped)

# ---- 4. Every kind of background work opens a writer span ----
WRITER_CALL_SITES = (
    ('server/tasks.py', "memory_control.background_writer(task.get('brain_root')"),
    (
        'server/reminders.py',
        'memory_control.background_writer(root, level)',
    ),
    (
        'server/self_improve.py',
        "memory_control.background_writer(\n                    self.deps.brain_root(brain), loop.get('mode')",
    ),
)
for relative_path, snippet in WRITER_CALL_SITES:
    check(
        f'4. {relative_path} runs its work inside a writer span',
        snippet in (ROOT / relative_path).read_text(encoding='utf-8'),
    )

check(
    "4. the reminder span carries that reminder's own permission level",
    'level = muc_quyen_cua(rem)' in (ROOT / 'server/reminders.py').read_text(encoding='utf-8'),
)

own_source = (ROOT / 'tests' / 'python' / 'test_memory_stamp_background.py').read_text(
    encoding='utf-8'
)
check('no long dash', chr(0x2014) not in own_source and chr(0x2013) not in own_source)

if failures:
    raise SystemExit(f'{len(failures)} check(s) failed: {failures}')
print('all ok')
