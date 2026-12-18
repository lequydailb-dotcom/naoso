"""The pet can wear an uploaded picture, which can also become the browser tab icon.

Owner's request: "thêm chức năng có thể upload hình riêng của pet, và hình đó sẽ có thể đổi
được favicon luôn để người ta phân biệt khi có nhiều naota". This drives the real settings
save and the real icon routes:
  - dashboard.pet.image only keeps a name the /avatars store really holds; "" clears it;
    paths and junk are never written.
  - /pet-icon, /favicon.ico and the served page use the picture while `favicon` is on, and
    fall back to the logo when it is off.
  - /pet-icon is public, because the login screen shows the tab icon before any session.
"""

from _paths import ROOT, SERVER  # noqa: F401
import json
import os
import tempfile
from pathlib import Path

state_dir = tempfile.mkdtemp(prefix='naota-pet-picture-')
os.environ['NAOTA_STATE_DIR'] = state_dir
os.environ['BRAINS_DIR'] = str(Path(state_dir) / 'brains')
os.environ['NAOTA_SESSIONS_DB'] = str(Path(state_dir) / 'sessions.db')

import main  # noqa: E402
import avatar_upload  # noqa: E402
import config as cfgmod  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def build_client():
    app = FastAPI()
    app.post('/settings')(main.settings_set)
    app.get('/pet-icon')(main.pet_icon)
    app.get('/favicon.ico')(main.favicon_ico)
    app.get('/')(main.root)
    return TestClient(app)


client = build_client()

PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64
stored_name = avatar_upload.luu(PNG_BYTES)
cache_key = stored_name.split('.')[0]


def save_pet(pet):
    """POST the pet settings the way the dashboard does; return what was persisted."""
    response = client.post(
        '/settings', data={'section': 'dashboard', 'data': json.dumps({'pet': pet})}
    )
    assert response.status_code == 200, response.text
    return cfgmod.read_settings()['dashboard']['pet']


def page_html():
    return client.get('/').text


# Nothing uploaded yet: the tab keeps the logo.
assert main._pet_icon_file() is None
assert '/pet-icon' not in page_html()

# A stored picture is accepted and the tab icon follows it (on by default).
pet = save_pet({'image': stored_name, 'favicon': True})
assert pet['image'] == stored_name and pet['favicon'] is True, pet
icon_response = client.get('/pet-icon')
assert (
    icon_response.status_code == 200 and icon_response.content == PNG_BYTES
), icon_response.status_code
assert client.get('/favicon.ico').content == PNG_BYTES
page = page_html()
assert '<link rel="icon" href="/pet-icon?v=' + cache_key + '">' in page, 'page icon link'
assert (
    '<link rel="apple-touch-icon" href="/pet-icon?v=' + cache_key + '">' in page
), 'apple icon link'

# Rejected values: a path, a name the store does not hold, markup, a non-string.
# The previously stored good name must survive each one.
for junk in ('../settings.json', '0123456789abcdef0123.png', 'x"><script>', 42):
    pet = save_pet({'image': junk})
    assert pet['image'] == stored_name, (junk, pet)

# Turning the switch off keeps the picture on the pet but returns the tab to the logo.
pet = save_pet({'favicon': False})
assert pet['image'] == stored_name and pet['favicon'] is False, pet
assert main._pet_icon_file() is None
assert client.get('/pet-icon').content != PNG_BYTES
assert '/pet-icon' not in page_html()

# Clearing the picture.
pet = save_pet({'image': '', 'favicon': True})
assert pet['image'] == '' and main._pet_icon_file() is None, pet

# Public, like /brand-logo, so the login screen gets the icon as well.
assert '/pet-icon' in main._AUTH_PUBLIC_EXACT
print(
    'OK - pet own picture: stored by name only, junk rejected, tab icon follows the switch, '
    'public route'
)
