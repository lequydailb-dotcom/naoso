"""Zalo OA photos that the bot could not see.

    python tests/run.py zalo_oa_image_download

A Zalo OA bot replied "I can't see the image" to both photos a customer sent:

  1. `inbox/khach/zalo_oa_1795329121553`: 197 KB, NO extension, yet a real JPEG (FF D8 FF DB).
     Zalo's CDN served it as `application/octet-stream` (or `image/jpg`) from an address without an
     extension, and the extension was looked up only in a fixed Content-Type table. Since
     `vision_input.is_image_path` decides by extension, no brain ever looked at the picture.
  2. `zalo_oa_1795329342883.jpg`: 0 bytes. Zalo answered 200 with an empty body because the photo
     had only just been sent. An earlier fix already stopped writing empty files; this file guards
     that, plus the short wait and retry added here.

Offline: the CDN is a scripted fake, and `zalo_oa_bot._sleep` is swapped so waits are only logged.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-oa-img-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import vision_input  # noqa: E402
import zalo_oa_bot as zo  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = '' if passed else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def run(coroutine):
    return asyncio.run(coroutine)


# Sample payloads, each starting with the magic bytes of its format.
JPEG = b'\xff\xd8\xff\xdb' + b'\x00\x43' + b'j' * 2048  # how the reported file began
PNG = b'\x89PNG\r\n\x1a\n' + b'p' * 64
GIF = b'GIF89a' + b'g' * 64
WEBP = b'RIFF\x24\x00\x00\x00WEBPVP8 ' + b'w' * 64
PDF = b'%PDF-1.7\n' + b'd' * 64
USER = '2512523625412515'
OCTET = 'application/octet-stream'

waits = []


async def record_wait(seconds):
    waits.append(seconds)


zo._sleep = record_wait


class ScriptedResponse:
    def __init__(self, content, status=200, ctype=OCTET):
        self.content = content
        self.status_code = status
        self.headers = {'content-type': ctype}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')


class ScriptedCDN:
    """Replies from a script of (content, status, content-type); the last entry keeps repeating."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    async def get(self, url, headers=None, **kw):
        self.calls.append((url, bool(headers)))
        if len(self.replies) > 1:
            content, status, ctype = self.replies.pop(0)
        else:
            content, status, ctype = self.replies[0]
        return ScriptedResponse(content, status, ctype)


def image_attachment(url, thumbnail=None):
    payload = {'url': url}
    if thumbnail:
        payload['thumbnail'] = thumbnail
    return {'type': 'image', 'payload': payload}


def inbox_files():
    return sorted(inbox.glob('*'))


def empty_inbox():
    for entry in inbox.glob('*'):
        entry.unlink()


# ---- 1. The extension: bytes first, then the label, then the name, then .jpg for a photo ----
for label, arguments, keywords, expected in (
    (
        'JPEG bytes served as octet-stream from an address without extension become .jpg',
        (JPEG, OCTET, 'https://dl.zdn.vn/abc/1795329121553'),
        {'image': True},
        '.jpg',
    ),
    (
        'the same for a file Zalo did not call an image',
        (JPEG, OCTET, 'https://dl.zdn.vn/abc/x'),
        {},
        '.jpg',
    ),
    ('image/jpg (not a real MIME type) becomes .jpg', (b'????', 'image/jpg', ''), {}, '.jpg'),
    ('PNG bytes', (PNG, OCTET), {}, '.png'),
    ('GIF bytes', (GIF, ''), {}, '.gif'),
    ('WebP bytes', (WEBP, 'binary/octet-stream'), {}, '.webp'),
    ('PDF bytes', (PDF, OCTET, 'https://dl.zdn.vn/f/x'), {}, '.pdf'),
    ('the bytes beat a wrong label', (PNG, 'image/jpeg', 'a.jpg'), {}, '.png'),
    ('a file name still names a document', (b'PK\x03\x04zz', '', 'bao-gia.docx'), {}, '.docx'),
    (
        'a photo of unknown format still gets .jpg',
        (b'????', OCTET, 'https://dl.zdn.vn/abc'),
        {'image': True},
        '.jpg',
    ),
    (
        'an unknown non-photo gets no invented extension',
        (b'????', OCTET, 'https://dl.zdn.vn/abc'),
        {},
        '',
    ),
):
    check(label, zo.file_extension(*arguments, **keywords) == expected)

# ---- 2. Case 1 of the report: saved as .jpg and picked up by the vision path ----
root = Path(tempfile.mkdtemp(prefix='zo-brain-'))
inbox = root / 'inbox' / 'khach'
bot = zo.ZaloOABot('', '', None, giau_trang_thai=True, download_dir=str(inbox))
waits.clear()
cdn = ScriptedCDN((JPEG, 200, OCTET))
text = run(
    bot._attachment_text(cdn, image_attachment('https://dl-zpc.zdn.vn/7a1b2c/1795329121553'), USER)
)
saved = inbox_files()
check(
    'the octet-stream photo is saved once, as .jpg, with its bytes',
    len(saved) == 1 and saved[0].suffix == '.jpg' and saved[0].read_bytes() == JPEG,
    (saved, text),
)
_rest, image_paths = vision_input.take_image_markers(text, root)
check(
    'the bot text marks it as an image for the vision path',
    image_paths == [str(saved[0].resolve())],
    (text, image_paths),
)
check('a photo available at once costs no wait', waits == [], waits)

