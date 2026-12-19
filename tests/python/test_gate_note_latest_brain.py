"""Notes from Naota Gate land in the brain used most recently, not in the brain of a pinned chat.

    python tests/run.py gate_note_latest_brain -v      (offline)

The "From <AI>: <name>" conversation used to be opened by `chat_bridge` in whatever brain topped
`list_sessions(limit=1)`. Pinned chats sort to the top of that list, so an old pinned chat in a
secondary brain kept winning and claude.ai notes went there (seen on 07/11, then again on 22/11).
Now notes and transcripts use `sessions.brain_gan_nhat`, the same "open brain" that the MCP hub
uses for the Gate file tools.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='gate-note-brain-')

import chat_bridge as CB  # noqa: E402

problems = []


def expect(label, passed, detail=None):
    print(f"{'ok  ' if passed else 'FAIL'} {label}" + ('' if passed else f'  {detail!r}'))
    if not passed:
        problems.append(label)


class FakeStore:
    """Lists a pinned chat of Side Brain first, while Main Brain is the one touched last."""

    rows = (
        {'id': 'pinned', 'brain': 'Side Brain', 'pinned': 1},
        {'id': 'recent', 'brain': 'Main Brain', 'pinned': 0},
    )
    latest = 'Main Brain'

    def __init__(self):
        self.opened = []

    def list_sessions(self, limit=50, **_kw):
        return list(self.rows)[:limit]

    def brain_gan_nhat(self):
        return self.latest

    def get_session(self, sid):
        return None

    def create_session(self, brain, **kw):
        self.opened.append(brain)
        return f's{len(self.opened)}'


class LegacyStore(FakeStore):
    """A store written before `brain_gan_nhat` existed."""

    def brain_gan_nhat(self):
        raise AttributeError('older store')


class EmptyStore(FakeStore):
    rows = ()
    latest = ''


# The note ledger lives in memory only: no disk reads, no disk writes.
CB._doc_so = lambda: {}
CB._ghi_so = lambda d: None

fresh = FakeStore()
CB._phien_ghi_chep(fresh, 'claude.ai', 'Plan')
expect(
    'the Gate note goes to the brain used last instead of the brain of the pinned chat',
    fresh.opened == ['Main Brain'],
    fresh.opened,
)
expect(
    'a store lacking the helper still ends up with a brain',
    CB._latest_brain(LegacyStore()) == 'Side Brain',
)
expect(
    'with no conversations at all the plain brain name is used',
    CB._latest_brain(EmptyStore()) == 'brain',
)

# The Gate brain selector is tried first on both paths; with nothing chosen they still reach
# `_latest_brain`, which the checks above already exercise.
source = Path(CB.__file__).read_text(encoding='utf-8')
expect(
    'none of the Gate paths takes its brain from the pinned-first list anymore',
    source.count('brain=brain or _latest_brain(st)') == 1
    and source.count('brain=_gate_brain(st)') == 1
    and 'return _fixed_brain() or _latest_brain(st)' in source,
)

if problems:
    raise SystemExit(f'{len(problems)} failed')
print('all ok')
