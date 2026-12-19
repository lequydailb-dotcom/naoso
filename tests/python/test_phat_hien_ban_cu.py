"""Stale-code watchdog: the page must notice when the code it runs does NOT match
the server.

    python tests/run.py phat_hien_ban_cu      (NO network)

The real incident: uploading still would not take several files, even though the
fix WAS on main and the server HAD been updated. The browser was running an OLD
`sessions-ui.js` while the label right next to that very box showed the NEW
text. The two travel by different roads:

    i18n dictionary -> fetched with `cache: no-cache`         -> always asks the server, always fresh
    .js/.css files  -> `?v=<version>` + one-year immutable    -> frozen whenever some cache layer
                                                                  ignores the `?v=` part

That is the worst way to break because it is SILENT: the user decides the fix
"did nothing" and the code must be wrong, and whoever debugs it can never
reproduce it. The repo had hit this once already: the comment in `root()` tells
how console.js stayed frozen across dozens of releases.

Two ideas this test pins:

1. **Comparing VERSION NUMBERS is not enough.** In the case above the numbers matched
   and the content was old. So the CONTENT is compared: the server embeds a crc32 of
   every file into the page, and `freshness.js` fetches those same URLs again (from
   cache, no network cost), hashes them and compares.

2. **The reference point is always fresh.** `index.html` is served `no-store`, so it is
   current even when every file around it is stale, which keeps the
   `<script id="naota-fresh">` block truthful. `freshness.js` itself loads WITHOUT `?v=`
   and is stamped `no-cache`: a watchdog that goes stale too guards nothing.

All four outcomes were tried in a real Chromium before committing: every file fresh
-> silence; one file held back -> it is named; still stale after a reload -> the
message switches to plain instructions; server version changed -> offer to reload."""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import re
import zlib

MAIN_SRC = (SERVER / 'main.py').read_text(encoding='utf-8')
FRESHNESS_JS = (DASHBOARD / 'freshness.js').read_text(encoding='utf-8')
INDEX_HTML = (DASHBOARD / 'index.html').read_text(encoding='utf-8')

failed_labels = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note) + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failed_labels.append(label)


def route_body(header):
    """Source of one FastAPI handler in main.py, up to the next `@app.` decorator."""
    return MAIN_SRC.split(header, 1)[1].split('\n@app.', 1)[0]


# ---- 1. Server side: content fingerprints and a cheap endpoint to ask again ----
for label, needle in (
    ('có hàm băm vân tay từng file tĩnh', 'def _asset_fp_one'),
    ('dùng zlib.crc32 (tốc độ C, khớp được với JS)', 'zlib.crc32'),
    ('nhớ theo (mtime, size) nên gọi lại vẫn rẻ', 'st.st_mtime_ns, st.st_size'),
    ('có cổng /app-version cho trang hỏi lại', '@app.get("/app-version")'),
):
    expect(label, needle in MAIN_SRC)

app_version_src = route_body('async def app_version')
# Look at the code only, not the comments: the docstring mentions "/version goes to
# GitHub" to explain why the two endpoints are separate, and matching that would be
# a false alarm.
app_version_code = '\n'.join(
    line
    for line in app_version_src.split('\n')
    if not line.strip().startswith('#') and '"""' not in line
)
expect(
    'CANARY: /app-version KHÔNG chạm mạng (khác /version đi hỏi GitHub, timeout 8 giây)',
    'httpx' not in app_version_code and 'AsyncClient' not in app_version_code,
    app_version_code[:120],
)
expect(
    'và trả cả phiên bản lẫn vân tay',
    '"version"' in app_version_src and '"assets"' in app_version_src,
)

root_src = route_body('async def root()')
expect('trang nhúng khối naota-fresh', 'id="naota-fresh"' in root_src)
# The fingerprint regex keys off `?v=`, so running it after `?v=` has been rewritten finds
# nothing at all. The call goes through asyncio.to_thread(_asset_fps, html) (the first call
# hashes every file), so both spellings are accepted.
fingerprint_call = re.search(r'_asset_fps(?:\(|, )html', root_src)
expect(
    'CANARY: vân tay tính TRƯỚC khi viết lại ?v= (tính sau là ra rỗng)',
    bool(fingerprint_call) and fingerprint_call.start() < root_src.index('re.sub('),
    root_src[:200],
)
expect(
    'index.html vẫn trả no-store (điểm tựa phải luôn mới)',
    'no-cache, no-store, must-revalidate' in root_src,
)

