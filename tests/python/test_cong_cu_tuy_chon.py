"""OPTIONAL tools: the browser is installed with a button rather than baked into the image.

    python tests/run.py cong_cu_tuy_chon

The ask: for the browser on a VPS, put an install button in the plugin area so installing is
a choice, the same way setup offers whether to install the tools.

One constraint cannot be dodged, and it decides how the work is split:
  - In Docker, Naota runs as user `naota`, not root, with read-only source. So whatever needs
    `apt-get` (the system libraries Chromium uses) MUST be in the image; the Dockerfile does
    it in its own measurable layer. CI measured it: 108 MB on an 1824 MB image.
  - The browser itself does NOT go in the image: it is downloaded at run time into
    `STATE_DIR/browsers`, on the mounted volume, so it survives each update instead of a
    re-download of a hundred-odd MB.

And an easy one to miss: a personal computer usually has Google Chrome already, which
Playwright can drive directly. Offering to download another Chromium there is pointless, so
the machine is CHECKED before any offer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-congcu-'))

import optional_tools as ct  # noqa: E402

bad = []


def check(label, passed, got=None):
    note = f'  [{got}]' if not passed and got is not None else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        bad.append(label)


def source(*parts):
    """Text of a file in the repo."""
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as handle:
        return handle.read()


def has(pattern, text):
    return re.search(pattern, text) is not None


# Part 1: the status reads cleanly and never offers a needless install.
card = ct.trang_thai('browser')
CARD_FIELDS = ('id', 'ten', 'mo_ta', 'trang_thai', 'ly_do', 'go_duoc', 'dung_luong_uoc')
check('trả đủ dữ liệu để vẽ một thẻ', all(field in card for field in CARD_FIELDS))
check(
    'trạng thái nằm trong ba giá trị đã quy định',
    card['trang_thai'] in ('san_sang', 'chua_cai', 'dang_cai'),
    card['trang_thai'],
)
check('lý do viết bằng lời cho người đọc, không phải mã máy', len(card['ly_do']) > 15)
check(
    'công cụ không có thật thì báo lỗi rõ, không vỡ',
    ct.trang_thai('khong-co-that').get('ok') is False,
)
check('danh sách trả đúng số công cụ đang khai báo', len(ct.danh_sach()) == len(ct.CONG_CU))

# A machine that already has Chrome/Chromium MUST say ready and not offer a download.
system_browser = ct._chrome_he_thong()
if system_browser:
    check(
        'máy có sẵn trình duyệt thì báo sẵn sàng, không mời tải',
        card['trang_thai'] == 'san_sang' and system_browser in card['ly_do'],
    )
    check('không cho gỡ trình duyệt của hệ thống (Naota không cài nó)', card['go_duoc'] is False)
else:
    check('máy chưa có gì thì mời cài', card['trang_thai'] == 'chua_cai')

# Part 2: removing only touches the copy Naota downloaded itself.
removal = ct.go('browser')
check(
    'chưa tải gì mà bấm gỡ thì từ chối, kèm lý do',
    removal['ok'] is False and 'để gỡ' in removal['error'],
)
check('gỡ công cụ không có thật cũng từ chối gọn', ct.go('khong-co-that').get('ok') is False)

# Part 3: downloads land on the MOUNTED volume, not a throwaway cache.
check(
    'tải vào STATE_DIR/browsers (còn nguyên sau mỗi lần cập nhật)',
    ct.BROWSERS_DIR.name == 'browsers'
    and str(ct.BROWSERS_DIR).startswith(os.environ['NAOTA_STATE_DIR']),
)
check(
    'dùng đúng tên biến môi trường Playwright đọc',
    ct.ENV_BROWSERS_PATH == 'PLAYWRIGHT_BROWSERS_PATH',
)
check('có giới hạn thời gian, không tải treo mãi', ct.TAI_TIMEOUT > 0)

# Part 4: the default browser must MATCH THE MACHINE. Getting this wrong sends the connector
# hunting for Google Chrome inside a Debian container, where it dies with a baffling error.
default = ct.trinh_duyet_mac_dinh()
check(
    'mặc định là chrome, msedge hoặc chromium', default in ('chrome', 'msedge', 'chromium'), default
)


def channel_for(path):
    name = os.path.basename(path).lower()
    if 'edge' in name:
        return 'msedge'
    return 'chromium' if 'chromium' in name else 'chrome'


if system_browser:
    check(
        'máy có trình duyệt hệ thống thì chọn đúng kênh của nó (khỏi tải)',
        default == channel_for(system_browser),
        (system_browser, default),
    )
else:
    check('máy không có gì thì mặc định chromium (bản Naota tải)', default == 'chromium')

# A Windows machine with only Edge (PR 2254) used to get a hard-coded `chrome`, and Playwright MCP
# then reported Chrome missing. Fake each kind of system browser with nothing downloaded, so the
# result does not depend on the machine running the test.
SYSTEM_BROWSERS = [
    (r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe', 'msedge'),
    ('/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge', 'msedge'),
    ('/usr/bin/microsoft-edge', 'msedge'),
    (r'C:\Program Files\Google\Chrome\Application\chrome.exe', 'chrome'),
    ('/usr/bin/chromium-browser', 'chromium'),
    ('', 'chromium'),
]
real_finders = (ct._chrome_he_thong, ct._da_tai)
try:
    ct._da_tai = lambda: ''
    for path, channel in SYSTEM_BROWSERS:
        ct._chrome_he_thong = lambda found=path: found
        shown = path.replace('\\', '/').rsplit('/', 1)[-1] or '(không có)'
        picked = ct.trinh_duyet_mac_dinh()
        check(f'{shown} -> kênh {channel}', picked == channel, picked)
finally:
    ct._chrome_he_thong, ct._da_tai = real_finders

pw_env = ct.env_playwright()
check('env luôn ghi rõ dùng trình duyệt nào', pw_env.get('PLAYWRIGHT_MCP_BROWSER') == default)
check(
    'chưa tải thì không đặt đường dẫn kho trình duyệt (để Playwright tự lo)',
    ct.ENV_BROWSERS_PATH not in pw_env or ct._da_tai(),
)

# Part 5: the hub passes that env to the Playwright process.
store_src = source('server', 'mcp_store.py')
# `launch` is the command AFTER an old default command has been mapped to the current one.
check(
    'mcp_store nhận ra connector Playwright theo LỆNH, không theo id',
    has(r"launch = _command_text\(command, args\)\s*\n\s*if 'playwright' in launch:", store_src),
)
check(
    'và hỏi optional_tools, không tự biết tên biến của connector',
    'optional_tools.env_playwright()' in store_src,
)
check(
    'dùng setdefault: giá trị người dùng tự chọn trong form không bị đè',
    has(r'env_playwright\(\)\.items\(\):\s*\n\s*env\.setdefault', store_src),
)

# Part 6: the HTTP routes need a real session, not an API token.
routes_src = source('server', 'routes', 'tools.py')
check('cả ba endpoint đều kiểm phiên đăng nhập', routes_src.count('_DEPS.co_phien(request)') == 3)
check(
    'cài chạy NỀN rồi trả lời ngay (không giữ HTTP chờ tải cả trăm MB)',
    'bat_dau_cai' in routes_src and 'trả về ngay' in routes_src,
)
main_src = source('server', 'main.py')
check(
    'đăng ký bằng phiên cookie, như trang Gói',
    has(
        r'tools_routes\.register\(app, tools_routes\.ToolsDeps\(\s*\n\s*co_phien=_has_browser_session',
        main_src,
    )
    and 'return cfgmod.valid_session(request.cookies.get("naota_session", ""))' in main_src,
)

# Part 7: the download task keeps a strong REF (an old lesson).
check(
    'task tải được giữ ref mạnh, không để bộ gom rác nuốt',
    '_TASKS.add(t)' in source('server', 'optional_tools.py'),
)

# Part 8: Dockerfile, libraries in the image but NOT the browser.
dockerfile = source('Dockerfile')
check(
    'ảnh có thư viện hệ thống cho Chromium', 'playwright@latest install-deps chromium' in dockerfile
)
check(
    'nằm RIÊNG một lớp và tắt được bằng build-arg',
    'ARG WITH_BROWSER_DEPS=1' in dockerfile and 'if [ "$WITH_BROWSER_DEPS" = "1" ]' in dockerfile,
)
check(
    'CANARY: không tải trình duyệt vào ảnh (việc đó là của nút bấm)',
    not has(
        r'playwright.*install\s+(--only-shell\s+)?chromium(?!\s*-deps)',
        dockerfile.replace('install-deps', 'install_deps'),
    ),
)

# Part 9: the UI. Button on the Tools page, a hint in the Connect form, no wizard question.
console_src = source('dashboard', 'console.js')
# 2026-11-20: the block became the "Software on this machine" view of the Plugins page.
check(
    'trang Công cụ có mục phần mềm trên máy',
    has(r'\bk: [\'"]machine[\'"]', console_src)
    and has(r'function drawMachine\(\w+\)', console_src),
)
check(
    'form nối Playwright nhắc khi máy còn thiếu',
    'nhacCongCuThieu' in console_src and 'id="ctNhac"' in console_src,
)
check(
    'lời nhắc cũng nhận biết theo LỆNH, khớp phía server',
    has(
        r"const (\w+) = \(\(\w+\.command \|\| ''\) \+ ' ' \+ \(\w+\.args \|\| \[\]\)\.join\(' '\)\)\.toLowerCase\(\);"
        r"\s*if \(\1\.indexOf\('playwright'\) < 0\) return;",
        console_src,
    ),
)
check(
    'chỉ hỏi lại tiến độ khi ĐANG tải, không quay vòng vô ích',
    has(r'if \(installing\) _ctTimer = setTimeout', console_src),
)

app_src = source('dashboard', 'app.js')
index_src = source('dashboard', 'index.html')
# The server downloads on first start, so the wizard stopped asking (one setting fewer).
check(
    'setup wizard no longer asks about the browser',
    'wzCtBrowser' not in index_src and 'wzCongCu' not in index_src and 'wzCtBrowser' not in app_src,
)

# Part 9b: the download on first start.
import asyncio  # noqa: E402

real_hooks = (ct.duong_dan_chrome, ct.shutil.which, ct._chay_tai)


def npx_only(name):
    return '/usr/bin/npx' if name == 'npx' else None


def skip_reason():
    return ct.auto_install_skip_reason()


for var in ('NAOTA_SKIP_BROWSER', 'NAOTA_BROWSER_DEPS'):
    os.environ.pop(var, None)
ct.REMOVED_MARKER.unlink(missing_ok=True)
ct.duong_dan_chrome = lambda: ''
ct.shutil.which = npx_only
check('bare machine with npx: download runs', skip_reason() == '')

ct.duong_dan_chrome = lambda: '/opt/google/chrome/chrome'
check('system Chrome present: no download', 'already present' in skip_reason())
ct.duong_dan_chrome = lambda: ''

os.environ['NAOTA_SKIP_BROWSER'] = '1'
check('NAOTA_SKIP_BROWSER turns it off', 'NAOTA_SKIP_BROWSER' in skip_reason())
del os.environ['NAOTA_SKIP_BROWSER']

os.environ['NAOTA_BROWSER_DEPS'] = '0'
check('image without the system libraries: no download', 'libraries' in skip_reason())
del os.environ['NAOTA_BROWSER_DEPS']

ct.shutil.which = lambda name: None
check('no npx: skipped quietly, the button explains', 'npx' in skip_reason())
ct.shutil.which = npx_only

# Removing leaves a marker so the next start does not download again; a manual install clears it.
(ct.BROWSERS_DIR / 'chromium_headless_shell-1248').mkdir(parents=True, exist_ok=True)
check('remove succeeds', ct.go('browser').get('ok') is True)
check('remove writes the opt-out marker', ct.REMOVED_MARKER.exists())
check('after remove: no automatic download', 'removed' in skip_reason())

installer_runs = []
hub_refreshes = []


def refresh_hub():
    hub_refreshes.append(1)


async def finish_ok(tool):
    installer_runs.append(tool)
    ct._viec[tool] = {'dang_chay': False, 'loi': ''}


async def finish_failed(tool):
    ct._viec[tool] = {'dang_chay': False, 'loi': 'network down'}


ct._chay_tai = finish_ok
outcome = asyncio.run(ct.auto_install_browser(refresh_hub))
check(
    'skipped download does not run the installer',
    outcome.startswith('skipped') and not installer_runs,
)


async def manual_then_auto():
    ct.bat_dau_cai('browser')  # a manual install clears the marker
    await asyncio.sleep(0)
    return await ct.auto_install_browser(refresh_hub)


installer_runs.clear()
outcome = asyncio.run(manual_then_auto())
check('manual install clears the marker', not ct.REMOVED_MARKER.exists())
check(
    'successful download refreshes the hub',
    outcome == 'installed' and hub_refreshes == [1],
    outcome,
)

ct._chay_tai = finish_failed
hub_refreshes.clear()
outcome = asyncio.run(ct.auto_install_browser(refresh_hub))
check(
    'failed download is reported, hub untouched',
    outcome.startswith('failed') and not hub_refreshes,
    outcome,
)

ct.duong_dan_chrome, ct.shutil.which, ct._chay_tai = real_hooks
ct._viec.clear()

check(
    'download starts from a startup hook, never at import (tests import main.py)',
    "@app.on_event('startup')" in routes_src
    and 'auto_install_browser(on_ready=_DEPS.lam_moi_hub)' in routes_src,
)
check(
    'Dockerfile tells the server when the image lacks the libraries',
    'ENV NAOTA_BROWSER_DEPS=${WITH_BROWSER_DEPS}' in dockerfile,
)
paths_src = source('tests', 'python', '_paths.py')
check(
    'tests never download a real browser',
    "'NAOTA_SKIP_BROWSER': '1'," in paths_src
    and '_os.environ.update(_NO_REAL_SERVICES)' in paths_src,
)

# Part 10: user-facing text keeps its diacritics and has no em dash.
import json  # noqa: E402

vi = json.loads(source('dashboard', 'i18n', 'vi.json'))
en = json.loads(source('dashboard', 'i18n', 'en.json'))
keys = [key for key in vi if key.startswith('cs.ct_')]
check('đủ chuỗi cho cả hai ngôn ngữ', len(keys) >= 10 and all(key in en for key in keys), len(keys))
check('chuỗi tiếng Việt CÓ DẤU', any(re.search(r'[ạảãáàâăêôơưđ]', vi[key], re.I) for key in keys))
check(
    'chuỗi mới không có em dash',
    all('\u2014' not in vi[key] and '\u2014' not in en[key] for key in keys),
)

print(f'\n{len(bad)} FAIL' if bad else '\nTat ca OK')
raise SystemExit(1 if bad else 0)
