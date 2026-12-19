"""Switching brains loads notes fast (graph cache, ETag, gzip on API answers).

    python tests/run.py tai_note_nhanh      (NO network)

The bug ("Đang tải..." beside the brain picker): loading a new brain, or moving to another one,
made the note load crawl. Measured on a 2000-note brain over an 8 Mbps line: 1.6 s, of which
1.5 s was downloading 989 KB of uncompressed JSON, and every brain switch made the server read
all 2000 files again.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import gzip
import json
import os
import sys
import tempfile
import time
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-tainote-')
os.environ.update(
    NAOTA_STATE_DIR=_STATE,
    BRAINS_DIR=str(Path(_STATE) / 'brains'),
    NAOTA_ALLOWED_HOSTS='testserver',
)
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

import graph_builder as gb  # noqa: E402
import nen_phan_hoi  # noqa: E402

_fails = []
CACHE_DIR = Path(_STATE) / 'cache' / 'graph'


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    _fails.append(name)


def ghi(p, text, mtime=None):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8')
    if mtime:
        os.utime(p, (mtime, mtime))


V = Path(tempfile.mkdtemp(prefix='vault-'))
WIKI = V / 'wiki'
for rel, text in (
    ('wiki/A.md', '# A\n[[B]] [[C]] [[không có]]'),
    ('wiki/B.md', '# B\n```bash\n[[ -f x ]]\n```\n[[A]]'),
    ('wiki/C.md', '# C'),
    ('zz/a.md', 'trùng tên A (khác hoa thường): bị bỏ, giữ bản gặp trước'),
    ('.obsidian/ẩn.md', '[[A]]'),
    ('wiki/.nhap.md', '[[A]]'),
    ('wiki/khong-phai-note.txt', '[[A]]'),
):
    ghi(V / rel, text)
try:
    os.symlink(str(WIKI), str(WIKI / 'vong'))  # a link looping back: must not hang the walk
except OSError:
    pass

parsed = []
_real_parse = gb._parse_file


def _counting_parse(fpath, st):
    parsed.append(os.path.basename(fpath))
    return _real_parse(fpath, st)


gb._parse_file = _counting_parse


def graph(orphans=True):
    return gb.graph_with_etag([str(V)], include_orphans=orphans)


def node_ids(data):
    return {n['id'] for n in data['nodes']}


def forget_memory():
    """What a server restart does: the in-RAM caches are gone, the disk cache stays."""
    gb._file_cache.clear()
    gb._result_cache.clear()


# ---- 1. Same result as before ----
tag1, base = graph()
ids = sorted(node_ids(base))
check('đủ note, bỏ thư mục ẩn, file ẩn và file không phải .md', ids == ['a', 'b', 'c'], ids)
winner = next(n['path'] for n in base['nodes'] if n['id'] == 'a')
check(
    'trùng tên giữ bản gặp trước (thứ tự tên thư mục, cố định)',
    winner.endswith('/wiki/A.md'),
    [n['path'] for n in base['nodes']],
)
stats = base['stats']
check(
    'liên kết đúng: A-B, A-C, không nối tới note không có, bỏ [[ ]] trong khối mã',
    (stats['total_links'], stats['total_notes']) == (2, 3),
    stats,
)
check('không gửi đường dẫn tuyệt đối của máy chủ', not any('fullpath' in n for n in base['nodes']))
check('liên kết vòng không đọc file lặp lại', len(parsed) == 4, parsed)
check(
    'build_graph cũ vẫn trả đúng kết quả',
    gb.build_graph([str(V)], include_orphans=True)['stats'] == stats,
)

# ---- 2. The next load reads no file again ----
parsed.clear()
tag2, _ = graph()
check('vault không đổi: không đọc lại file nào', parsed == [], parsed)
check('và ETag giữ nguyên', tag2 == tag1)

forget_memory()
tag3, _ = graph()
check(
    'sau khởi động lại: đọc từ bộ đệm trên đĩa, không đọc file', not parsed and tag3 == tag1, parsed
)
check('bộ đệm nằm trong NAOTA_STATE_DIR', any(CACHE_DIR.glob('*.json')))

# ---- 3. Files edited, added, removed ----
ghi(WIKI / 'C.md', '# C\n[[B]] mới thêm liên kết', mtime=time.time() + 5)
tag4, edited = graph()
check('sửa một file: chỉ đọc lại đúng file đó', parsed == ['C.md'], parsed)
check(
    'liên kết mới hiện ra, ETag đổi',
    edited['stats']['total_links'] == 3 and tag4 != tag1,
    edited['stats'],
)
parsed.clear()
ghi(WIKI / 'D.md', '[[A]]')
tag5, grown = graph()
check('thêm file: đọc đúng file mới', parsed == ['D.md'] and 'd' in node_ids(grown), parsed)
(WIKI / 'D.md').unlink()
tag6, shrunk = graph()
check('xoá file: note biến mất, ETag đổi', 'd' not in node_ids(shrunk) and tag6 != tag5)
check('bộ đệm hỏng trên đĩa: không vỡ, dựng lại', True)
for cached in CACHE_DIR.glob('*.json'):
    cached.write_text('hỏng{', encoding='utf-8')
forget_memory()
check('bộ đệm hỏng: vẫn ra đúng đồ thị', graph()[1]['stats'] == shrunk['stats'])
check('orphans=0 và orphans=1 là hai kết quả riêng', graph(False)[0] != graph(True)[0])
gb._parse_file = _real_parse

# ---- 4. The endpoint: ETag, 304, gzip ----
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

cl = TestClient(main.app)
GRAPH_Q = {'path': str(V), 'orphans': 1}


def fetch_graph(**headers):
    return cl.get('/graph', params=GRAPH_Q, headers=headers)


first = fetch_graph(**{'Accept-Encoding': 'gzip'})
check(
    '/graph trả ETag và no-cache',
    first.status_code == 200
    and first.headers.get('etag', '').startswith('"g-')
    and first.headers.get('cache-control') == 'no-cache',
    dict(first.headers),
)
check('/graph trả đúng dữ liệu', first.json()['stats'] == shrunk['stats'])
again = fetch_graph(**{'If-None-Match': first.headers['etag']})
check(
    'hỏi lại với If-None-Match: 304 trống',
    again.status_code == 304 and not again.content,
    again.status_code,
)

# A large payload gets compressed.
for i in range(60):
    ghi(V / 'lon' / f'Ghi chú số {i}.md', f'[[Ghi chú số {(i + 1) % 60}]] ' + 'chữ ' * 50)
packed = fetch_graph(**{'Accept-Encoding': 'gzip'})
check(
    '/graph lớn được nén gzip',
    packed.headers.get('content-encoding') == 'gzip',
    dict(packed.headers),
)
check('Vary: Accept-Encoding', 'Accept-Encoding' in packed.headers.get('vary', ''))
plain = fetch_graph(**{'Accept-Encoding': 'identity'})
check(
    'trình duyệt không nhận gzip: trả trần',
    plain.headers.get('content-encoding') is None and plain.json()['nodes'],
)


# ---- 5. The compression middleware only touches answers sent in one piece ----
GZIP_OK = ((b'accept-encoding', b'gzip'),)


def chay(app, headers=GZIP_OK, method='GET', path='/x'):
    """Run `app` behind NenPhanHoi and return every sent message with its send time."""
    out = []
    scope = {'type': 'http', 'method': method, 'path': path, 'headers': list(headers)}

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(message):
        out.append((time.monotonic(), message))

    asyncio.run(nen_phan_hoi.NenPhanHoi(app)(scope, receive, send))
    return out


def app_mot_cuc(body, ct=b'application/json', status=200, extra=()):
    head = [(b'content-type', ct), (b'content-length', str(len(body)).encode()), *extra]

    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': status, 'headers': head})
        await send({'type': 'http.response.body', 'body': body, 'more_body': False})

    return app


def body_of(sent):
    return sent[1][1]['body']


def start_headers(sent):
    return dict(sent[0][1]['headers'])


big = json.dumps({'x': ['chữ'] * 2000}, ensure_ascii=False).encode()
sent = chay(app_mot_cuc(big))
head = start_headers(sent)
check(
    'JSON lớn: nén, độ dài mới đúng',
    head.get(b'content-encoding') == b'gzip'
    and int(head[b'content-length']) == len(body_of(sent))
    and gzip.decompress(body_of(sent)) == big,
)
sent = chay(app_mot_cuc(b'{"ok":true}'))
check(
    'JSON nhỏ: để nguyên',
    b'content-encoding' not in start_headers(sent) and body_of(sent) == b'{"ok":true}',
)
for label, app, kwargs in (
    ('không có Accept-Encoding gzip: để nguyên', app_mot_cuc(big), {'headers': ()}),
    ('ảnh: để nguyên', app_mot_cuc(big, ct=b'image/png'), {}),
    ('206 (tải từng đoạn): để nguyên', app_mot_cuc(big, status=206), {}),
    (
        'đã có content-encoding: để nguyên',
        app_mot_cuc(big, extra=((b'content-encoding', b'br'),)),
        {},
    ),
    ('/static/ để cho lớp nén tĩnh có sẵn', app_mot_cuc(big), {'path': '/static/app.js'}),
    ('HEAD: để nguyên', app_mot_cuc(big), {'method': 'HEAD'}),
):
    check(label, body_of(chay(app, **kwargs)) == big)


def app_stream(ct):
    async def app(scope, receive, send):
        await send(
            {'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', ct)]}
        )
        for i in range(3):
            chunk = (b'data: %d\n\n' % i) * 400
            await send({'type': 'http.response.body', 'body': chunk, 'more_body': True})
            await asyncio.sleep(0.2)
        await send({'type': 'http.response.body', 'body': b'', 'more_body': False})

    return app


def body_times(sent):
    return [at for at, msg in sent if msg['type'] == 'http.response.body']


sent = chay(app_stream(b'text/event-stream'))
check(
    'SSE: tin mở đầu đi ngay, không chờ thân',
    sent[0][1]['type'] == 'http.response.start' and sent[1][0] - sent[0][0] < 0.1,
)
times = body_times(sent)
gaps = [later - earlier for earlier, later in zip(times, times[1:])]
check('SSE: từng mẩu đi ngay khi có, không bị gom', len(times) == 4 and min(gaps[:2]) > 0.15, times)
check(
    'SSE: không nén',
    not any(b'content-encoding' in dict(msg.get('headers') or []) for _, msg in sent),
)
sent = chay(app_stream(b'application/json'))
times = body_times(sent)
check(
    'stream JSON (nhiều mẩu): vẫn đi từng mẩu, không nén',
    len(times) == 4
    and times[1] - times[0] > 0.15
    and b'content-encoding' not in start_headers(sent),
    times,
)

src = (SERVER / 'main.py').read_text(encoding='utf-8')
mount = src.index('app.add_middleware(nen_phan_hoi.NenPhanHoi)')
check(
    'middleware nén gắn TRƯỚC mọi middleware khác (nằm trong cùng)',
    mount < src.index('app.add_middleware(CORSMiddleware'),
)
before = src[:mount]
check(
    'không middleware nào gắn trước nó',
    'add_middleware' not in before and '@app.middleware' not in before,
)
home = cl.get('/', headers={'Accept-Encoding': 'gzip'})
check('trang chủ cũng được nén', home.headers.get('content-encoding') == 'gzip', dict(home.headers))

if _fails:
    print(f'\nFAIL {len(_fails)}: ' + ', '.join(_fails))
    sys.exit(1)
print('\nOK - test_tai_note_nhanh: all pass')
