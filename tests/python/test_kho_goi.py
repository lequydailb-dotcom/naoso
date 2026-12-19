"""Pack store: a download from the network must never point inside the house, and a broken
store must fail politely.

Run with `python tests/run.py kho_goi`.

Needs no pytest and touches NO real network: every download is replaced by a fake.

This is the first path in NAOSO where the SERVER ITSELF calls an address it did not come up
with, so it is the first SSRF surface. Concretely: `mcp_hub` serves the hub at
`http://127.0.0.1:7777/hub/mcp` and the hub holds every key the owner has; on a cloud VM,
`169.254.169.254` hands out that machine's own credentials. So most of this file asks one
question: can any address slip inside the house?

Three groups:

1. **Address gate.** https only, port 443 only, and judged by the RESOLVED ADDRESS rather than
   the host name, because a public name can still resolve to an internal address.
2. **Redirects.** Checked again at EVERY hop. A harmless domain answering 302 to the metadata
   address is the classic detour, and a gate on the first hop alone protects nothing.
3. **The store is untrusted data.** Lengths cut, types forced, unknown fields dropped; on
   failure it falls back to the cache or an empty state and never throws a raw error.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import hashlib
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

import packs_fetch
import packs_store

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def clean(raw):
    """The store reader's view of one pack entry."""
    return packs_store._lam_sach(raw)


def read(path):
    return path.read_text(encoding='utf-8')


def body_between(source, start, stop):
    """The slice of `source` from the `start` marker up to the next `stop` marker."""
    tail = source[source.index(start) :]
    return tail[: tail.index(stop)]


FETCH_PY = read(SERVER / 'packs_fetch.py')
STORE_PY = read(SERVER / 'packs_store.py')
ROUTES_PY = read(SERVER / 'routes' / 'packs.py')
PACKS_JS = read(DASHBOARD / 'packs.js')
CONSOLE_JS = read(DASHBOARD / 'console.js')
WORKSPACE_JS = read(DASHBOARD / 'workspace.js')
CONSOLE_CSS = read(DASHBOARD / 'console.css')
VI_STRINGS = json.loads(read(DASHBOARD / 'i18n' / 'vi.json'))
OLD_INDEX = json.loads(read(ROOT / 'system' / 'pack-index.json'))
OLD_INDEX_PACKS = OLD_INDEX.get('packs', [])

# (label, address, a word the refusal must contain)
REFUSED_ADDRESSES = [
    ('http thường', 'http://vi-du.dev/x.zip', 'https'),
    ('loopback bằng IP', 'https://127.0.0.1/x.zip', 'nội bộ'),
    ('loopback bằng tên', 'https://localhost/x.zip', 'nội bộ'),
    ('dải riêng 10.x', 'https://10.0.0.1/x.zip', 'nội bộ'),
    ('dải riêng 192.168.x', 'https://192.168.1.1/x.zip', 'nội bộ'),
    ('metadata máy ảo đám mây', 'https://169.254.169.254/latest/meta-data', 'nội bộ'),
    ('loopback IPv6', 'https://[::1]/x.zip', 'nội bộ'),
    ('cổng lạ', 'https://vi-du.dev:8080/x.zip', 'cổng 443'),
    ('thiếu tên máy', 'https:///x.zip', 'tên máy'),
    ('giao thức file', 'file:///etc/passwd', 'https'),
]


def address_gate():
    for label, address, expected in REFUSED_ADDRESSES:
        try:
            packs_fetch.kiem_dia_chi(address)
        except packs_fetch.LoiTai as refusal:
            check(f'chặn: {label}', expected in str(refusal))
        else:
            check(f'chặn: {label}', False)
    try:
        packs_fetch.kiem_dia_chi('https://raw.githubusercontent.com/x/y/main/a.json')
    except packs_fetch.LoiTai as refusal:
        check('cho qua địa chỉ công cộng bình thường: ' + str(refusal), False)
    else:
        check('cho qua địa chỉ công cộng bình thường', True)
    # An IPv4 address mapped into IPv6 must be judged as itself, or ::ffff:127.0.0.1 gets in.
    blocked = packs_fetch._dia_chi_cam
    check('::ffff:127.0.0.1 bị coi là nội bộ', blocked('::ffff:127.0.0.1'))
    check('chuỗi không phải IP thì coi như cấm', blocked('khong-phai-ip'))
    check('IP công cộng thì cho qua', not blocked('1.1.1.1'))


