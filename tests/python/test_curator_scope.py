"""Curator looks only at the wiki notes that really changed instead of rereading the whole wiki.

Run by hand or in CI with `python tests/run.py curator_scope`.

Measured on a real brain ("My Second Brain"): every curator round reread the full wiki as if it
had never seen it, so the cost followed the SIZE of the brain, not how much had changed. Early
July a round cost 2.46M tokens, late July 5.22M, double in three weeks, while the number of turns
only went up 16% (37 to 43): each turn carried a bigger context because each round reread it all.
Meanwhile on 7 of the last 14 days no wiki note changed, and busy days touched 2 to 7 of 174 notes.

Pinned here:
- no baseline yet: full scan;
- nothing changed: the round is SKIPPED (no agent is spawned);
- some notes changed: only those notes are inspected;
- a note deleted or renamed: full scan (a broken wikilink does not show up in mtimes);
- the periodic full scan still happens when due (cross page problems pile up slowly);
- a skipped round KEEPS the old baseline, otherwise earlier edits would be swallowed for good;
- an empty wiki: skip, no agent.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import re
import sys
import tempfile
import time
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix='naota-cscope-')
os.environ['NAOTA_STATE_DIR'] = _TMP

import learn  # noqa: E402

DAY = 86400
failed = []


def check(label, passed):
    print(('  OK   ' if passed else '  FAIL ') + label)
    if not passed:
        failed.append(label)


BRAIN = str(Path(_TMP) / 'brain')
WIKI = Path(BRAIN) / 'Wiki'
WIKI.mkdir(parents=True, exist_ok=True)


def write_note(rel, age_days=0):
    """Create or overwrite a wiki note and date its mtime `age_days` back."""
    target = WIKI / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('noi dung', encoding='utf-8')
    stamp = time.time() - age_days * DAY
    os.utime(target, (stamp, stamp))
    return target


def _feature():
    stubs = learn.LearnDeps(
        build_system_prompt=lambda b: 'SYS',
        brain_root=lambda b: b,
        brain_memory_dir=lambda b: Path(b) / 'Memory',
        resolve_subfolder=lambda root, pat, default: str(Path(root) / 'Wiki'),
        aux_model=lambda: None,
        atomic_write_text=lambda p, t: Path(p).write_text(t, encoding='utf-8'),
        sessions_store=None,
        state_dir=Path(_TMP),
        readonly_tools=['Read', 'Glob', 'Grep'],
    )
    return learn.LearnFeature(stubs)


curator = _feature()
config = {'curator': {'full_every_days': 30, 'state': {}}}
marks = config['curator']['state']


def scope(brain=BRAIN):
    return curator._curator_scope(config, brain)


def baseline_from_disk(last_full):
    """Record the wiki as it is on disk now, the way run_curator does after a full round."""
    files, signature = curator._wiki_scan(BRAIN)
    marks[BRAIN] = {
        'last_scan': time.time(),
        'last_full': last_full,
        'sig': signature,
        'n': len(files),
    }


for rel in ('a.md', 'b.md', 'sub/c.md'):
    write_note(rel, age_days=10)

# 1. No baseline at all yet: everything gets scanned.
first = scope()
check('first round scans everything', first['mode'] == 'full')
check('first round says why', 'lần đầu' in first['reason'])

# Store the baseline exactly as run_curator would after that full round.
started = time.time()
marks[BRAIN] = {'last_scan': started, 'last_full': started, 'sig': first['sig'], 'n': first['n']}

# 2. Nothing touched since: the whole round is dropped.
idle = scope()
check('nothing changed: round SKIPPED', idle['mode'] == 'skip')
check('idle round says why', 'không đổi' in idle['reason'])

# 3. One note edited: only that one is looked at.
time.sleep(0.02)
write_note('b.md')
one_edit = scope()
check('an edited note gives an incremental round', one_edit['mode'] == 'incremental')
check('the list holds exactly that note', one_edit['changed'] == ['b.md'])
check('the reason gives changed out of total', '1/3' in one_edit['reason'])

# A newly created note has to be caught as well.
time.sleep(0.02)
write_note('moi.md')
with_new = scope()
check('a NEW note is caught too', sorted(with_new['changed']) == ['b.md', 'moi.md'])
check('adding notes does NOT force a full scan (daily work)', with_new['mode'] == 'incremental')

# 4. Deleting a note forces a full scan because links to it may now be broken.
marks[BRAIN].update(sig=with_new['sig'], n=with_new['n'], last_scan=time.time())
(WIKI / 'moi.md').unlink()
after_delete = scope()
check('deleting a note forces a full scan', after_delete['mode'] == 'full')
check(
    'the delete reason mentions links',
    'xoá' in after_delete['reason'] or 'đổi tên' in after_delete['reason'],
)

# Renaming behaves the same: the remaining files keep their mtimes.
baseline_from_disk(last_full=time.time())
os.rename(WIKI / 'a.md', WIKI / 'a-doi-ten.md')
check('renaming a note forces a full scan', scope()['mode'] == 'full')

# 5. When the periodic full scan is due it runs even with no change.
baseline_from_disk(last_full=time.time() - 31 * DAY)
overdue = scope()
check('an overdue full scan runs although nothing changed', overdue['mode'] == 'full')
check('the overdue reason says so', 'toàn bộ' in overdue['reason'])
# full_every_days=0 switches the periodic scan off.
config['curator']['full_every_days'] = 0
check('full_every_days=0 stops forcing full scans', scope()['mode'] == 'skip')
config['curator']['full_every_days'] = 30

# 6. An empty wiki is skipped.
empty_brain = str(Path(_TMP) / 'brain-rong')
(Path(empty_brain) / 'Wiki').mkdir(parents=True, exist_ok=True)
check('an empty wiki is skipped', scope(empty_brain)['mode'] == 'skip')

# 7. The trap: a skipped round must leave the baseline where it was. If a skip also moved
# last_scan to now, notes edited before it and not yet inspected would fall out of the window
# and never be linted, without any trace.
learn_source = SERVER.joinpath('learn.py').read_text(encoding='utf-8')
moves_mark_only_on_scan = re.search(
    r"if not skipped:\n(?:\s*#[^\n]*\n)*\s*mark\['last_scan'\]", learn_source
)
check('run_curator moves the baseline only after a real scan', moves_mark_only_on_scan is not None)
check('run_curator asks _curator_scope', 'scope = self._curator_scope(conf, brain)' in learn_source)
check('the incremental prompt lists the notes', 'NOTE MỚI ĐỔI:' in learn_source)
check('the incremental prompt forbids a full reread', 'KHÔNG quét lại cả wiki' in learn_source)
default_full_days = re.search(r'["\']full_every_days["\']: 30', learn_source)
check('default config has full_every_days', default_full_days is not None)
check('run_curator stores the note count', "mark['n'] = scope.get('n', 0)" in learn_source)

print()
if failed:
    print(f'FAILED {len(failed)}: ' + '; '.join(failed))
    sys.exit(1)
print('PASS - tat ca')
