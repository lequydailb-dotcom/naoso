"""The Update now button waits until the new version is up, then reloads; no early error.

    python tests/run.py cap_nhat_cho_den_khi_xong      (NO network)

The real bug: on the Docker build, a while after pressing Update now the page said "Bản mới chưa
lên sau một lúc - có thể lỗi.", and right after that it reloaded itself onto the new version.
Cause: the page only waited 12 polls of 3 seconds = 36 seconds, while Watchtower has to pull a
whole new image, which takes longer on a weak machine or a slow line. The update never failed;
only the page gave up too soon.

A REAL failure is written by the server into /update/status (Watchtower reports an error, no new
image found, rollback), and polling stops on that at once. So only a full 10 minutes of silence
counts as stuck.

What is pinned:
  1. No give-up point by poll count (`tries >= 12`) on either button (Settings and Overview).
  2. The waiting cap is 10 minutes, measured by the clock rather than by polls.
  3. After 45 seconds the wording changes to "still pulling", the spinner keeps turning, and no
     warning appears.
  4. While an update is pending and the version watcher (freshness.js) sees the new version, the
     page reloads at once, without an extra "Reload / Later" bar. "At once" means as soon as the
     server answers JSON twice in a row (choSanRoiTaiLai), so the new page does not open while the
     server is still starting.
  5. Real failures still stop at once: the result error/pull_failed/rolled_back branch is intact.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import json
import math
import re
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


def dashboard_file(*parts):
    return DASHBOARD.joinpath(*parts).read_text(encoding='utf-8')


CONSOLE = dashboard_file('console.js')
FRESH = dashboard_file('freshness.js')
LOCALES = {lang: json.loads(dashboard_file('i18n', f'{lang}.json')) for lang in ('vi', 'en')}

failed = []


def check(label, passed, detail=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{detail!r}]'))
    if not passed:
        failed.append(label)


def click_handler(start_regex):
    """One Update now handler: from where polling starts up to the end of its setInterval."""
    begin = re.search(start_regex, CONSOLE).start()
    return CONSOLE[begin : CONSOLE.index('}, 3000);', begin)]


def constant_ms(name):
    """The value of `const NAME = 10 * 60 * 1000;` multiplied out, plus the raw text."""
    found = re.search(rf'const {name} = ([\d\s*]+);', CONSOLE)
    if not found:
        return None, None
    raw = found.group(1)
    return math.prod(int(part) for part in raw.split('*')), raw


QUOTE = r"""['"]"""
SPINNER = rf'ic\({QUOTE}loader{QUOTE}, \{{ cls: {QUOTE}ic-spin{QUOTE} \}}\) \+ {QUOTE} {QUOTE} \+ '
RUNNING = rf'window\.t\({QUOTE}cs\.upd_running_now{QUOTE}\)'
HANDLERS = {
    'trang Cài đặt': click_handler(rf'\w+\.innerHTML =\s*{SPINNER}{RUNNING};'),
    'trang Tổng quan': click_handler(rf'\w+\.innerHTML =\s*{SPINNER}esc\({RUNNING}\);'),
}

check('không còn mốc bỏ cuộc theo số lần dò', re.search(r'tries\s*>=?\s*\d', CONSOLE) is None)
check(
    "không còn câu 'có thể lỗi' báo sớm",
    all('cs.upd_slow' not in text for text in (CONSOLE, LOCALES['vi'])),
)

wait_ms, wait_raw = constant_ms('UPD_WAIT_MS')
check('trần chờ 10 phút', wait_ms == 10 * 60 * 1000, wait_raw)
long_ms, long_raw = constant_ms('UPD_LONG_MS')
check('quá 45 giây thì nói rõ là vẫn đang kéo', long_ms == 45 * 1000, long_raw)

CLOCK = (
    r'const (\w+) = Date\.now\(\);[\s\S]*?'
    r'const (\w+) = Date\.now\(\) - \1;[\s\S]*?'
    r'\2 >= UPD_WAIT_MS'
)
PULLING = rf'{SPINNER}(esc\()?window\.t\({QUOTE}cs\.upd_pulling_long{QUOTE}\)'
for where, code in HANDLERS.items():
    check(f'{where}: tính giờ bằng đồng hồ', re.search(CLOCK, code) is not None)
    check(
        f"{where}: câu 'vẫn đang kéo' đi kèm spinner, không phải cảnh báo",
        re.search(PULLING, code) is not None,
    )
    check(f'{where}: báo trang đang chờ cập nhật', 'window.__naotaUpdating = true' in code)
    # The reload goes through NaotaReloadWhenReady (waits for JSON twice in a row); still
    # automatic, nobody is asked.
    check(f'{where}: bản mới lên thì tự tải lại', 'setTimeout(_taiLaiKhiSan, 1500)' in code)
    stops = 'rolled_back' in code and 'pull_failed' in code
    check(
        f'{where}: lỗi thật vẫn dừng ngay',
        stops and re.search(rf'{QUOTE}error{QUOTE}', code) is not None,
    )
    releases = code.count('window.__naotaUpdating = false')
    check(f'{where}: mọi lối ra thất bại đều nhả cờ đang chờ', releases >= 3, releases)

poll_start = FRESH.index('function pollVersion')
poll_code = FRESH[poll_start : FRESH.index('setInterval(pollVersion', poll_start)]
ready_code = FRESH[FRESH.index('function reloadWhenServerReady') :]
check(
    'freshness.js: đang chờ cập nhật thì tải lại luôn, không hỏi',
    'if (window.__naotaUpdating) reloadWhenServerReady();' in poll_code
    and 'const reloadPage = () => location.reload();' in FRESH
    and 'if (goodRounds >= 2 || giveUp) reloadPage();' in ready_code
    and poll_code.index('__naotaUpdating') < poll_code.index('offerNewVersion('),
)

for lang, strings in LOCALES.items():
    check(f"{lang}: có câu 'vẫn đang kéo'", bool(strings.get('cs.upd_pulling_long')))
    check(f'{lang}: câu hết giờ nói đúng 10 phút', '10' in strings.get('cs.upd_timeout', ''))

print()
if failed:
    print(f'ĐỎ {len(failed)} mục: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả xanh.')