def github_shorthand():
    to_url = packs_fetch.url_zip_github
    check('owner/repo@nhánh thành URL tải', to_url('acme/goi@v1').endswith('/zip/refs/heads/v1'))
    check('thiếu nhánh thì mặc định main', to_url('acme/goi').endswith('/zip/refs/heads/main'))
    check('https giữ nguyên', to_url('https://a.dev/x.zip') == 'https://a.dev/x.zip')
    for nonsense in ('', 'linh tinh', 'ftp://a.dev/x.zip'):
        label = f'từ chối địa chỉ vô nghĩa: {nonsense!r}'
        try:
            to_url(nonsense)
        except packs_fetch.LoiTai:
            check(label, True)
        else:
            check(label, False)


def entry_sanitising():
    entry = clean(
        {
            'id': 'acme.x',
            'name': 'Tên trần',
            'description': {'vi': 'a' * 900},
            'version': '1.0.0',
            'tier': 'linh tinh',
            'verified': 'có',
            'download': {'url': 'goi.zip', 'sha256': 'ab', 'size': '12'},
            'truong_la': 'PHẢI BỊ BỎ',
            'author': {'name': 'A' * 200, 'email': 'bo@di'},
        }
    )
    check('bậc lạ bị ép về data (không tin lời khai)', entry['tier'] == 'data')
    check('verified ép thành bool', entry['verified'] is True)
    check('mô tả bị cắt theo trần', len(entry['description']['vi']) == packs_store.MAX_MO_TA)
    check('tên trần thành map đa ngôn ngữ', entry['name'] == {'en': 'Tên trần'})
    check('trường lạ bị bỏ', 'truong_la' not in entry)
    check('trường lạ trong author cũng bị bỏ', set(entry['author']) == {'name'})
    check(
        'size không phải số thì về 0',
        clean({'download': {'size': 'abc'}})['download']['size'] == 0,
    )
    # Card logo: the reader keeps `icon`, and `lay()` only joins a relative path on the
    # index's own host and only accepts images. A card falls back to its letter tile and
    # NEVER draws an image from a foreign host.
    check(
        'bộ đọc giữ lại icon để lưới vẽ logo',
        clean({'id': 'a', 'icon': 'packs/a/assets/a.png'})['icon'] == 'packs/a/assets/a.png',
    )
    # Recommended repos: `upstream` turns into a github.com link on the card, so only a
    # plain owner/name may pass.
    upstream_fields = {
        'repo': 'remotion-dev/skills',
        'ref': 'main',
        'commit': '30d4553ecd46fbc5212fd0ff006ae43af522158b',
        'synced': '2026-10-28',
    }
    kept = clean({'id': 'a', 'upstream': {**upstream_fields, 'extra': 'x'}})['upstream']
    check('upstream keeps repo, ref, commit and date', kept == upstream_fields)
    for bad in ('https://evil.dev/x', 'a/b/c', 'javascript:alert(1)', '../x', 'a/..', '', None):
        check(
            f'upstream with a repo that is not owner/name is dropped: {bad!r}',
            clean({'id': 'a', 'upstream': {'repo': bad}})['upstream'] == {},
        )
    odd_values = {'repo': 'a/b', 'commit': '<b>', 'synced': 'hôm qua', 'ref': 'x y'}
    check(
        'odd commit, date and ref are blanked, the repo stays',
        clean({'id': 'a', 'upstream': odd_values})['upstream']
        == {'repo': 'a/b', 'ref': '', 'commit': '', 'synced': ''},
    )
    check('a pack without upstream has an empty one', clean({'id': 'a'})['upstream'] == {})


