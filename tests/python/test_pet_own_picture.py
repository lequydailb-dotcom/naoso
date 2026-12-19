"""An uploaded picture can dress the pet and also serve as the browser tab icon.

What the owner asked for: "thêm chức năng có thể upload hình riêng của pet, và hình đó sẽ có
thể đổi được favicon luôn để người ta phân biệt khi có nhiều naota". The real settings save
and the real icon routes are exercised:
  - dashboard.pet.image accepts only a name the /avatars store actually has; "" clears it;
    a path or any other junk is never stored.
  - /pet-icon, /favicon.ico and the page itself use the picture while `favicon` is on and go
    back to the logo once it is off.
  - /pet-icon needs no session, since the login screen already shows the tab icon.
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


def make_client():
    """A bare app that mounts only the four handlers this test needs."""
    app = FastAPI()
    routes = (
        ('post', '/settings', main.settings_set),
        ('get', '/pet-icon', main.pet_icon),
        ('get', '/favicon.ico', main.favicon_ico),
        ('get', '/', main.root),
    )
    for method, path, handler in routes:
        getattr(app, method)(path)(handler)
    return TestClient(app)


client = make_client()

PICTURE = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64
picture_name = avatar_upload.luu(PICTURE)
version_tag = picture_name.split('.')[0]


def store_pet(fields):
    """Send pet settings like the dashboard does and return the value that got saved."""
    form = {'section': 'dashboard', 'data': json.dumps({'pet': fields})}
    reply = client.post('/settings', data=form)
    assert reply.status_code == 200, reply.text
    return cfgmod.read_settings()['dashboard']['pet']


def html():
    return client.get('/').text


def icon_bytes(path):
    return client.get(path).content


# Before any upload the tab shows the logo.
assert main._pet_icon_file() is None
assert '/pet-icon' not in html()

# A picture from the store is taken, and the tab icon follows it (the switch defaults to on).
saved = store_pet({'image': picture_name, 'favicon': True})
assert saved['image'] == picture_name and saved['favicon'] is True, saved
pet_icon = client.get('/pet-icon')
assert pet_icon.status_code == 200 and pet_icon.content == PICTURE, pet_icon.status_code
assert icon_bytes('/favicon.ico') == PICTURE
served = html()
icon_href = '/pet-icon?v=' + version_tag
assert f'<link rel="icon" href="{icon_href}">' in served, 'page icon link'
assert f'<link rel="apple-touch-icon" href="{icon_href}">' in served, 'apple icon link'

# Each bad value (a path, an unknown name, markup, a number) must leave the good name alone.
for bad_value in ('../settings.json', '0123456789abcdef0123.png', 'x"><script>', 42):
    saved = store_pet({'image': bad_value})
    assert saved['image'] == picture_name, (bad_value, saved)

# Switch off: the pet keeps the picture, the tab goes back to the logo.
saved = store_pet({'favicon': False})
assert saved['image'] == picture_name and saved['favicon'] is False, saved
assert main._pet_icon_file() is None
assert icon_bytes('/pet-icon') != PICTURE
assert '/pet-icon' not in html()

# An empty name removes the picture.
saved = store_pet({'image': '', 'favicon': True})
assert saved['image'] == '' and main._pet_icon_file() is None, saved

# Open to everyone like /brand-logo, so the login screen gets the icon too.
assert '/pet-icon' in main._AUTH_PUBLIC_EXACT
print(
    'OK - pet own picture: stored by name only, junk rejected, tab icon follows the switch, '
    'public route'
)
