"""Every brain keeps an up-to-date Naota/index.md, rebuilt only when something it lists moved.

    python tests/run.py ops_index_watch      (offline)

The bug: the operations index was refreshed only for brains the loop scheduler happened to
know about (the default brain, plus any brain that had ever had a loop). A brain without a
loop kept the index from its first day and showed "0 agents" while it actually had 18. Now
every brain is swept, but only those whose cheap stat-based signature changed are rebuilt,
a handful per tick.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import itertools
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-opsidx-state-'))

import ops_index_watch as w  # noqa: E402

_failures = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note) + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        _failures.append(label)


# Each write lands one second later than the previous one, so an edit made inside the same
# tick is still visible on filesystems with coarse mtime resolution.
_mtime_offsets = itertools.count(1)


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    stamp = time.time() + next(_mtime_offsets)
    os.utime(path, (stamp, stamp))
    os.utime(path.parent, (stamp, stamp))


def frontmatter(name):
    return f'---\nname: {name}\n---\n'


# ---- 1. The signature follows exactly the inputs the index lists ----------------------------
brain = Path(tempfile.mkdtemp(prefix='naota-opsidx-brain-'))
(brain / 'Naota').mkdir()


def signature():
    return w.brain_signature(brain, brain / 'agents', brain / 'workflows', brain / 'plugins')


initial_signature = signature()
expect('signature is stable when nothing changes', signature() == initial_signature)
write(brain / 'notes' / 'idea.md', 'a note')
expect('a note outside the capability folders does not move it', signature() == initial_signature)


def disable_email_skill():
    (brain / 'skills' / '.disabled').mkdir()
    (brain / 'skills' / 'email').rename(brain / 'skills' / '.disabled' / 'email')


CHANGES = [
    ('adding an agent', lambda: write(brain / 'agents' / 'seller.md', frontmatter('Seller'))),
    ('editing an agent', lambda: write(brain / 'agents' / 'seller.md', frontmatter('Seller v2'))),
    ('adding a workflow', lambda: write(brain / 'workflows' / 'daily.md', frontmatter('Daily'))),
    (
        'adding a skill',
        lambda: write(brain / 'skills' / 'email' / 'SKILL.md', frontmatter('email')),
    ),
    ('disabling a skill', disable_email_skill),
    (
        'adding a loop',
        lambda: write(brain / 'Naota' / 'loops' / 'watch.md', frontmatter('Watch')),
    ),
    ('a loop pausing itself', lambda: write(brain / 'Naota' / 'loop-state.json', '{}')),
    (
        'adding a brain plugin',
        lambda: write(brain / 'plugins' / 'calc' / 'plugin.yaml', 'name: calc\n'),
    ),
    ('editing the index by hand', lambda: write(brain / 'Naota' / 'index.md', 'x')),
    ('deleting the index by hand', lambda: (brain / 'Naota' / 'index.md').unlink()),
]
for label, make_change in CHANGES:
    before = signature()
    make_change()
    expect(f'{label} moves the signature', signature() != before)


# ---- 2. The watcher: only changed brains, within a budget, oldest first ---------------------
class FakeBrains:
    """Signatures and rebuild calls for a set of pretend brains, with a controllable clock."""

    def __init__(self, count):
        self.signatures = {f'b{n}': 's' for n in range(count)}
        self.rebuilt = []
        self.failing = set()
        self.now = 1000.0

    def signature_of(self, name):
        return self.signatures[name]

    def rebuild(self, name):
        self.rebuilt.append(name)
        return {'ok': name not in self.failing}

    def clock(self):
        return self.now


fake = FakeBrains(10)
all_brains = sorted(fake.signatures)
budget_watch = w.IndexWatcher(
    fake.signature_of, fake.rebuild, max_rebuilds=4, refresh_s=600, clock=fake.clock
)

first_sweep = budget_watch.sweep(all_brains)
expect('first sweep rebuilds at most the budget', len(first_sweep) == 4, first_sweep)
budget_watch.sweep(all_brains)
budget_watch.sweep(all_brains)
expect('three sweeps cover all ten brains once', sorted(fake.rebuilt) == all_brains, fake.rebuilt)
fake.rebuilt.clear()
expect(
    'an unchanged brain is not rebuilt again',
    budget_watch.sweep(all_brains) == [] and fake.rebuilt == [],
)

fake.signatures['b7'] = 's2'
expect(
    'only the brain that changed is rebuilt', budget_watch.sweep(all_brains) == ['b7'], fake.rebuilt
)

fake.failing.add('b3')
fake.signatures['b3'] = 's2'
budget_watch.sweep(all_brains)
fake.failing.clear()
expect('a failed rebuild is retried on the next sweep', budget_watch.sweep(all_brains) == ['b3'])

shared_signature = ['p1']
roomy_watch = w.IndexWatcher(
    fake.signature_of,
    fake.rebuild,
    shared_signature=lambda: shared_signature[0],
    max_rebuilds=20,
    refresh_s=600,
    clock=fake.clock,
)
roomy_watch.sweep(all_brains)
shared_signature[0] = 'p2'
expect(
    'a change every brain shares (a global plugin) rebuilds every brain',
    sorted(roomy_watch.sweep(all_brains)) == all_brains,
)

fake.now += 601
expect(
    'after refresh_s every brain is rebuilt anyway',
    sorted(roomy_watch.sweep(all_brains)) == all_brains,
)

roomy_watch.sweep(all_brains[:3])
expect('a brain that is gone is forgotten', set(roomy_watch._seen) == set(all_brains[:3]))


# ---- 3. End to end through main: a brain with NO loop gets a fresh index --------------------
import main  # noqa: E402

brains_dir = Path(tempfile.mkdtemp(prefix='naota-opsidx-brains-'))
main.BRAINS_DIR = str(brains_dir)
loopless_brain = brains_dir / 'PSC Advisor'
main._ensure_brain_scaffold(loopless_brain)
index_file = loopless_brain / 'Naota' / 'index.md'
(brains_dir / 'not-a-brain').mkdir()

main._ops_index_sweep()
expect('index exists for a brain with no loop', index_file.is_file())
expect(
    'it starts at 0 agents',
    '**Tổng quan:** 0 agents' in index_file.read_text(encoding='utf-8'),
)
for n in range(18):
    write(
        loopless_brain / 'agents' / f'agent-{n}.md',
        f'---\nname: Agent {n}\nrole: helper\n---\n',
    )
main._ops_index_sweep()
index_text = index_file.read_text(encoding='utf-8')
expect(
    'after new agents the next sweep lists all 18',
    '**Tổng quan:** 18 agents' in index_text,
    index_text[:300],
)
expect(
    'a folder that is not a brain gets no index',
    not (brains_dir / 'not-a-brain' / 'Naota').exists(),
)

rebuild_calls = []
real_rebuild = main._OPS_INDEX_WATCH._rebuild
main._OPS_INDEX_WATCH._rebuild = lambda name: rebuild_calls.append(name) or real_rebuild(name)
main._ops_index_sweep()
expect('a sweep with nothing changed does not rebuild', rebuild_calls == [], rebuild_calls)
main._OPS_INDEX_WATCH._rebuild = real_rebuild

if _failures:
    print(f'\nFAIL {len(_failures)}: ' + ', '.join(_failures))
    sys.exit(1)
print('\nOK - test_ops_index_watch: all pass')
