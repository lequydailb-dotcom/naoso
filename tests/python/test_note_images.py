"""Pictures pasted into a note go to images/, and the media sweeper has to leave them alone.

Run alone, offline:  python tests/run.py note_images

Uploading is the easy half. The risk is how long the picture survives afterwards.
`media_gc.media_dirs()` treats `attachments/` and `inbox/` as a disposable cache: by default it
removes files older than 30 days, or trims once the area passes 300MB, on the assumption that
nothing there is needed for the brain to stay whole. A note's picture breaks that assumption,
since the note links to it. Stored under attachments/, the picture would quietly turn into a grey
"image is gone" box a month later. Note pictures therefore go to `images/`, which the sweeper
never visits.

Pinned here: the logical folder `images` exists and receives uploads, it accepts raster formats
only, and the sweeper skips it even when its files are old.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import shutil
import sys
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-note-images-'))

import media_gc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('PASS: ' if passed else 'FAIL: ') + label
    if detail and not passed:
        line += '  | ' + str(detail)
    print(line)
    if not passed:
        failures.append(label)


# Part 1: the server knows a logical folder called `images`.
import main as _main  # noqa: E402

logical_folders = _main._THU_MUC_LOGIC
check("there is a logical folder 'images' the client can name", 'images' in logical_folders)
check(
    "'sources' and 'attachments' are still there",
    'sources' in logical_folders and 'attachments' in logical_folders,
)

# Part 2: real uploads through the HTTP route.
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(_main.app, base_url='http://127.0.0.1')


def upload(brain, folder, filename, body, mime):
    return client.post(
        '/files/upload',
        data={'brain': brain, 'folder': folder},
        files={'file': (filename, body, mime)},
    )


def listing(*parts):
    return os.listdir(os.path.join(*parts))


STAMP_NAME = '2026-09-11-15-04-22.webp'
note_brain = tempfile.mkdtemp(prefix='brain-img-')
first = upload(note_brain, 'images', STAMP_NAME, b'RIFFxxxxWEBPVP8 ', 'image/webp').json()
check('upload returns ok with the path it used', first.get('ok') and first.get('path'), first)
check('the returned path is inside images/', first.get('path', '').startswith('images/'), first)
check(
    'the file really is inside images/',
    os.path.isfile(os.path.join(note_brain, 'images', STAMP_NAME)),
    listing(note_brain),
)
check(
    'CANARY: does NOT create attachments/ (note images do not share the cache area)',
    not os.path.isdir(os.path.join(note_brain, 'attachments')),
    listing(note_brain),
)

# Pasting twice within one second yields the same timestamp name; the second must not replace
# the first.
second = upload(note_brain, 'images', STAMP_NAME, b'RIFFyyyyWEBPVP8 ', 'image/webp').json()
check(
    'CANARY: two images in the same second get distinct names, no overwrite',
    second.get('path') != first.get('path') and len(listing(note_brain, 'images')) == 2,
    second,
)

# Note pictures are rendered inline and an SVG can carry script, so images/ takes raster only.
svg_reply = upload(note_brain, 'images', 'evil.svg', b"<svg onload='alert(1)'/>", 'image/svg+xml')
check(
    'CANARY: an .svg upload to images/ is rejected with 400',
    svg_reply.status_code == 400,
    svg_reply.text,
)
check(
    'the rejected .svg is not written to disk',
    not any(name.endswith('.svg') for name in listing(note_brain, 'images')),
    listing(note_brain, 'images'),
)
bare_reply = upload(note_brain, 'images', 'blob', b'xxxx', 'application/octet-stream')
check(
    'a file with no image extension is rejected too', bare_reply.status_code == 400, bare_reply.text
)
# The raster-only rule belongs to images/ alone; attachments/ still accepts the SVG.
attachment_reply = upload(note_brain, 'attachments', 'doc.svg', b'<svg/>', 'image/svg+xml')
check(
    'other logical folders keep their old rules',
    attachment_reply.status_code == 200,
    attachment_reply.text,
)
shutil.rmtree(os.path.join(note_brain, 'attachments'), ignore_errors=True)

# A brain that already has a numbered folder such as "06 - Images" keeps using it.
numbered_brain = tempfile.mkdtemp(prefix='brain-img2-')
os.makedirs(os.path.join(numbered_brain, '06 - Images'))
numbered = upload(numbered_brain, 'images', 'a.webp', b'RIFF', 'image/webp').json()
check(
    "CANARY: reuses the existing '06 - Images' folder, no second folder",
    sorted(listing(numbered_brain)) == ['06 - Images'],
    sorted(listing(numbered_brain)),
)
check(
    'and the returned path points at that folder',
    '06 - Images/a.webp' in numbered.get('path', ''),
    numbered,
)

# Part 3: the sweeper. One stale picture in each of the three folders, dated 90 days back so it
# is well past the 30-day limit.
swept_brain = tempfile.mkdtemp(prefix='brain-gc-')
ninety_days_ago = time.time() - 90 * 86400
for folder in ('images', 'attachments', 'inbox'):
    os.makedirs(os.path.join(swept_brain, folder), exist_ok=True)
    stale = os.path.join(swept_brain, folder, 'old-image.webp')
    with open(stale, 'wb') as handle:
        handle.write(b'RIFF' * 100)
    os.utime(stale, (ninety_days_ago, ninety_days_ago))

cache_dirs = media_gc.media_dirs(swept_brain)
check(
    "CANARY: images/ is NOT in the sweeper's cache area",
    all(os.path.basename(path) != 'images' for path in cache_dirs),
    cache_dirs,
)
check('attachments/ and inbox/ are still the cache area', len(cache_dirs) == 2, cache_dirs)

report = media_gc.sweep(swept_brain, max_age_days=30, max_mb=0)
check(
    'the sweeper does delete old images in the cache area (the rule still runs)',
    report['files'] == 2,
    report,
)
check(
    'CANARY: the note image in images/ is STILL THERE after sweeping',
    os.path.isfile(os.path.join(swept_brain, 'images', 'old-image.webp')),
)
check(
    'the old image in attachments/ was swept (as designed before)',
    not os.path.isfile(os.path.join(swept_brain, 'attachments', 'old-image.webp')),
)

print()
if failures:
    print('FAIL - test_note_images: %d checks red' % len(failures))
    for label in failures:
        print('  - ' + label)
    sys.exit(1)
print('OK - test_note_images: all pass')