# ---- 2. The watchdog must never go stale itself ----
# The canary holds on to the COMPARISON with the file name, not on how the path is read:
# an earlier release moved all three middlewares from `request.url.path` to
# duong_dan_router() (scope["path"]) because a Host header can bend url.path (see
# test_host_header_khong_lach_dang_nhap.py). The no-cache stamp did not change, so pin the
# intent, not a variable name.
FRESHNESS_ROUTE_MATCH = '== "/static/freshness.js"'
expect(
    'CANARY: freshness.js được đóng dấu no-cache',
    FRESHNESS_ROUTE_MATCH in MAIN_SRC
    and MAIN_SRC.split(FRESHNESS_ROUTE_MATCH, 1)[1][:200].count('no-cache') >= 1,
)
expect(
    'CANARY: index.html nạp freshness.js KHÔNG kèm ?v=',
    '<script src="/static/freshness.js"></script>' in INDEX_HTML,
)
# Loaded after the others, a stale script higher up that crashes would take the watchdog
# down with it, at the very moment it is needed.
expect(
    'và nạp SỚM, trước cả i18n',
    INDEX_HTML.index('/static/freshness.js') < INDEX_HTML.index('/static/i18n/index.js'),
)

# ---- 3. Both crc32 implementations must agree bit for bit, or the watchdog cries wolf ----
expect(
    'freshness.js tự cài crc32, không GỌI crypto.subtle',
    '0xedb88320' in FRESHNESS_JS.lower() and 'crypto.subtle.digest' not in FRESHNESS_JS,
)
# Why no crypto.subtle: it only exists in a secure context, and Naota is very often
# opened over plain http:// on the VPS IP; relying on it would mute the watchdog exactly
# when it matters.
expect(
    'CANARY: có ghi lý do không dùng crypto.subtle (http:// theo IP là ca thật)',
    'it only exists in a secure context' in FRESHNESS_JS,
)

CRC32_POLY = 0xEDB88320


def build_crc_table():
    table = []
    for byte in range(256):
        value = byte
        for _bit in range(8):
            value = (CRC32_POLY ^ (value >> 1)) if (value & 1) else (value >> 1)
        table.append(value & 0xFFFFFFFF)
    return table


CRC_TABLE = build_crc_table()


def crc32_like_freshness_js(data):
    """Table-driven CRC-32, the same steps freshness.js runs in the browser."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc = CRC_TABLE[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return format((crc ^ 0xFFFFFFFF) & 0xFFFFFFFF, '08x')


def crc32_like_server(data):
    return format(zlib.crc32(data) & 0xFFFFFFFF, '08x')


for asset in ('freshness.js', 'sessions-ui.js', 'style.css'):
    content = (DASHBOARD / asset).read_bytes()
    expect(
        f'crc32 kiểu JS khớp zlib.crc32 trên {asset}',
        crc32_like_freshness_js(content) == crc32_like_server(content),
    )
# Accented Vietnamese text: both sides must hash the UTF-8 BYTES, not the characters.
accented = 'Bấm để chọn file từ máy (chọn được nhiều)'.encode('utf-8')
expect(
    'và khớp cả trên chuỗi UTF-8 có dấu (băm theo byte, không theo ký tự)',
    crc32_like_freshness_js(accented) == crc32_like_server(accented),
)

# ---- 4. Behaviour: measure the right thing, and never hijack the user's page ----
# Forcing a refresh would measure the file on the SERVER, the wrong end. What matters is
# the copy the browser is running, so the default cache mode has to stay.
expect(
    'CANARY: tải file KHÔNG ép làm mới (phải đo đúng bản đang chạy)',
    all(f'cache: {q}{mode}{q}' not in FRESHNESS_JS for q in '"\'' for mode in ('reload', 'no-cache')),
)
expect('nhưng /app-version thì hỏi thẳng máy chủ', "cache: 'no-store'" in FRESHNESS_JS)
# Tự tải lại là cướp mất câu người dùng đang gõ dở - tệ hơn hẳn cái nó chữa.
expect(
    'CANARY: KHÔNG tự động tải lại trang, chỉ mời',
    'location.reload()' in FRESHNESS_JS and 'Never reload on its own' in FRESHNESS_JS,
)
expect('có chống vòng lặp tải lại vô tận', 'naota-fresh-reloaded' in FRESHNESS_JS)
expect('tải lại rồi vẫn cũ thì đổi sang câu chỉ thẳng cách làm', 'Ctrl+Shift+R' in FRESHNESS_JS)
expect(
    'gọi ĐÚNG TÊN file đang cũ (để còn lần ra tầng cache nào giữ)', 'names.slice(0, 3).join' in FRESHNESS_JS
)
expect('đo SAU khi trang dựng xong, không làm chậm lúc mở app', "addEventListener('load'" in FRESHNESS_JS)
expect('server chưa nhúng khối (bản cũ) thì im lặng, không phá gì', 'if (!manifest) return;' in FRESHNESS_JS)
expect('không dùng em dash trong mã nguồn (luật CLAUDE.md)', '—' not in FRESHNESS_JS)

print()
if failed_labels:
    print(f'ĐỎ {len(failed_labels)} mục: ' + '; '.join(failed_labels[:4]))
    raise SystemExit(1)
print('Tất cả xanh.')