GOOD_INDEX = json.dumps(
    {
        'format': 'naota-pack-index',
        'format_version': 1,
        'store': {'name': 'Kho thử'},
        'packs': [
            {
                'id': 'acme.a',
                'name': {'vi': 'Gói A'},
                'version': '1.0.0',
                'category': 'sales',
                'icon': 'https://a.dev/a.png',  # foreign host: dropped
                'download': {'url': 'https://a.dev/a.zip', 'sha256': 'aa', 'size': 10},
            },
            {
                'id': 'acme.b',
                'name': {'vi': 'Gói B'},
                'version': '2.0.0',
                'icon': 'packs/acme.b/assets/b.png',  # relative: joined
                'download': {'url': 'b.zip'},
            },
            {'id': '', 'download': {'url': 'https://a.dev/c.zip'}},  # no id: dropped
            {'id': 'acme.d'},  # nowhere to download from: dropped
        ],
    }
).encode('utf-8')


def fake_download(body=None, error=None):
    """Stands in for packs_fetch.tai: returns `body`, or raises `error` when one is given."""

    async def download(url, header=None, tran=None):
        if error:
            raise error
        return body

    return download


def fetch_store(**options):
    return asyncio.run(packs_store.lay(**options))


def store_reading_and_cache():
    with tempfile.TemporaryDirectory() as folder:
        saved_cache, saved_download = packs_store.CACHE, packs_fetch.tai
        packs_store.CACHE = Path(folder) / 'packs-store-cache.json'
        try:
            fresh_catalog()
            cache_fallbacks()
            wrong_formats()
        finally:
            packs_store.CACHE, packs_fetch.tai = saved_cache, saved_download


def fresh_catalog():
    packs_fetch.tai = fake_download(GOOD_INDEX)
    catalog = fetch_store(lam_moi=True)
    check('đọc được danh mục', catalog['ok'] and len(catalog['packs']) == 2)
    by_id = {pack['id']: pack for pack in catalog['packs']}
    check('bỏ mục thiếu id hoặc thiếu chỗ tải', set(by_id) == {'acme.a', 'acme.b'})
    pack_a, pack_b = by_id['acme.a'], by_id['acme.b']
    zip_url = pack_b['download']['url']
    check(
        'địa chỉ tải tương đối được ghép với địa chỉ kho',
        zip_url.startswith('https://') and zip_url.endswith('b.zip'),
    )
    check(
        'logo tương đối được ghép thành URL cùng host với index',
        pack_b['icon'].startswith('https://')
        and pack_b['icon'].endswith('/packs/acme.b/assets/b.png')
        and urlparse(pack_b['icon']).netloc == urlparse(packs_store.url_kho()).netloc,
    )
    check('logo trỏ sang host lạ bị bỏ, thẻ về ô chữ cái', pack_a['icon'] == '')
    check('có ghi cache xuống đĩa', packs_store.CACHE.is_file())


def cache_fallbacks():
    # While the cache is still fresh the network is NOT called again.
    packs_fetch.tai = fake_download(error=RuntimeError('khong duoc goi'))
    cached = fetch_store()
    check('còn hạn thì dùng cache, không gọi mạng lại', cached['ok'] and not cached['stale'])

    # Expired and the refresh fails: still drawable, but it MUST say the numbers are old.
    stored = json.loads(read(packs_store.CACHE))
    stored['fetched_at'] = time.time() - packs_store.TTL - 10
    packs_store.CACHE.write_text(json.dumps(stored), encoding='utf-8')
    stale = fetch_store()
    check('lấy mới hỏng mà còn cache thì vẫn vẽ được', stale['ok'] and stale['packs'])
    check('và NÓI RÕ là đang xem số liệu cũ', stale['stale'] is True and stale.get('error'))

    # No cache and no network: an empty state, no exception.
    packs_store.CACHE.unlink()
    empty = fetch_store()
    check(
        'không cache mà hỏng thì trả trạng thái rỗng, không nổ',
        empty['ok'] is False and empty['packs'] == [] and empty.get('error'),
    )


