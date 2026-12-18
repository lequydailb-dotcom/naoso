"""An image pasted into the chat must be viewable AGAIN, and when it has expired the UI says so
plainly.

    python tests/run.py anh_dan_vao_chat      (no network)

The bug: an image sent to Naota to be read was not kept in the chat. The user bubble showed the
image through `URL.createObjectURL(file)`, a URL that lives only in the open tab, and
`clearAttachments()` revoked it RIGHT after sending. The history also stored only `{name, kind}`,
with nothing to point at. So the image broke right after sending, a refresh made it vanish, and
only the file name was left.

The fix is a route that reads the file back from the temporary staging folder. This file guards the
SERVER side: `/upload` returns that URL, `/upload/raw` serves the real file, blocks every kind of
path climbing, and answers 404 once `media_gc.sweep_staging` has cleaned the file. The 404 is the
SIGNAL for the dashboard to draw an "expired" frame."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-anhchat-test-')

import main  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

_failures = []


def record(label, passed, extra=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(extra) + ']') if extra and not passed else '')
    )
    if not passed:
        _failures.append(label)


main.cfgmod.gate_active = lambda: False


# base_url must be an IP: with the login gate off, web_security restricts Host to stop DNS rebinding,
# and TestClient's default "testserver" is not in the allowlist.
http = TestClient(main.app, base_url='http://127.0.0.1')


# A real 1x1 PNG, not an arbitrary string: the endpoint guesses the MIME type from the file
# extension, and we want to check that the browser receives image/png, not just a 200.
_PNG_BYTES = bytes.fromhex(
    '89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4'
    '890000000a49444154789c6360000002000100fdff03fa0000000049454e44ae426082'
)


# Part 1: /upload returns a URL to view the file again, not only the path on disk.
post_resp = http.post('/upload', files={'file': ('anh dán.png', _PNG_BYTES, 'image/png')})
upload_json = post_resp.json()
record('/upload nhận ảnh', post_resp.status_code == 200 and upload_json.get('ok'), upload_json)
record('nhận diện là ảnh', upload_json.get('kind') == 'image', upload_json.get('kind'))
record(
    'có trường `url` để bong bóng chat trỏ vào (thứ trước đây thiếu hẳn)',
    bool(upload_json.get('url')),
    upload_json,
)
record(
    'url đi qua /upload/raw',
    str(upload_json.get('url', '')).startswith('/upload/raw?name='),
    upload_json.get('url'),
)

# A name with diacritics and a space must be encoded, otherwise the URL breaks at the space.
record(
    'tên file có dấu được mã hoá trong url',
    ' ' not in str(upload_json.get('url', '')),
    upload_json.get('url'),
)


# Part 2: /upload/raw serves back exactly that file.
fetch_resp = http.get(upload_json['url'])
record('/upload/raw trả về ảnh', fetch_resp.status_code == 200, fetch_resp.status_code)
record('đúng byte của file đã tải lên', fetch_resp.content == _PNG_BYTES)
record(
    'kiểu MIME là image/png (trình duyệt mới chịu vẽ trong <img>)',
    'image/png' in (fetch_resp.headers.get('content-type') or ''),
    fetch_resp.headers.get('content-type'),
)
record(
    'hiện INLINE chứ không ép tải về',
    'inline' in (fetch_resp.headers.get('content-disposition') or ''),
    fetch_resp.headers.get('content-disposition'),
)
record(
    'có nosniff (file do người dùng tải lên - đừng để trình duyệt tự đoán kiểu)',
    fetch_resp.headers.get('x-content-type-options') == 'nosniff',
)

download_resp = http.get(upload_json['url'] + '&dl=1')
record(
    'dl=1 thì ép tải về kèm tên file (nút Tải về của lightbox)',
    download_resp.status_code == 200
    and 'attachment' in (download_resp.headers.get('content-disposition') or ''),
    download_resp.headers.get('content-disposition'),
)


# Part 3: after expiry the answer is 404, and that 404 is what lets the dashboard draw the "image
# lost" frame.
missing_resp = http.get('/upload/raw?name=khong-he-ton-tai-9f3.png')
record(
    'file đã dọn -> 404 (không phải 500)', missing_resp.status_code == 404, missing_resp.status_code
)


import media_gc  # noqa: E402
import time  # noqa: E402


# Cleanup uses the same media_gc function the live system runs, then checks again, so the test does
# not just trust an invented name. Moving the mtime back 10 days matches real life (a file sits for a
# few days before the sweep passes), whereas max_age_days=0 never happens in practice and would prove nothing.
os.utime(upload_json['staged'], (time.time() - 10 * 86400,) * 2)
media_gc.sweep_staging(str(main.STAGING), max_age_days=3)
refetch_resp = http.get(upload_json['url'])
record(
    'sau khi media_gc dọn staging thì cũng 404',
    refetch_resp.status_code == 404,
    refetch_resp.status_code,
)


# Part 4: nothing may climb out of the staging folder.
_attack_names = [
    '../config.json',
    '..%2Fconfig.json',
    '../../etc/passwd',
    'a/b.png',
    '..\\\\x.png',
    '.',
    '..',
    '',
]
for label in _attack_names:
    named_resp = http.get('/upload/raw', params={'name': label})
    record(
        f'chặn tên nguy hiểm: {label!r} -> {named_resp.status_code}',
        named_resp.status_code in (400, 404, 422),
        named_resp.status_code,
    )


# Also at the pure-function layer, so the failure shows up as ValueError and not as a valid path.
for label in ('../x', 'a/b', '..', '.', '', '  '):
    try:
        main._duong_staging(label)
        record(f'_duong_staging({label!r}) phải từ chối', False)
    except ValueError:
        record(f'_duong_staging({label!r}) từ chối đúng', True)


# A valid name must still pass, otherwise the guard is too tight.
_staged_path = main._duong_staging('paste-123.png')
record(
    '_duong_staging nhận tên thường', _staged_path.parent == main.STAGING.resolve(), _staged_path
)


# Part 5, canary: nobody may remove `url` from /upload.
_main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
record('CANARY: /upload còn trả trường url', '"url": "/upload/raw?name="' in _main_src)
record(
    'CANARY: /upload/raw còn kiểm lại thư mục cha sau khi resolve',
    'if target.parent != staging_root:' in _main_src,
)

print()
if _failures:
    print(f'FAIL {len(_failures)}: ' + '; '.join(_failures))
    raise SystemExit(1)
print('TẤT CẢ PASS')
