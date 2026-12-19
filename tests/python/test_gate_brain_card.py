"""Server half of the brain picker on the Naota Gate card.

    python tests/run.py gate_brain_card -v      (offline)

The Connections page draws the card from GET /gate/brains. POST /gate/default-brain stores what the
owner picked under `gate_default_brain` in settings.json: a brain folder, or "" for "Brain used
last". Covered here: saving and reading back, refusing a brain that does not exist on this machine,
and keeping the card hidden unless the Naota Gate package is installed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

WORK = Path(tempfile.mkdtemp(prefix='gate-brain-card-'))
BRAIN_FOLDERS = ['Brain Default', 'Cá Nhân']
for folder in BRAIN_FOLDERS:
    (WORK / 'brains' / folder).mkdir(parents=True, exist_ok=True)
(WORK / 'state').mkdir(parents=True, exist_ok=True)
os.environ['NAOTA_STATE_DIR'] = str(WORK / 'state')
os.environ['BRAINS_DIR'] = str(WORK / 'brains')

from fastapi.testclient import TestClient  # noqa: E402

import gate_brain  # noqa: E402
import main  # noqa: E402
import packs  # noqa: E402
import plugins_host  # noqa: E402

main.cfgmod.gate_active = lambda: False
failed = []


def check(label, passed, detail=None):
    note = f'  ({detail!r})' if not passed and detail is not None else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{note}")
    if not passed:
        failed.append(label)


client = TestClient(main.app, base_url='http://127.0.0.1:8080')


def card():
    return client.get('/gate/brains').json()


def pick(value):
    return client.post('/gate/default-brain', json={'brain': value})


def stored():
    return main.cfgmod.read_settings().get(gate_brain.SETTINGS_KEY)


def gate_folder():
    return (gate_brain.default_brain() or {}).get('folder')


# Fresh machine: both brains listed, nothing chosen, no package.
state = card()
listed = [entry['folder'] for entry in state.get('brains') or []]
check('every brain shows up on the card with its folder and name', listed == BRAIN_FOLDERS, state)
check(
    "with no pick yet the default is empty, meaning 'Brain used last'",
    state.get('default') == '' and not state.get('default_missing'),
)
check('the card is hidden while the Naota Gate package is absent', state.get('installed') is False)

# Choosing a real brain.
resp = pick('Cá Nhân')
check(
    'picking a brain is answered with ok',
    resp.status_code == 200 and resp.json().get('ok'),
    resp.text,
)
check('the pick is written to settings.json', stored() == 'Cá Nhân')
check('reading the card again returns the pick', card().get('default') == 'Cá Nhân')
check('the Gate itself switches to that brain', gate_folder() == 'Cá Nhân')

# Bad input leaves the stored pick alone.
resp = pick('../state')
check(
    'a brain missing from this machine gets refused',
    resp.status_code == 400 and not resp.json().get('ok'),
    resp.text,
)
check('the earlier pick survives the refusal', stored() == 'Cá Nhân')
check('a non-text value gets refused', pick(5).status_code == 400)

resp = pick('')
check(
    "clearing the pick returns to 'Brain used last'",
    resp.json().get('ok') and stored() == '' and gate_brain.default_brain() is None,
)

# A stored brain whose folder was removed later.
main.cfgmod.update_settings({gate_brain.SETTINGS_KEY: 'Gone'})
state = card()
check(
    'a picked brain that no longer exists is flagged for the card',
    state.get('default') == 'Gone' and state.get('default_missing') is True,
    state,
)
check('meanwhile the Gate uses the brain used last', gate_brain.default_brain() is None)

# Pretend the Naota Gate package is installed: the card appears and links to its page.
plugin_dir = WORK / 'packs' / 'naota.gate' / 'plugins' / 'naota-gate'
plugin_dir.mkdir(parents=True)
packs.plugin_dirs = lambda: [('naota.gate', plugin_dir)]
plugins_host.describe = lambda *a, **k: [{'slug': 'naota-gate', 'page': '/ext/naota-gate/'}]
state = card()
check(
    'installing the Naota Gate package makes the card visible',
    state.get('installed') is True,
    state,
)
check('the card links to the page of the package', state.get('page') == '/ext/naota-gate/', state)

print(f'FAILED: {len(failed)}' if failed else 'all ok')
sys.exit(1 if failed else 0)