def wrong_formats():
    too_new = {'format': 'naota-pack-index', 'format_version': 99, 'packs': []}
    cases = (
        (b'{"format": "cai gi do", "packs": []}', 'không phải danh mục'),
        (json.dumps(too_new).encode(), 'mới hơn'),
        (b'khong phai json', ''),
    )
    for body, expected in cases:
        packs_fetch.tai = fake_download(body)
        result = fetch_store(lam_moi=True)
        check(
            f"từ chối tệp không đúng định dạng ({expected or 'json hỏng'})",
            result['ok'] is False and (not expected or expected in result.get('error', '')),
        )


def server_source_canaries():
    check(
        'KHÔNG để thư viện tự đi theo chuyển hướng (mất quyền kiểm giữa chừng)',
        'follow_redirects=False' in FETCH_PY,
    )
    check(
        'kiểm lại địa chỉ ở MỖI chặng, không chỉ chặng đầu',
        FETCH_PY.count('kiem_dia_chi(target)') >= 1 and 'for _ in range(MAX_REDIRECTS' in FETCH_PY,
    )
    check(
        'chặn theo địa chỉ ĐÃ PHÂN GIẢI, không theo tên máy',
        'getaddrinfo' in FETCH_PY and 'is_global' in FETCH_PY,
    )
    check(
        'kiểm MỌI địa chỉ tên máy phân giải ra, không chỉ cái đầu',
        'for answer in answers' in FETCH_PY,
    )
    check(
        'trần dung lượng áp theo byte thật nhận được, không tin Content-Length',
        'Content-Length' in FETCH_PY and 'aiter_bytes' in FETCH_PY,
    )
    check('nói thật về giới hạn còn lại (DNS rebinding)', 'rebinding' in FETCH_PY.lower())

    check('kho fetch ở phía server, không ở trình duyệt', 'CORS' in STORE_PY)
    check('có trần số gói và trần độ dài', 'MAX_GOI' in STORE_PY and 'MAX_MO_TA' in STORE_PY)

    check('có endpoint đọc kho', "@router.get('/packs/store')" in ROUTES_PY)
    check('có endpoint tải từ địa chỉ', "@router.post('/packs/install-url')" in ROUTES_PY)
    start = ROUTES_PY.index('packs_install_url')
    install_handler = ROUTES_PY[start : start + 2200]
    check(
        'cài từ kho vẫn dừng ở bước SOI, không cài thẳng',
        'pack_install.soi(' in install_handler and 'pack_install.cai(' not in install_handler,
    )
    check('đối chiếu dấu vân tay kho công bố ngay khi tải xong', 'expect_sha256' in install_handler)
    check(
        'cả hai endpoint đều đòi phiên đăng nhập thật',
        install_handler.count('_session_refusal(request)') >= 1,
    )


def grid_basics():
    check('lưới kho có ô tìm kiếm', 'id="pkQ"' in PACKS_JS)
    check('và cột nhóm bấm lọc được', 'data-kho-nhom' in PACKS_JS)
    check("gói đã cài hiện 'Đã cài' thay vì mời cài lại", 'Đã cài' in PACKS_JS)
    check('có bản mới thì đổi nhãn nút', 'Có bản mới' in PACKS_JS)
    # The sentence moved into the i18n dictionary; the page only calls
    # tw("store.catalog_failed_hint"). Both halves are checked: packs.js uses the right key AND
    # vi.json keeps the reassuring sentence ("installing from a .zip still works"). Checking
    # one half would stay green if the text left the page or the key's wording changed.
    check(
        'kho hỏng KHÔNG làm hỏng phần gói đã cài',
        "tw('store.catalog_failed_hint')" in PACKS_JS
        and 'Bạn vẫn cài được gói từ tệp' in VI_STRINGS.get('store.catalog_failed_hint', ''),
    )


