"""Public SHARE links for a single file in the brain.

    python tests/run.py share_link

What the owner asked for: a Share button in the file viewer that hands out a link anyone can
open, showing the FINISHED result (.html actually runs, .md shows bold, italics and images), so
small apps can be passed around straight away.

This is the first public door Naota opens onto brain files, so most of what follows guards
safety rather than features:

  1. The public prefix "/s/" must keep its trailing slash. The auth fence compares with
     `path.startswith`, so a bare "/s" would also expose /settings, /skills, /sessions, /stt.
  2. Tokens must be unguessable, and a revoked token must be fully dead.
  3. Companion files stay inside the shared file's folder (plus attachments), never the brain.
  4. Pages carry isolation headers, otherwise an AI-written .html opened by the signed-in owner
     would run on the dashboard's own origin.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

_STATE = tempfile.mkdtemp(prefix='naota-share-')
_BRAINS = tempfile.mkdtemp(prefix='naota-share-brains-')
os.environ['NAOTA_STATE_DIR'] = _STATE
os.environ['BRAINS_DIR'] = _BRAINS

BRAIN = os.path.join(_BRAINS, 'brain')
PNG = b'\x89PNG\r\n\x1a\n'


def put(rel, content):
    """Write one fixture file under BRAIN, creating its folder; bytes go in binary mode."""
    full = os.path.join(BRAIN, *rel.split('/'))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if isinstance(content, bytes):
        with open(full, 'wb') as fh:
            fh.write(content)
    else:
        with open(full, 'w', encoding='utf-8') as fh:
            fh.write(content)


os.makedirs(os.path.join(BRAIN, 'attachments'), exist_ok=True)
os.makedirs(os.path.join(BRAIN, 'rieng'), exist_ok=True)
_NOTE_MD = (
    '# Tiêu đề\n\nChữ **đậm** và *nghiêng*.\n\n![hình](attachments/a.png)\n\n'
    '- mục một\n- mục hai\n'
)
put('ghi-chu.md', _NOTE_MD)
put('app.html', '<!doctype html><h1>App nhỏ</h1><script>window.CHAY=1</script>')
put('ghi.txt', 'dong mot <b>khong phai the</b>\ndong hai')
put('attachments/a.png', PNG + b'0' * 40)
put('rieng/kin.md', 'khong duoc lo')
put('hang-xom.md', 'ghi chu khac, cung thu muc')
# A note living in a SUBFOLDER with its picture right beside it: how real notes are written,
# and where Naota once broke (every relative path was resolved from the BRAIN ROOT).
put(
    '06 - Sources/bai-viet.md',
    '# Bài\n\n![cạnh note](anh-canh-note.png)\n\n![thư mục con](hinh/trong-hinh.png)\n',
)
put('06 - Sources/anh-canh-note.png', PNG + b'0' * 20)
put('06 - Sources/hinh/trong-hinh.png', PNG + b'0' * 20)
put('06 - Sources/ghi-chu-khac.md', 'khong duoc lo qua link chia se')
put('assets/style.css', 'body{color:red}')

from fastapi.testclient import TestClient  # noqa: E402
import share_render  # noqa: E402
import share_store  # noqa: E402,F401
import main  # noqa: E402

_fails = []


def check(name, cond, extra=None):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + ('' if extra is None else f'  [{extra}]'))
    _fails.append(name)


# localhost base_url: web_security rejects unknown Host headers while the sign-in gate is off.
cl = TestClient(main.app, base_url='http://localhost')


def share(path):
    """POST /share/create for one brain file and return the decoded JSON."""
    return cl.post('/share/create', json={'brain': BRAIN, 'path': path}).json()


def status(url, **params):
    return cl.get(url, params=params or None).status_code


def asset(token, rel):
    return status(f'/s/{token}/asset', p=rel)


def csp(resp):
    return resp.headers.get('content-security-policy') or ''


# ---- 1. SAFETY: the public prefix must not swallow other routes ----
public = main._AUTH_PUBLIC_PREFIX
check('"/s/" khai KÈM gạch chéo cuối', '/s/' in public)
check('KHÔNG khai "/s" trần (sẽ mở công khai /settings, /skills, /sessions...)', '/s' not in public)
# The real test: replay exactly the comparison the fence performs.
internal = ('/settings', '/skills', '/sessions', '/stt', '/share/list', '/share/create')
leaked = [route for route in internal if any(route.startswith(pre) for pre in public)]
check('không đường nội bộ nào lọt vào diện công khai', not leaked, ', '.join(leaked))


# ---- 2. Creating a link ----
first = cl.post('/share/create', json={'brain': BRAIN, 'path': 'ghi-chu.md'})
payload = first.json()
check('tạo được link', first.status_code == 200 and payload.get('ok') is True, first.text[:120])
TOK = payload.get('token', '')
check('token đủ dài để không đoán được', len(TOK) >= 20, f'{len(TOK)} ký tự')
check(
    'trả ĐƯỜNG DẪN tương đối, không phải URL tuyệt đối dựng từ header Host',
    payload.get('path') == '/s/' + TOK,
    payload.get('path'),
)
check(
    'bấm Chia sẻ lần hai trả ĐÚNG link cũ, không đẻ link mới',
    share('ghi-chu.md').get('token') == TOK,
)
known = cl.get('/share/of', params={'brain': BRAIN, 'path': 'ghi-chu.md'}).json().get('share')
check('/share/of biết file này đã có link', (known or {}).get('token') == TOK)


# ---- 3. The .md page is the FINISHED view, not the source ----
page = cl.get('/s/' + TOK)
check('mở được trang .md', page.status_code == 200, page.status_code)
html = page.text
for label, fragment in (
    ('in đậm ra thẻ strong', '<strong>đậm</strong>'),
    ('in nghiêng ra thẻ em', '<em>nghiêng</em>'),
    ('tiêu đề ra thẻ h1', '<h1>Tiêu đề</h1>'),
    ('danh sách ra thẻ ul/li', '<li>mục một</li>'),
):
    check(label, fragment in html)
check(
    'ảnh trỏ qua chính token đang xem, không phải /files/raw',
    f'/s/{TOK}/asset?p=attachments' in html and '/files/raw' not in html,
)
check('KHÔNG lộ mã nguồn markdown thô', '**đậm**' not in html)
check(
    'trang .md cách ly ở mức chặt nhất (không cần script)',
    page.headers.get('content-security-policy') == share_render.CSP_TINH,
    page.headers.get('content-security-policy'),
)
check('và trang .md thật sự KHÔNG chứa script nào', '<script' not in html.lower())


# ---- 4. The .html page runs for real, but inside an isolation box ----
app_page = cl.get('/s/' + share('app.html')['token'])
policy = csp(app_page)
check('mở được trang .html', app_page.status_code == 200)
check('giao diện chạy thật, trả nguyên văn HTML người dùng', '<h1>App nhỏ</h1>' in app_page.text)
check('có sandbox', 'sandbox' in policy, policy)
check('cho chạy script (để app nhỏ hoạt động)', 'allow-scripts' in policy, policy)
check(
    'KHÔNG allow-same-origin - đây là chốt chặn chính, thiếu nó thì sandbox vô nghĩa '
    'và file .html đọc được cookie đăng nhập của người mở',
    'allow-same-origin' not in policy,
    policy,
)
check('có nosniff', app_page.headers.get('x-content-type-options') == 'nosniff')


# ---- 5. The .txt page stays verbatim, tags are not interpreted ----
txt_page = cl.get('/s/' + share('ghi.txt')['token'])
check('mở được trang .txt', txt_page.status_code == 200)
escaped = '&lt;b&gt;khong phai the&lt;/b&gt;' in txt_page.text
check(
    '.txt giữ nguyên văn, thẻ trong file bị escape chứ không chạy',
    escaped and '<b>khong phai the</b>' not in txt_page.text,
)


# ---- 6. Companion files: the right scope and nothing wider ----
pic = cl.get(f'/s/{TOK}/asset', params={'p': 'attachments/a.png'})
check(
    'ảnh trong attachments xem được',
    pic.status_code == 200 and 'image' in (pic.headers.get('content-type') or ''),
)
check('traversal ra ngoài brain bị chặn', asset(TOK, '../../../etc/passwd') == 404)
check('file ở thư mục KHÁC trong brain không đọc được qua token', asset(TOK, 'rieng/kin.md') == 404)
# The FILE-TYPE rule is its own lock: a .md note in the SAME folder as the shared file must stay
# closed too. That is the hole this check caught when the feature was first written.
check(
    'tài liệu .md nằm cùng thư mục cũng KHÔNG đọc được (luật loại file)',
    asset(TOK, 'hang-xom.md') == 404,
)
check(
    'nhưng css trong thư mục con thì được (trang .html cần nó)',
    asset(TOK, 'assets/style.css') == 200,
)


# ---- 7. Revoking ----
check('token bịa ra trả 404', status('/s/khong-he-ton-tai') == 404)
cl.post('/share/revoke', json={'token': TOK})
check('thu hồi xong link chết hẳn', status('/s/' + TOK) == 404)
check('và tài nguyên của nó cũng chết theo', asset(TOK, 'attachments/a.png') == 404)


# ---- 8. The markdown renderer: a pure function, probed on its safety edges ----
ASSET_BASE = '/s/T/asset'


def render(src):
    return share_render.md_to_html(src, ASSET_BASE)


check(
    'HTML thô trong .md bị escape, không cho chạy',
    '&lt;script&gt;' in render('<script>alert(1)</script>'),
)
# 2026-11-10: \x00 and \x01 are the renderer's private placeholder marks. Typed literally into
# a note they once dragged a stored fragment into an attribute (`alt="a<a href="#/onerror=...`).
forged = render('![a\x001\x00b](x.png) [t](#/onerror=alert(1))')
head = forged.split('loading="lazy"')[0]
check(
    "a note cannot forge the renderer's placeholder marks",
    'alt="a1b"' in forged and '<a href' not in head,
    forged,
)
bare = share_render.md_to_html('\x010\x01\n\n```\na\n```')
check('no placeholder mark is left in the page', '\x00' not in forged and '\x01' not in bare)
check(
    'link javascript: bị bỏ, chỉ còn lại chữ',
    'javascript:' not in render('[bấm](javascript:alert(1))'),
)
check(
    'link ngoài vẫn đi được và mang rel an toàn',
    'rel="noopener noreferrer nofollow"' in render('[web](https://vi.dụ)'),
)
check('ảnh wikilink ![[x.png]] cũng đi qua token', '/s/T/asset?p=a.png' in render('![[a.png]]'))
check(
    'dấu sao trong khối mã KHÔNG bị hiểu là in nghiêng', '<em>' not in render('```\na * b * c\n```')
)
check('bảng dựng ra thẻ table', '<table>' in render('| a | b |\n|---|---|\n| 1 | 2 |'))
check(
    'frontmatter bị giấu, không đổ ra trang',
    'type: source' not in render('---\ntype: source\n---\n\nNội dung'),
)


# ---- Pictures inside .md: look in the NOTE'S OWN FOLDER first ----
# The owner's ask: a .md that embeds or links a picture in some folder must show that picture.
#
# Earlier `p` was resolved straight from the BRAIN ROOT, so a note at "06 - Sources/bai-viet.md"
# writing ![](anh-canh-note.png) sent the server to <brain>/anh-canh-note.png, got 404, and the
# reader saw an empty box. Now the order is: note folder, brain root, attachments, the same
# order `ungVienAnh` in dashboard/chat-render.js uses.
candidates = main._ung_vien_tai_nguyen

got = candidates('06 - Sources/bai-viet.md', 'anh.png')
check(
    'thứ tự ứng viên: thư mục note trước, rồi gốc brain, rồi attachments',
    got == ['06 - Sources/anh.png', 'anh.png', 'attachments/anh.png'],
    got,
)
got = candidates('a/note.md', './x.png')
check('"./" được bỏ, không đẻ ứng viên thừa', got[0] == 'a/x.png', got)
got = candidates('a/b/note.md', '../anh.png')
check('".." thu gọn tại chỗ chứ không gửi thẳng xuống đĩa', got[0] == 'a/anh.png', got)
got = candidates('a/note.md', '../../../etc/passwd')
check(
    '".." vượt lên trên gốc brain thì BỎ hẳn ứng viên đó',
    not any(c.startswith('..') for c in got),
    got,
)

sub_resp = cl.post('/share/create', json={'brain': BRAIN, 'path': '06 - Sources/bai-viet.md'})
sub_tok = sub_resp.json().get('token')
check('chia sẻ được note nằm trong thư mục con', bool(sub_tok), sub_resp.text)
if sub_tok:
    # Each row: label, requested path, expected status. Adding candidates must NOT widen the
    # scope: both older fences still refuse exactly what they refused before.
    for label, rel, want in (
        ('ẢNH CẠNH NOTE hiện được (lỗi đã gặp)', 'anh-canh-note.png', 200),
        ('ảnh trong thư mục con cạnh note cũng hiện được', 'hinh/trong-hinh.png', 200),
        (
            'ghi chú khác CÙNG thư mục vẫn KHÔNG đọc được (chặn theo loại file)',
            'ghi-chu-khac.md',
            404,
        ),
        ('ghi chú ở thư mục khác vẫn không đọc được', 'rieng/kin.md', 404),
        ('không vượt được ra ngoài brain', '../../../etc/passwd', 404),
        # The fallback to attachments survives: a subfolder note pointing at a picture Naota stored.
        ('vẫn lui được về attachments/ khi ảnh không nằm cạnh note', 'a.png', 200),
    ):
        code = asset(sub_tok, rel)
        check(label, code == want, code)

# ---- An .html app READS DATA FILES beside it ----
# Seen in the field: some html apps read a data file, and once shared the data never showed.
# Two causes, and both need fixing:
#   1. The page opened at /s/<token> (no trailing slash), so fetch("data.json") asked for
#      /s/data.json where no route lives. Now .html redirects to /s/<token>/ and a
#      /s/<token>/<p> route exists.
#   2. The sandbox has no allow-same-origin, so the origin is "null" and fetch is cross-origin;
#      without Access-Control-Allow-Origin the browser hides the body even though it downloaded.
put('apps/bang/index.html', "<!doctype html><h1>Bảng</h1><script>fetch('data.json')</script>")
put('apps/bang/data.json', '{"doanh_thu": 12}')
put('apps/bang/con/so.csv', 'a,b\n1,2\n')
put('apps/bang/trang2.html', '<p>trang phụ</p>')
put('apps/bang/ghi-chu.md', 'ghi chú trong thư mục app')
put('apps/hang-xom.json', '{}')
app_share = share('apps/bang/index.html')
app_tok = app_share.get('token')
check('chia sẻ được app trong thư mục con', bool(app_tok), app_share)
if app_tok:
    bounce = cl.get(f'/s/{app_tok}', follow_redirects=False)
    target = bounce.headers.get('location')
    check(
        '/s/<token> của trang .html CHUYỂN HƯỚNG sang địa chỉ có gạch cuối (để đường dẫn '
        'tương đối trong app trỏ đúng)',
        bounce.status_code in (301, 302, 307, 308) and (target or '').endswith(f'/s/{app_tok}/'),
        (bounce.status_code, target),
    )
    landing = cl.get(f'/s/{app_tok}/')
    check(
        'trang .html mở được ở /s/<token>/',
        landing.status_code == 200 and '<h1>Bảng</h1>' in landing.text,
    )
    check(
        'vẫn trong hộp cách ly sandbox, không allow-same-origin',
        'sandbox' in csp(landing) and 'allow-same-origin' not in csp(landing),
    )
    data = cl.get(f'/s/{app_tok}/data.json')
    kind = data.headers.get('content-type')
    check(
        'data.json cạnh trang ĐỌC ĐƯỢC qua đường dẫn tương đối',
        data.status_code == 200 and 'doanh_thu' in data.text,
        data.status_code,
    )
    check('kiểu MIME là json', 'application/json' in (kind or ''), kind)
    check(
        'CANARY: có Access-Control-Allow-Origin: * (trang sandbox có origin null, thiếu là '
        'fetch bị chặn đọc dù file đã tải)',
        data.headers.get('access-control-allow-origin') == '*',
    )
    check('csv trong thư mục con của app cũng đọc được', status(f'/s/{app_tok}/con/so.csv') == 200)
    check('trang phụ .html của app mở được', status(f'/s/{app_tok}/trang2.html') == 200)
    check(
        'ghi chú .md trong thư mục RIÊNG của app đọc được (app ghi chú cần nó)',
        status(f'/s/{app_tok}/ghi-chu.md') == 200,
    )

    record = {'brain': BRAIN, 'path': 'apps/bang/index.html', 'token': app_tok}

    def sibling(rel):
        return main._share_sibling(record, rel)

    check('KHÔNG leo lên thư mục cha (apps/hang-xom.json)', sibling('../hang-xom.json') is None)
    check(
        'KHÔNG leo ra gốc brain đọc ghi chú khác',
        sibling('../../ghi-chu.md') is None and status(f'/s/{app_tok}/..%2F..%2Fghi-chu.md') == 404,
    )
    check('thư mục ẩn bị chặn', sibling('.git/config') is None)
    check('token bịa thì 404', status('/s/khong-co/data.json') == 404)
# An .html page sitting AT THE BRAIN ROOT: styling files are fine, DATA files are not, because
# its folder is the whole note store and one stray token would read every note.
root_tok = share('app.html').get('token')
if root_tok:
    check(
        'app ở gốc brain: css trong thư mục con vẫn được',
        status(f'/s/{root_tok}/assets/style.css') == 200,
    )
    check(
        'CANARY: app ở gốc brain KHÔNG đọc được ghi chú .md cạnh nó',
        status(f'/s/{root_tok}/hang-xom.md') == 404,
    )
    check(
        'CANARY: app ở gốc brain KHÔNG đọc được .json/.txt ở gốc',
        status(f'/s/{root_tok}/ghi.txt') == 404,
    )
    check('và không đọc được thư mục riêng tư', status(f'/s/{root_tok}/rieng/kin.md') == 404)
    # 2026-11-10: the sibling route had been missing the private-zone rule that /asset has. A
    # page shared from the brain root owns the whole brain as its folder, so its token served
    # inbox/ photos (named by message id) and memory/.
    for zone, name in (('inbox', '1234.jpg'), ('memory', 'anh.png'), ('inbox/telegram', 'a.mp3')):
        rel = f'{zone}/{name}'
        put(rel, PNG + b'0' * 20)
        check(f'app at the brain root does NOT serve {rel}', status(f'/s/{root_tok}/{rel}') == 404)
        check(f'and /asset keeps refusing {rel}', asset(root_tok, rel) == 404)
    check(
        'an image in attachments/ is still served to it',
        status(f'/s/{root_tok}/attachments/a.png') == 200,
    )
# A .md share link does NOT open this route: notes fetch pictures through /asset and its rules.
md_tok = share('06 - Sources/bai-viet.md').get('token')
if md_tok:
    check(
        'token của .md không phục vụ file cạnh nó qua /s/<token>/<p>',
        status(f'/s/{md_tok}/ghi-chu-khac.md') == 404
        and status(f'/s/{md_tok}/anh-canh-note.png') == 404,
    )
    check('/s/<token>/ của .md quay về /s/<token>', status(f'/s/{md_tok}/') == 200)

print()
if _fails:
    print(f'THẤT BẠI {len(_fails)}: {_fails}')
    sys.exit(1)
print('OK - test_share_link: tất cả pass')