waits.clear()
text = run(
    bot._attachment_text(
        ScriptedCDN((b'\xff\xd8\xff\xe0' + b'q' * 32, 200, 'image/jpg')),
        image_attachment('https://dl-zpc.zdn.vn/7a1b2c/2'),
        USER,
    )
)
_rest, image_paths = vision_input.take_image_markers(text, root)
check(
    'image/jpg is saved as .jpg and seen',
    len(image_paths) == 1 and image_paths[0].endswith('.jpg'),
    (text, image_paths),
)

# ---- 3. Case 2 of the report: an empty reply is waited out briefly and never saved ----
empty_inbox()
waits.clear()
cdn = ScriptedCDN((b'', 200, 'image/jpeg'), (b'', 200, 'image/jpeg'), (JPEG, 200, 'image/jpeg'))
text = run(bot._attachment_text(cdn, image_attachment('https://dl-zpc.zdn.vn/7a1b2c/3'), USER))
saved = inbox_files()
check(
    'a photo that is empty at first is fetched again after a short wait, then saved',
    len(saved) == 1 and saved[0].stat().st_size == len(JPEG) and str(saved[0]) in text,
    (saved, text, cdn.calls),
)
check('a single wait was enough', waits == [zo.EMPTY_RETRY_WAITS[0]], waits)

empty_inbox()
waits.clear()
still_empty_url = 'https://dl-zpc.zdn.vn/7a1b2c/1795329342883.jpg'
thumbnail_url = still_empty_url + '?thumb=1'
cdn = ScriptedCDN((b'', 200, 'image/jpeg'))
text = run(bot._attachment_text(cdn, image_attachment(still_empty_url, thumbnail_url), USER))
check('a photo that stays empty leaves no file at all', inbox_files() == [], inbox_files())
check(
    "the bot is told plainly the file was empty and to ask again, with Zalo's address",
    still_empty_url in text
    and ('send it again' in text or 'gửi lại' in text)
    and 'downloaded to' not in text
    and 'đã tải về' not in text,
    text,
)
check(
    'nothing in that text passes for a downloaded image',
    vision_input.take_image_markers(text, root)[1] == [],
    text,
)
check(
    'every retry waited once, and the waits stay short',
    waits == list(zo.EMPTY_RETRY_WAITS) and sum(waits) <= 5,
    waits,
)
check(
    'every pass tried the photo and its thumbnail, plainly and as a browser',
    len(cdn.calls) == 4 * (1 + len(zo.EMPTY_RETRY_WAITS))
    and {url for url, _ in cdn.calls} == {still_empty_url, thumbnail_url},
    cdn.calls,
)

waits.clear()
text = run(
    bot._attachment_text(
        ScriptedCDN((b'gone', 404, 'text/html')),
        image_attachment('https://dl-zpc.zdn.vn/7a1b2c/4'),
        USER,
    )
)
check(
    'a 404 is not waited on and is reported as a failed download',
    waits == [] and '404' in text and inbox_files() == [],
    (waits, text),
)

# ---- 4. Photos the staff send from the OA app are named the same way ----
staff_events = []


async def collect_event(kind, data):
    staff_events.append((kind, data))


staff_dir = root / 'inbox' / 'staff'
staff_bot = zo.ZaloOABot(
    '', '', None, giau_trang_thai=True, download_dir=str(staff_dir), event_fn=collect_event
)
staff_bot.oa_id = '579745863508352884'
staff_bot._client = ScriptedCDN((JPEG, 200, OCTET))
staff_message = {
    'msg_id': 'staff-img-1733',
    'attachments': [image_attachment('https://dl-zpc.zdn.vn/s/9')],
}
run(
    staff_bot._on_staff(
        {'event_name': 'oa_send_image', 'recipient': {'id': USER}, 'message': staff_message}
    )
)
staff_files = (staff_events[0][1].get('files') if staff_events else None) or []
check(
    'a staff photo served as octet-stream is filed as a .jpg image',
    len(staff_files) == 1
    and staff_files[0]['kind'] == 'image'
    and staff_files[0]['path'].endswith('.jpg')
    and Path(staff_files[0]['path']).read_bytes() == JPEG,
    staff_events,
)

try:
    staff_bot._save(USER, b'', 'image/jpeg', 'a.jpg', 'zalo_oa', True)
    refused = False
except zo.EmptyDownload:
    refused = True
check(
    '_save never writes a 0 byte file',
    refused and not any(entry.stat().st_size == 0 for entry in staff_dir.glob('*')),
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