def store_lives_in_its_own_repo():
    # A separate repo is the point: adding a pack no longer waits on an app release, and a
    # stranger can open a Pull Request against the store without write access to NAOSO's code.
    default_store = packs_store.STORE_MAC_DINH
    check(
        'kho mặc định trỏ sang repo riêng, không phải repo NAOSO',
        'naota-store' in default_store and '/vuongtex/naota/' not in default_store,
    )
    check(
        'và đọc qua raw.githubusercontent (không phải trang HTML của GitHub)',
        default_store.startswith('https://raw.githubusercontent.com/'),
    )
    check('repo có sẵn tệp danh mục', OLD_INDEX.get('format') == 'naota-pack-index')
    check(
        'và nó đọc được bằng chính bộ đọc',
        all(clean(pack)['id'] for pack in OLD_INDEX_PACKS) if OLD_INDEX_PACKS else True,
    )
    # The OLD catalog in this repo is frozen but must NOT be deleted: older releases point at
    # it by hard-coded path, and without it every machine not yet updated sees an empty store.
    # So it stays, and every download address in it must be ABSOLUTE: a relative one would be
    # joined to the NAOSO repo, which holds no .zip any more.
    check('danh mục cũ vẫn còn cho bản chưa cập nhật', bool(OLD_INDEX_PACKS))
    check(
        'và mọi địa chỉ tải trong đó là tuyệt đối, trỏ sang kho mới',
        all(
            (pack.get('download') or {}).get('url', '').startswith('https://')
            and 'naota-store' in pack['download']['url']
            for pack in OLD_INDEX_PACKS
        ),
    )
    check(
        'danh mục cũ tự nói là đã đông lại, để không ai thêm nhầm vào đó',
        'ĐÔNG LẠI' in (OLD_INDEX.get('_doc') or ''),
    )
    # The real packs moved to the store repo, so this repo keeps no pack files.
    check('repo NAOSO không còn giữ tệp gói', not (ROOT / 'system' / 'packs').exists())


def kinds_of_capability():
    # Owners do not look for a "pack", they look for an assistant or a skill. So the grid must
    # split by KIND, and the four capability pages need a way into their own slice of it.
    check(
        'bộ đọc giữ lại loại năng lực hợp lệ',
        clean({'id': 'a', 'kind': 'skill'})['kind'] == 'skill',
    )
    check(
        "loại lạ rơi về 'bundle' chứ không bị loại khỏi kho",
        clean({'id': 'a', 'kind': 'khong-co-that'})['kind'] == 'bundle',
    )
    check("thiếu loại cũng ra 'bundle', không ra rỗng", clean({'id': 'a'})['kind'] == 'bundle')
    check(
        'năm loại năng lực đều khai được',
        all(
            clean({'id': 'a', 'kind': kind})['kind'] == kind
            for kind in ('agent', 'skill', 'workflow', 'tool', 'connector')
        ),
    )
    check('lưới chia theo loại năng lực', 'data-kho-loai' in PACKS_JS and 'data-loai' in PACKS_JS)
    check('có phân trang khi kho dài ra', 'data-kho-trang' in PACKS_JS and 'PAGE_SIZE' in PACKS_JS)
    # Connectors bundled with the app show in the store, and removing one goes through
    # `core_off`, NOT the pack uninstaller: files under system/ are never touched, since the
    # code tree is read-only on Docker.
    check(
        'gỡ connector của app đi đúng đường core-toggle',
        '/connect/core-toggle' in PACKS_JS and "nguon === 'app'" in PACKS_JS,
    )
    check('mỗi thẻ đeo nhãn loại của nó', 'LOAI[pack.kind]' in PACKS_JS)
    exported = PACKS_JS.split('window.NaotaPacks = {')[-1]
    check(
        'kho mở được kèm loại lọc sẵn',
        'function moKho(' in PACKS_JS and '\n\t\tmoKho,\n' in exported,
    )
    # A preset filter is the INTENT OF ONE CLICK. Left in place, the next visit from the side
    # bar would show a grid cut down to one kind with nothing on screen explaining why.
    after_start = PACKS_JS.split('const startKind = pendingKind;')[-1][:200]
    check(
        'loại lọc sẵn bị XOÁ ngay sau khi dùng, không dính lại lần sau',
        "pendingKind = '';" in after_start,
    )


def console_has(pattern):
    return re.search(pattern, CONSOLE_JS) is not None


def console_word_run(*words, tail=''):
    """True when console.js lists these quoted words in a row, whatever the quote style."""
    pattern = r',\s*'.join(r"""['"]%s['"]""" % re.escape(word) for word in words) + tail
    return console_has(pattern)


