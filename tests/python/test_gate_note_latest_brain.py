"""A Naota Gate note goes to the brain the owner used most recently, never to a pinned chat's brain.

    python tests/run.py gate_note_latest_brain -v      (no network)

`chat_bridge` used to open the "From <AI>: <name>" conversation in the brain of
`list_sessions(limit=1)`. That list sorts pinned conversations first, so a chat pinned weeks ago
in a secondary brain won and claude.ai notes landed there (reported on 07/11 and again 22/11).
`sessions.brain_gan_nhat` is the "open brain" the MCP hub already relies on for Gate file
tools; notes and transcripts now rely on it as well.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='gate-note-brain-')

import chat_bridge as CB  # noqa: E402

_failures = []


def expect(name, cond, info=None):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  {info!r}'))
    if not cond:
        _failures.append(name)


class TwoBrainStore:
    """The side brain's pinned chat is listed first, yet the main brain is the one used last."""

    SESSIONS = (
        {'id': 'pinned', 'brain': 'Side Brain', 'pinned': 1},
        {'id': 'recent', 'brain': 'Main Brain', 'pinned': 0},
    )

    def __init__(self):
        self.created_in = []

    def list_sessions(self, limit=50, **_kw):
        return list(self.SESSIONS)[:limit]

    def brain_gan_nhat(self):
        return 'Main Brain'

    def get_session(self, sid):
        return None

    def create_session(self, brain, **kw):
        self.created_in.append(brain)
        return f's{len(self.created_in)}'


class StoreWithoutLatestBrain(TwoBrainStore):
    """An older store that predates `brain_gan_nhat`."""

    def brain_gan_nhat(self):
        raise AttributeError('older store')


class StoreWithNoChats(TwoBrainStore):
    SESSIONS = ()

    def brain_gan_nhat(self):
        return ''


# Keep the note ledger in memory so nothing is read from or written to disk.
CB._doc_so = lambda: {}
CB._ghi_so = lambda d: None

store = TwoBrainStore()
CB._phien_ghi_chep(store, 'claude.ai', 'Plan')
expect(
    "a Gate note opens in the brain used last, not the pinned chat's brain",
    store.created_in == ['Main Brain'],
    store.created_in,
)
expect(
    'an older store without the helper still gets a brain',
    CB._latest_brain(StoreWithoutLatestBrain()) == 'Side Brain',
)
expect(
    'no conversation at all falls back to the default brain name',
    CB._latest_brain(StoreWithNoChats()) == 'brain',
)

bridge_source = Path(CB.__file__).read_text(encoding='utf-8')
# With the Gate brain selector, both paths try the owner's chosen Gate brain first; when none is
# chosen they still end at `_latest_brain`, which is what the checks above cover.
expect(
    'no Gate path picks a brain from the pinned-first list any more',
    bridge_source.count('brain=brain or _latest_brain(st)') == 1
    and bridge_source.count('brain=_gate_brain(st)') == 1
    and 'return _fixed_brain() or _latest_brain(st)' in bridge_source,
)

if _failures:
    raise SystemExit(f'{len(_failures)} failed')
print('all ok')
