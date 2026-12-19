"""Curator only works on brains that are still in use.

Run by hand or in CI with `python tests/run.py curator_targets`.

Why: learn_config['brains'] only ever grows. Every chat in a new brain appends it (see the
enqueue in learn.py) and nothing removes it. Each curator round then runs a full Wiki LINT agent
session per listed brain. One real July: 22 curator rounds burned 97M tokens over 4 brains, one of
which was a path that no longer existed and two of which the owner had left alone for three weeks.

The trap to avoid: brain folder mtime is NOT a usage signal, because the curator itself writes
Naota/learn-log every round. Judging by folder mtime makes every brain look busy and the curator
keeps justifying its own runs. Only Memory/conversations (left by a real person) counts.

What is pinned here:
- a brain whose folder is gone is dropped;
- a brain silent for longer than stale_days is dropped;
- a brain chatted in just now is kept;
- a fresh learn-log does NOT revive a cold brain (the trap above);
- stale_days = 0 turns the age filter off (missing folders are still dropped);
- every skip comes with a reason that can be logged.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import re
import sys
import tempfile
import time
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix='naota-curator-')
os.environ['NAOTA_STATE_DIR'] = _TMP

import learn  # noqa: E402

DAY = 86400
BRAINS_DIR = Path(_TMP) / 'brains'
failed = []


def check(label, passed):
    print(('  OK   ' if passed else '  FAIL ') + label)
    if not passed:
        failed.append(label)


def _touch_aged(folder, filename, text, age_days):
    """Write one file under `folder` and push its mtime `age_days` into the past."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / filename
    target.write_text(text, encoding='utf-8')
    stamp = time.time() - age_days * DAY
    os.utime(target, (stamp, stamp))


def fake_brain(name, chat_age=None, log_age=None):
    """Build a fake brain folder. chat_age=None leaves out Memory/conversations entirely."""
    brain = BRAINS_DIR / name
    (brain / 'Naota').mkdir(parents=True, exist_ok=True)
    traces = (
        (chat_age, brain / 'Memory' / 'conversations', '2026-07-01.md', 'chat'),
        (log_age, brain / 'Naota' / 'learn-log', '2026-07-25.md', 'curator ghi'),
    )
    for age, folder, filename, text in traces:
        if age is not None:
            _touch_aged(folder, filename, text, age)
    return str(brain)


def _feature():
    """A LearnFeature wired to stubs; brain_root hands the absolute path straight back."""
    stubs = learn.LearnDeps(
        build_system_prompt=lambda brain: 'SYS',
        brain_root=lambda brain: brain,
        brain_memory_dir=lambda brain: Path(brain) / 'Memory',
        resolve_subfolder=lambda *a: 'Wiki',
        aux_model=lambda: None,
        atomic_write_text=lambda p, t: Path(p).write_text(t, encoding='utf-8'),
        sessions_store=None,
        state_dir=Path(_TMP),
        readonly_tools=['Read', 'Glob', 'Grep'],
    )
    return learn.LearnFeature(stubs)


def _targets(feature, brains, stale_days):
    return feature._curator_targets({'brains': brains, 'curator': {'stale_days': stale_days}})


active = fake_brain('active', chat_age=0)
cold = fake_brain('stale', chat_age=21)
# Cold brain whose learn-log the curator itself just touched: it must stay cold.
cold_with_new_log = fake_brain('stale-freshlog', chat_age=30, log_age=0)
gone = str(BRAINS_DIR / 'khong-ton-tai')

curator = _feature()

picked, skipped = _targets(curator, [active, cold, cold_with_new_log, gone], 14)
check('keeps the brain chatted in today', active in picked)
check('drops the brain silent for 21 days', cold not in picked)
check('drops the brain whose folder is gone', gone not in picked)
check('a fresh learn-log does NOT revive a cold brain', cold_with_new_log not in picked)
check('exactly one brain is left to run', len(picked) == 1)
check('every skip has a reason (3 of them)', len(skipped) == 3)
check("the missing brain is reported as 'không còn'", any('không còn' in s for s in skipped))
check("the cold brain is reported as 'im lặng'", any('im lặng' in s for s in skipped))

# With stale_days = 0 age no longer matters, yet a folder that is gone is still skipped.
picked_no_age, _ = _targets(curator, [active, cold, gone], 0)
check('stale_days=0 keeps the cold brain too', cold in picked_no_age and active in picked_no_age)
check('stale_days=0 still drops the missing folder', gone not in picked_no_age)

# A brand new brain has never been chatted in, so it has no conversations yet: not cold.
fresh = fake_brain('brand-new')
picked_fresh, _ = _targets(curator, [fresh], 14)
check('a brain with no conversations yet is not dropped by mistake', fresh in picked_fresh)

# The shipped defaults must declare stale_days and curator_tick must use this filter.
learn_source = SERVER.joinpath('learn.py').read_text(encoding='utf-8')
has_default = re.search(r'["\']stale_days["\']: 14', learn_source) is not None
check('default config declares stale_days', has_default)
check('curator_tick goes through the filter', 'self._curator_targets(conf)' in learn_source)

print()
if failed:
    print(f'FAILED {len(failed)}: ' + '; '.join(failed))
    sys.exit(1)
print('PASS - tat ca')