def capability_page_tabs():
    page_kinds = (('skills', 'skill'), ('plugins', 'tool'), ('mcp', 'connector'))
    check(
        'mọi loại năng lực có đường sang kho, trợ lý và quy trình đi qua Cộng sự',
        all(console_has(r"""%s: ['"]%s['"]""" % pair) for pair in page_kinds)
        and "window.NaotaPacks.moKho(view.loai, 'workspace'," in WORKSPACE_JS
        and 'data-loai="${kind}"' in WORKSPACE_JS
        and "kindTab('agent'," in WORKSPACE_JS
        and "kindTab('workflow'," in WORKSPACE_JS,
    )
    # Five copies of the store grid would be five things drifting apart within months. A tab
    # only NAVIGATES.
    check(
        'tab kho điều hướng sang kho chứ không nhúng bản sao lưới',
        console_has(r'const (\w+) = LOAI_KHO\[\w+\];[\s\S]{0,2000}?NaotaPacks\.moKho\(\1,')
        and 'veKho' not in CONSOLE_JS,
    )
    # Arriving from a tab with no way back leaves the owner feeling lost, so the tab passes the
    # page it came from and the store draws that button.
    check(
        'tab truyền cả trang gốc để kho vẽ được nút quay lại',
        console_has(r'function hangTabKho\((\w+),[\s\S]{0,2000}?moKho\(\w+, \1,'),
    )
    check(
        'kho vẽ nút quay lại khi vào từ một trang',
        'id="pkQuayLai"' in PACKS_JS and 'pendingBackPage' in PACKS_JS,
    )
    # The way back is fixed ONCE when navigating in (`render`), and every redraw of that visit
    # reads `_veLuot`. Splitting it this way blocks two bugs at once:
    #   - Clearing it during a redraw: the button vanishes right after an install, exactly
    #     when it is needed most.
    #   - Never clearing it: tab in from Skills, leave, come back to the store FROM THE SIDE
    #     BAR, and a "Back to Skills" button points somewhere you never came from. That case
    #     only exists because the store sits on the side bar.
    render_body = body_between(PACKS_JS, 'async function render(el)', 'function moKho(')
    check(
        'đường về chốt một lần lúc vào trang, rồi mới vẽ',
        'sessionBackPage = pendingBackPage;' in render_body
        and 'pendingBackPage = null;' in render_body,
    )
    redraw_body = body_between(PACKS_JS, 'async function redrawPage(el)', 'function moKho(')
    check(
        'và lần vẽ lại đọc đường về của LƯỢT, không đọc ý định của lần bấm tab',
        'const backPage = sessionBackPage;' in redraw_body and "pendingKind = '';" in redraw_body,
    )
    check(
        'CANARY: vẽ lại sau khi cài/gỡ KHÔNG đi qua render (đường về sẽ mất)',
        'redrawPage(el);' in PACKS_JS and PACKS_JS.count('\trender(el);') == 0,
    )


def side_bar_entry():
    # The store is on the side bar. The old reason for hiding it ("the way in is the tab on the
    # page you are on") broke once the store came to hold most of NAOSO's connections: a fresh
    # install with nothing connected has no page to click a tab on. RAIL_AN is no longer empty
    # (the old "chatbots" page id is hidden after merging into Conversations), so the check is
    # exactly the intent: "packs" is NOT in the hidden set.
    hidden = re.search(r'const RAIL_AN = new Set\((.*?)\);', CONSOLE_JS)
    check(
        'kho hiện trên thanh bên',
        hidden is not None
        and '"packs"' not in hidden.group(1)
        and "'packs'" not in hidden.group(1),
    )
    # The Login vault moved into the folded Advanced group, so Connections ends at Channels.
    check('và nằm trong nhóm Kết nối', console_word_run('mcp', 'packs', 'channels', tail=r'\]'))
    check(
        'vẫn giữ trong danh sách trang (nguồn icon và nhãn)',
        console_word_run('packs', 'logs', 'account', 'usage', tail=','),
    )
    # VIEW_META lacked "packs" at first, so the store page header showed the Home title.
    check(
        'trang kho có tiêu đề riêng, không mượn tiêu đề Trang chủ',
        console_word_run('plugins', 'packs', 'logs'),
    )


