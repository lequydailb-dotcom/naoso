"""A team's archive (Info tab, "See all") pages through its files and links instead of stopping.

Run alone: python tests/run.py session_assets_pages

Asked for by the owner on 19/11/2026: "phần file với link trong nhóm cần phân trang ... zalo nó
làm xem tất cả này xong ấn vào thì nó vào kho lưu trữ". Called with no options,
GET /sessions/{id}/assets returns only the newest 200 files and 200 links, so in a busy team some
files never appeared. The archive asks for one kind at a time (`kind`), optionally with a search
(`q`), one page at a time (`offset`, `limit`), and so every row can be reached. The plain call
now also returns real totals (`counts`), letting the Info tab headings count every file rather
than just the ones it was sent.
"""

from _paths import SERVER  # noqa: E402
import os
import sys
from pathlib import Path
from tempfile import mkdtemp

os.environ.setdefault('NAOTA_STATE_DIR', mkdtemp(prefix='naota-assetpages-'))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from sessions import get_store  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


BRAIN = mkdtemp(prefix='naota-brain-assetpages-')
# The brain itself is the browse ceiling (as in test_tai_san_gan_tay).
os.environ['NAOTA_FILES_ROOT'] = BRAIN
docs_dir = Path(BRAIN) / 'docs'
docs_dir.mkdir(parents=True, exist_ok=True)
DOC_COUNT, IMAGE_COUNT, LINK_COUNT = 230, 7, 215
ALL_FILES = DOC_COUNT + 1  # the reports plus one file with an accented name
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'0' * 16
ACCENTED = 'Kế hoạch Việt.md'

for n in range(DOC_COUNT):
    (docs_dir / f'bao-cao-{n:03d}.md').write_text('x', encoding='utf-8')
for n in range(IMAGE_COUNT):
    (docs_dir / f'anh-{n}.png').write_bytes(PNG_BYTES)
(docs_dir / ACCENTED).write_text('x', encoding='utf-8')

store = get_store()
SID = 'cuoc-kho-luu-tru'
store.get_or_create(SID, brain=BRAIN, engine='cli', model='x')
# Each file and link arrives in its own message, so each has its own time; a lower number means
# an earlier message.
bodies = (
    [f'Xong: [Báo cáo {n}](docs/bao-cao-{n:03d}.md)' for n in range(DOC_COUNT)]
    + [f'![ảnh {n}](docs/anh-{n}.png)' for n in range(IMAGE_COUNT)]
    + [f'Nguồn https://vd.vn/trang-{n:03d}' for n in range(LINK_COUNT)]
    + ['[Kế hoạch](docs/Kế hoạch Việt.md)']
)
for body in bodies:
    store.append_message(SID, 'assistant', body)

http = TestClient(main.app, base_url='http://127.0.0.1')
ASSETS = f'/sessions/{SID}/assets'


def fetch(**params):
    return http.get(ASSETS, params={'brain': BRAIN, **params}).json()


def names(page):
    return [row['name'] for row in page['items']]


# A) The plain call: each list still capped at 200, but counts tell the real totals
plain = fetch()
check(
    'the plain call still cuts each list at 200',
    (len(plain['files']), len(plain['links'])) == (200, 200),
    (len(plain['files']), len(plain['links'])),
)
check(
    'counts are the true totals, images apart from files',
    plain.get('counts') == {'images': IMAGE_COUNT, 'files': ALL_FILES, 'links': LINK_COUNT},
    plain.get('counts'),
)

# B) One kind, one page at a time
first = fetch(kind='file', limit=20)
check(
    'a page of files: 20 rows, the total of every file',
    first['total'] == ALL_FILES and len(first['items']) == 20,
    (first.get('total'), len(first.get('items', []))),
)
check('files only, no picture in the files kind', not any(row['image'] for row in first['items']))
stamps = [row['ts'] for row in first['items']]
check('newest first', stamps == sorted(stamps, reverse=True))
check('the newest file is on the first page', names(first)[0] == ACCENTED, names(first)[0])
tail = fetch(kind='file', offset=220, limit=20)
check(
    'the last page reaches files the plain call never sent (beyond 200)',
    len(tail['items']) == ALL_FILES - 220 and names(tail)[-1] == 'bao-cao-000.md',
    names(tail)[-3:],
)
walked = []
for start in range(0, ALL_FILES, 20):
    walked.extend(names(fetch(kind='file', offset=start, limit=20)))
check(
    'paging through gives every file once',
    len(walked) == ALL_FILES and len(set(walked)) == ALL_FILES,
    len(walked),
)

pictures = fetch(kind='image', limit=24)
check(
    'the image kind holds only pictures',
    pictures['total'] == IMAGE_COUNT and all(row['image'] for row in pictures['items']),
    pictures.get('total'),
)
links = fetch(kind='link', offset=200, limit=20)
check(
    'links page past 200 too',
    links['total'] == LINK_COUNT
    and len(links['items']) == LINK_COUNT - 200
    and links['items'][-1]['url'] == 'https://vd.vn/trang-000',
    links.get('items', [])[-1:],
)

# C) Search
hit = fetch(kind='file', q='ke hoach viet')
check(
    'search ignores accents and case, every word must match',
    hit['total'] == 1 and names(hit)[0] == ACCENTED,
    hit,
)
partial = fetch(kind='file', q='bao-cao-01')
check('search finds part of a name', partial['total'] == 10, partial.get('total'))
by_url = fetch(kind='link', q='trang-21')
check('links are searched by url', by_url['total'] == 5, by_url.get('total'))
check(
    'nothing found is an empty page, not an error',
    fetch(kind='file', q='khong co gi')['total'] == 0,
)

# D) Limits and bad input
huge = fetch(kind='file', limit=5000)
check(
    'a page is at most 100 rows',
    len(huge['items']) == 100 and huge['limit'] == 100,
    huge.get('limit'),
)
clamped = fetch(kind='file', offset=-5, limit=0)
check(
    'a negative offset reads from the start, a zero limit reads one row',
    clamped['offset'] == 0 and len(clamped['items']) == 1,
)
check(
    'an unknown kind is refused',
    http.get(ASSETS, params={'brain': BRAIN, 'kind': 'video'}).status_code == 400,
)
check(
    'no such conversation is 404',
    http.get('/sessions/khong-co/assets', params={'kind': 'file'}).status_code == 404,
)

print('')
if not failures:
    print('OK test_session_assets_pages')
else:
    print(f'FAIL {len(failures)}')
    sys.exit(1)
