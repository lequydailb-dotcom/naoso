"""Once Chromium is downloaded, EVERY part of Naota must see it.

Run with: python tests/run.py do_trinh_duyet

The real bug: two pages disagreed on the SAME machine:

    Tools page   ->  "Trình duyệt (Chromium)  ● Sẵn sàng  · 260 MB"
    Models page  ->  "Chưa có trình duyệt nào Naota lái được. Mở trang Công cụ rồi bấm tải"

The hidden consequence: the "Đăng nhập ChatGPT" button was only drawn when the Web engine said it
was usable, so a user who downloaded the full 400 MB still had nowhere to click to connect.

The cause: ONE `playwright install chromium` leaves TWO folders, and the two executables have
DIFFERENT NAMES (checked against the real Playwright build in this container):

    chromium-1194/chrome-linux/chrome
    chromium_headless_shell-1194/chrome-linux/headless_shell

The old code took the first folder `iterdir()` returned (disk order, unsorted) and only looked
for the name `chrome`. Landing on the headless_shell folder found nothing. The Tools page only
asked "is there a folder", so it still reported done. Neither side was wrong by its own logic,
which is exactly why they had to share one source instead of being patched one by one.

The invariant, in one sentence:
**the Tools page says "Sẵn sàng" if and only if a browser executable really exists.**

(This file used to compare the Tools page with the ChatGPT Web engine. That engine was removed, so
only one side remains; browser detection still serves the Playwright MCP connector.)
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-dotd-')

import optional_tools  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


def lay_out(*builds):
    """Rebuild BROWSERS_DIR holding exactly the listed (folder, file) builds."""
    shutil.rmtree(optional_tools.BROWSERS_DIR, ignore_errors=True)
    for folder, relative_file in builds:
        target = optional_tools.BROWSERS_DIR / folder / relative_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('x', encoding='utf-8')


def chrome_path():
    return optional_tools.duong_dan_chrome()


def tools_page_ready():
    return optional_tools.trang_thai('browser')['trang_thai'] == 'san_sang'


FULL_BUILD = ('chromium-1194', 'chrome-linux/chrome')
HEADLESS_BUILD = ('chromium_headless_shell-1194', 'chrome-linux/headless_shell')

# Part 1: the real scene, one install command and two folders.
lay_out(FULL_BUILD, HEADLESS_BUILD)
expected = str(optional_tools.BROWSERS_DIR / 'chromium-1194' / 'chrome-linux' / 'chrome')
check('an executable is found', chrome_path() == expected, chrome_path())
check(
    'the FULL build is preferred over the slim headless one', 'headless_shell' not in chrome_path()
)
check('the Tools page says Sẵn sàng', tools_page_ready())


# CANARY: rebuild EXACTLY the old algorithm and prove it comes back empty on this very scene.
# Without this the checks above only say "it works now", not where it used to break.
def old_lookup():
    first_folder = ''
    for entry in optional_tools.BROWSERS_DIR.iterdir():  # NOT sorted, just like the old code
        if entry.is_dir() and entry.name.startswith('chromium'):
            first_folder = str(entry)
            break
    if not first_folder:
        return ''
    for relative in (
        'chrome-linux/chrome',
        'chrome-win/chrome.exe',
        'chrome-mac/Chromium.app/Contents/MacOS/Chromium',
    ):
        candidate = Path(first_folder) / relative
        if candidate.is_file():
            return str(candidate)
    return ''


# iterdir order depends on the disk, so the old code failed only SOMETIMES. Force it onto the bad
# branch by dropping the full build: then the old code is CERTAINLY wrong and the new one must work.
lay_out(HEADLESS_BUILD)
check('CANARY: the old code is blind to the headless_shell folder', old_lookup() == '')
check(
    'only the slim build -> the new code STILL finds an executable',
    chrome_path().endswith('headless_shell'),
    chrome_path(),
)
check('only the slim build -> the Tools page still says Sẵn sàng', tools_page_ready())

# Part 1b: UNKNOWN LAYOUTS. Scan for the executable instead of guessing paths.
#
# The wrong-folder pick was fixed, but finding the executable was still a hard-coded path list.
# Users updated and still saw "no browser", because their machine kept the executable in a layout
# not on the list. Playwright has changed layouts several times and also splits folders by CPU:
# `chrome-linux64` and `chrome-linux-arm64` both exist, as reading playwright-core shows. Hard-coding
# paths of something others generate bets that they never change it again.
for layout_name, relative_file in (
    ('an ARM64 machine', 'chrome-linux-arm64/headless_shell'),
    ('a folder name with a 64 suffix', 'chrome-linux64/chrome'),
    ('a layout never seen before', 'build/v3/nested/deep/chrome'),
):
    lay_out(('chromium_headless_shell-1243', relative_file))
    check(
        f'{layout_name}: the executable is still found',
        chrome_path().endswith(relative_file.rsplit('/', 1)[-1]),
        chrome_path(),
    )
    check(f'{layout_name}: the Tools page says Sẵn sàng', tools_page_ready())

# The scan must NOT grab anything at hand: a folder full of files with no executable among them
# must be reported as having none, not as the first file seen.
lay_out(('chromium-1243', 'chrome-linux/libEGL.so'), ('chromium-1243', 'chrome-linux/icudtl.dat'))
if not optional_tools._chrome_he_thong():
    check(
        'a folder full of files but NO executable -> reported as none',
        chrome_path() == '',
        chrome_path(),
    )

# With both present the full build still wins, even in the stranger layout.
lay_out(
    ('chromium_headless_shell-1243', 'chrome-linux/headless_shell'),
    ('chromium-1243', 'chrome-linux-arm64/chrome'),
)
check(
    'both present in odd layouts -> the full build is still chosen',
    chrome_path().endswith('chrome'),
    chrome_path(),
)

# A bug already met (Playwright 1.64): Chrome for Testing's headless build renamed both its folder
# and its EXECUTABLE to `chrome-headless-shell`. Fully installed and working, yet the Tools page said
# "thiếu file chạy, bản tải về hỏng dở" because the new name was not on the list. Rebuild exactly
# that layout, with the two marker files Playwright leaves behind.
lay_out(
    ('chromium_headless_shell-1248', 'chrome-headless-shell-linux64/chrome-headless-shell'),
    ('chromium_headless_shell-1248', 'INSTALLATION_COMPLETE'),
    ('chromium_headless_shell-1248', 'DEPENDENCIES_VALIDATED'),
)
check(
    'Playwright 1.64 (chrome-headless-shell): the executable is found',
    chrome_path()
    .replace(os.sep, '/')
    .endswith('chromium_headless_shell-1248/chrome-headless-shell-linux64/chrome-headless-shell'),
    chrome_path(),
)
check(
    'Playwright 1.64 (chrome-headless-shell): the Tools page says Sẵn sàng, not half-downloaded',
    tools_page_ready(),
    optional_tools.trang_thai('browser'),
)
lay_out(
    ('chromium_headless_shell-1250', 'chrome-headless-shell-linux-riscv64/chrome-headless-shell')
)
check(
    'the new name in an unknown CPU folder: the scan still finds it',
    chrome_path().endswith('chrome-headless-shell'),
    chrome_path(),
)
lay_out(
    ('chromium_headless_shell-1248', 'chrome-headless-shell-linux64/chrome-headless-shell'),
    ('chromium-1248', 'chrome-linux64/chrome'),
)
check(
    'a full build next to a chrome-headless-shell build -> the full one is chosen',
    chrome_path().endswith('chrome'),
    chrome_path(),
)

# Part 1c: the error message must say WHERE it looked and WHAT it found.
#
# "Chưa có trình duyệt nào Naota lái được" is a dead end: whoever reads it already pressed download
# and already saw it finish. It tells them they are wrong without saying where, so every round of
# questions costs one more update.
lay_out()
diagnosis = optional_tools.chan_doan_trinh_duyet()
check(
    'nothing downloaded -> the diagnosis says the folder is empty or missing',
    str(optional_tools.BROWSERS_DIR) in diagnosis
    and ('rỗng' in diagnosis or 'chưa có' in diagnosis),
    diagnosis,
)

lay_out(('chromium_headless_shell-1243', 'chrome-linux/khong-phai-file-chay'))
diagnosis = optional_tools.chan_doan_trinh_duyet()
check(
    'a folder but no executable -> the diagnosis NAMES that folder',
    'chromium_headless_shell-1243' in diagnosis,
    diagnosis,
)

# Part 2: the invariant. "Sẵn sàng" means an executable exists, not merely a folder.
for scene, builds in (
    ('both folders', (FULL_BUILD, HEADLESS_BUILD)),
    ('only the full build', (FULL_BUILD,)),
    ('only the slim build', (HEADLESS_BUILD,)),
    ('an empty folder (half-downloaded)', (('chromium-1194', 'README'),)),
    ('nothing downloaded', ()),
):
    lay_out(*builds)
    ready = tools_page_ready()
    # On a test machine with a system Chrome both sides are true together; the invariant still holds.
    check(
        f'{scene}: Sẵn sàng if and only if an executable exists',
        ready == bool(chrome_path()),
        f'cong_cu={ready} duong={chrome_path()!r}',
    )

# Half-downloaded: never reported as done, but it must be REMOVABLE. Saying "not installed" and then
# locking the Remove button leaves the user stuck with a junk folder the interface pretends is not there.
lay_out(('chromium-1194', 'README'))
browser_state = optional_tools.trang_thai('browser')
if not optional_tools._chrome_he_thong():
    check(
        'half-downloaded -> NOT reported as Sẵn sàng',
        browser_state['trang_thai'] == 'chua_cai',
        browser_state['ly_do'],
    )
    check(
        'half-downloaded -> says to remove it and download again',
        'tải lại' in browser_state['ly_do'],
    )
else:
    print("bỏ qua 2 phép: máy này có sẵn Chrome hệ thống nên nhánh 'hỏng dở' không tới được")
check('half-downloaded -> STILL removable', browser_state['go_duoc'])

# Part 3: detection must be STABLE, not tied to disk order.
lay_out(FULL_BUILD, HEADLESS_BUILD, ('chromium-1200', 'chrome-linux/chrome'))
check('several builds -> the NEWEST is chosen', '1200' in chrome_path(), chrome_path())

repeated = {chrome_path() for _ in range(20)}
check('20 calls give the SAME result', len(repeated) == 1, repeated)

module_source = (SERVER / 'optional_tools.py').read_text(encoding='utf-8')
check('there is explicit sorting rather than trusting iterdir', 'sorted(' in module_source)
check(
    'the reason is written down (two folders, two binary names)', 'headless_shell' in module_source
)

# Part 5: the machine's own software is left alone.
check('removal only deletes the folder Naota downloaded', 'target = BROWSERS_DIR' in module_source)
check(
    "the machine's own Chrome/Edge is looked for before asking for a download",
    '_chrome_he_thong()' in module_source[module_source.index('def duong_dan_chrome') :],
)

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_do_trinh_duyet: tất cả pass')
