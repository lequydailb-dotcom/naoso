"""The full-size copy of an uploaded avatar, shown when the agent or team avatar is zoomed.

    python tests/run.py avatar_full_copy      (no network)

The avatar proper is a 256px square crop. Alongside it the browser now sends the whole picture
(`full`, at most 2048px on the long side, redrawn so it carries no EXIF), stored in `avatars/full/`
under the avatar's own name and served at `/avatars/full/<name>`. Guarded here:
  1. `save_full` only accepts real images under its size cap, only for an avatar the store holds,
     and never replaces the first copy.
  2. `full_path` answers only for a valid avatar name that has a copy; older avatars have none.
  3. The upload route stores the copy, and a bad or oversize copy never fails the avatar upload.
  4. The read route serves the copy with the same cache and nosniff headers, and 404s for an older
     avatar or an odd name.
"""

import _paths  # noqa: F401  (adds server/ to sys.path)
import contextlib
import io
import os
import sys
import tempfile

state_dir = tempfile.mkdtemp(prefix='naota-avatar-full-')
os.environ['NAOTA_STATE_DIR'] = state_dir
os.environ['BRAINS_DIR'] = os.path.join(state_dir, 'brains')
os.environ['NAOTA_SESSIONS_DB'] = os.path.join(state_dir, 'sessions.db')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import avatar_upload  # noqa: E402

assert str(avatar_upload.DIR).startswith(state_dir), avatar_upload.DIR

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


WEBP_HEAD = b'RIFF\x24\x00\x00\x00WEBPVP8 '
JPEG_HEAD = b'\xff\xd8\xff\xe0'
PNG_HEAD = b'\x89PNG\r\n\x1a\n'


def webp(fill, size):
    return WEBP_HEAD + bytes([fill]) * size


SMALL = webp(1, 64)
BIG = webp(2, 4096)
BIG_JPG = JPEG_HEAD + b'\x03' * 4096
OLD = PNG_HEAD + b'\x04' * 64


def stem(avatar_name):
    return avatar_name.split('.')[0]


# ---- 1 and 2: the store ----
avatar = avatar_upload.luu(SMALL)
check('a fresh avatar has no full-size copy', avatar_upload.full_path(avatar) is None)
check('save_full stores the copy for a saved avatar', avatar_upload.save_full(avatar, BIG) is True)
copy_path = avatar_upload.full_path(avatar)
check(
    "the copy lives in avatars/full under the avatar's hash, with its own extension",
    copy_path is not None
    and copy_path.parent == avatar_upload.FULL_DIR
    and copy_path.name == stem(avatar) + '.webp'
    and copy_path.read_bytes() == BIG,
    copy_path,
)
check('the avatar itself is left alone', avatar_upload.duong_dan(avatar).read_bytes() == SMALL)
check(
    'the first copy wins: a second one is accepted but not written',
    avatar_upload.save_full(avatar, BIG_JPG) is True
    and avatar_upload.full_path(avatar).read_bytes() == BIG
    and not (avatar_upload.FULL_DIR / (stem(avatar) + '.jpg')).exists(),
)
jpeg_avatar = avatar_upload.luu(JPEG_HEAD + b'\x05' * 64)
check(
    'the copy may have another type than the avatar (JPEG where a browser cannot encode WEBP)',
    avatar_upload.save_full(jpeg_avatar, BIG_JPG)
    and avatar_upload.full_path(jpeg_avatar).name.endswith('.jpg'),
)
check(
    'CANARY: no copy is kept for an avatar the store does not have',
    avatar_upload.save_full('a' * 20 + '.png', BIG) is False
    and not any(avatar_upload.FULL_DIR.glob('aaaa*')),
)
png_avatar = avatar_upload.luu(OLD)
check(
    'CANARY: an SVG or HTML copy is refused (either could run script)',
    avatar_upload.save_full(png_avatar, b'<svg onload=alert(1)>') is False
    and avatar_upload.save_full(png_avatar, b'<html><script>') is False
    and avatar_upload.full_path(png_avatar) is None,
)
at_cap_plus_header = PNG_HEAD + b'\x00' * avatar_upload.FULL_MAX_BYTES
check(
    'an empty or oversize copy is refused',
    avatar_upload.save_full(png_avatar, b'') is False
    and avatar_upload.save_full(png_avatar, at_cap_plus_header) is False,
)
odd_names = ('../settings.json', avatar.upper(), avatar + '/..', 'full/' + avatar, None, 5, '')
check(
    'full_path rejects odd names, path tricks included',
    not any(avatar_upload.full_path(odd) for odd in odd_names),
)

