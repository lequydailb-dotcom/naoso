"""Mascot: the server must KEEP slider values and hand-picked colour codes.

The save path for `dashboard.pet` filters each key on its own (server/main.py). A
value the filter rejects disappears SILENTLY: the request still returns 200, the
screen still looks right thanks to localStorage, and only after a reload is the
setting gone. That is exactly how the "Very large" size got lost once. The size
slider changed from a NAME ("vua") to a NUMBER (96), so this test drives both the
save path and the read-back path for real."""

from _paths import ROOT, SERVER  # noqa: F401
import json
import os
import tempfile
from pathlib import Path

state_dir = tempfile.mkdtemp(prefix='naota-pet-test-')
os.environ['NAOTA_STATE_DIR'] = state_dir
os.environ['BRAINS_DIR'] = str(Path(state_dir) / 'brains')
os.environ['NAOTA_SESSIONS_DB'] = str(Path(state_dir) / 'sessions.db')

import main
import config as cfgmod
from fastapi import FastAPI
from fastapi.testclient import TestClient

settings_app = FastAPI()
settings_app.post('/settings')(main.settings_set)
client = TestClient(settings_app)


def save_pet(pet_fields):
    """POST the mascot settings like the dashboard does, then return what was stored."""
    response = client.post(
        '/settings', data={'section': 'dashboard', 'data': json.dumps({'pet': pet_fields})}
    )
    assert response.status_code == 200, response.text
    return cfgmod.read_settings()['dashboard']['pet']


stored = save_pet(
    {
        'shape': 'star',
        'palette': 'custom',
        'color': '#FA4F05',
        'size': 96,
        'eye': 'custom',
        'eyeColor': '#2A62B0',
        'eyeSize': 1.3,
        'side': 'left',
        'pos': 0.4,
        'enabled': True,
    }
)
assert stored['size'] == 96 and stored['eyeSize'] == 1.3, stored
assert stored['palette'] == 'custom' and stored['color'] == '#fa4f05', stored
assert stored['eye'] == 'custom' and stored['eyeColor'] == '#2a62b0', stored

# Values are clamped to the ranges pet.js uses (44-150 px, eye factor 0.8-1.5).
stored = save_pet({'size': 999, 'eyeSize': 9})
assert stored['size'] == 150 and stored['eyeSize'] == 1.5, stored
stored = save_pet({'size': 1, 'eyeSize': 0.01})
assert stored['size'] == 44 and stored['eyeSize'] == 0.8, stored

# Older clients still send the named steps, and those are still accepted.
stored = save_pet({'size': 'rat_lon', 'eyeSize': 'to'})
assert stored['size'] == 'rat_lon' and stored['eyeSize'] == 'to', stored

# Junk is kept out: broken colour codes, a bool posing as a number, odd characters.
stored = save_pet({'color': 'red"><script>', 'eyeColor': '#12345', 'size': True, 'palette': '<b>'})
assert stored['color'] == '#fa4f05' and stored['eyeColor'] == '#2a62b0', stored
assert stored['size'] == 'rat_lon' and stored['palette'] == 'custom', stored

# The mascot's default look generation (pet.js LOOK, 1.60.0) only takes a small whole number;
# anything else leaves the last good value in place.
for sent_look in (2, '2', True, 500):
    stored = save_pet({'look': sent_look})
    assert stored['look'] == 2, stored
print('OK - pet settings: slider numbers, custom colors, clamping, legacy keys, junk rejection')