def grid_layout():
    # The "Installed" block at the bottom is gone: it repeated what the grid already showed,
    # only laid out differently. Its one unique piece, the pause toggle, moved onto the card
    # instead of disappearing: pausing is not removing, and it is needed when a pack is being a
    # nuisance but its settings are worth keeping.
    check("không còn khối 'Đã cài' lặp lại ở cuối trang", '◆ Đã cài' not in PACKS_JS)
    check(
        'bật/tắt tạm chuyển lên thẻ chứ không mất',
        'data-kho-act="tat"' in PACKS_JS and "'/packs/toggle'" in PACKS_JS,
    )
    # The file picker sits IN the grid's toolbar, at the top, not at the bottom of the page.
    check(
        'nút cài từ tệp .zip nằm trên thanh công cụ của lưới',
        PACKS_JS.index('data-kho-zip="1"') < PACKS_JS.index('id="pkGrid"'),
    )
    # The page header (VIEW_META) already says "NAOSO Store"; the body must not repeat it.
    check('không lặp tiêu đề NAOSO Store trong thân trang', '◆ NAOSO Store' not in PACKS_JS)
    check('thanh tab của kho cố định khi cuộn', '.kho-thanh { position: sticky;' in CONSOLE_CSS)
    check('phân trang 18 mục một trang', 'const PAGE_SIZE = 18;' in PACKS_JS)
    # On phones the kind tabs become a dropdown in the pinned bar beside the group one. At most
    # three card columns, and a card keeps only the "runs code" chip.
    check('lưới kho tối đa 3 cột', 'calc((100% - 24px) / 3)' in CONSOLE_CSS)
    check(
        'thẻ kho không còn nhãn loại, chỉ chip chạy mã',
        'kho-chip-ma' in PACKS_JS
        and '\' <span class="prov-kind">\' + esc(tw(lo.nhan))' not in PACKS_JS,
    )
    check(
        'điện thoại chọn loại bằng ô thả xuống',
        'id="pkLoai"' in PACKS_JS
        and 'kindSelect.onchange' in PACKS_JS
        and PACKS_JS.index('id="pkLoai"')
        < PACKS_JS.index('id="pkNhom"')
        < PACKS_JS.index('class="kho-than"'),
    )


def local_pack_files_match_catalog():
    # An entry pointing at a file INSIDE THIS REPO needs that file to exist with the right
    # fingerprint. It is a store's hardest bug to see: the index already points at the new
    # release, the file was never pushed, and the owner gets a download error nobody here sees.
    for pack in OLD_INDEX_PACKS:
        pack_id = pack.get('id')
        download = pack.get('download') or {}
        address = download.get('url', '')
        if address.startswith('https://'):
            continue
        local_file = ROOT / 'system' / address
        check(f"tệp của '{pack_id}' có thật trong repo", local_file.is_file())
        if local_file.is_file():
            content = local_file.read_bytes()
            check(
                f"dấu vân tay của '{pack_id}' khớp danh mục",
                hashlib.sha256(content).hexdigest() == download.get('sha256'),
            )
            check(f"kích thước của '{pack_id}' khớp danh mục", len(content) == download.get('size'))
        check(f"'{pack_id}' khai loại năng lực để lọc được", clean(pack)['kind'] != 'bundle')
        check(
            f"'{pack_id}' khai lĩnh vực và tên lĩnh vực đọc được",
            bool(pack.get('category')) and bool(pack.get('category_label')),
        )


address_gate()
github_shorthand()
entry_sanitising()
store_reading_and_cache()
server_source_canaries()
grid_basics()
store_lives_in_its_own_repo()
kinds_of_capability()
capability_page_tabs()
side_bar_entry()
grid_layout()
local_pack_files_match_catalog()

if failures:
    print(f'\nFAIL - test_kho_goi: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_kho_goi: tất cả pass')