# ---- 3 and 4: the routes, mounted on a bare app (none of the real app's jobs or engines) ----
import main  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

app = FastAPI()
app.post('/avatars/upload')(main.avatar_upload_post)
app.get('/avatars/full/{name}')(main.avatar_full_get)
app.get('/avatars/{name}')(main.avatar_get)
client = TestClient(app)


def upload(square, full=None, full_name='full.webp', full_type='image/webp'):
    files = {'file': ('avatar.webp', io.BytesIO(square), 'image/webp')}
    if full is not None:
        files['full'] = (full_name, io.BytesIO(full), full_type)
    return client.post('/avatars/upload', files=files)


def full_status(image):
    return client.get('/avatars/full/' + image).status_code


NEW_SMALL = webp(6, 64)
NEW_BIG = webp(7, 8192)
response = upload(NEW_SMALL, NEW_BIG)
body = response.json()
check(
    'uploading with a full copy returns the avatar name and full=true',
    response.status_code == 200
    and body.get('ok')
    and body.get('full') is True
    and body.get('image', '').endswith('.webp'),
    body,
)
served = client.get('/avatars/full/' + body.get('image', 'x'))
check(
    'the copy is served with its bytes, an image type, a long cache and nosniff',
    served.status_code == 200
    and served.content == NEW_BIG
    and served.headers.get('content-type', '').startswith('image/')
    and 'immutable' in served.headers.get('cache-control', '')
    and served.headers.get('x-content-type-options') == 'nosniff',
    served.headers,
)
check(
    'the avatar route still serves the small square',
    client.get('/avatars/' + body['image']).content == NEW_SMALL,
)

response = upload(SMALL + b'x')
no_copy = response.json()
check(
    'an older browser that sends no copy still uploads, with full=false',
    response.status_code == 200 and no_copy.get('ok') and no_copy.get('full') is False,
    no_copy,
)
check('an avatar without a copy is a 404 on the full route', full_status(no_copy['image']) == 404)

REJECTED_COPIES = (
    ('an SVG copy', b'<svg onload=alert(1)>'),
    ('an oversize copy', PNG_HEAD + b'\x00' * (avatar_upload.FULL_MAX_BYTES + 1)),
)
for label, copy_bytes in REJECTED_COPIES:
    response = upload(SMALL + label.encode(), copy_bytes, 'full.png', 'image/png')
    result = response.json()
    check(
        label + ' is dropped quietly and the avatar upload still succeeds',
        response.status_code == 200
        and result.get('ok')
        and result.get('full') is False
        and full_status(result['image']) == 404,
        result,
    )

real_write = avatar_upload._write_atomic


def no_room_for_copies(dest, data):
    if os.path.basename(os.path.dirname(str(dest))) == 'full':
        raise OSError(28, 'No space left on device')
    return real_write(dest, data)


avatar_upload._write_atomic = no_room_for_copies
try:
    response = upload(SMALL + b'disk', NEW_BIG + b'disk')
    result = response.json() if response.status_code == 200 else {}
    check(
        'CANARY: a disk with no room for the copy still saves the avatar (full=false)',
        response.status_code == 200
        and result.get('ok')
        and result.get('full') is False
        and client.get('/avatars/' + result.get('image', 'x')).status_code == 200,
        (response.status_code, response.text[:200]),
    )
finally:
    avatar_upload._write_atomic = real_write
check(
    'an odd name is a 404 on the full route',
    full_status('settings.json') == 404 and full_status('f' * 20 + '.png') == 404,
)

own_source = open(__file__, encoding='utf-8').read()
check(
    'this file contains no em or en dash',
    not any(dash in own_source for dash in (chr(0x2014), chr(0x2013))),
)

print()
if failed:
    print(f'{len(failed)} FAIL: ' + ', '.join(failed))
    sys.exit(1)
print('ALL PASS')
