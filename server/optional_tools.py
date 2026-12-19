"""Optional tools: things Naota can use but that are not baked into the install.

Why this layer exists
---------------------
The browser Naota uses to test its own interface weighs in at a hundred-odd MB, and most people
who run Naota never write code, so they never need it. Shipping it inside the Docker image would
make everyone pay disk and bandwidth for a minority feature on every update; leaving it out
entirely would leave the people who do need it with no way to get it.

So there is a third way, the one Hermes Agent uses (`--skip-browser`, `--ensure browser`): a
NAMED list of optional tools that can be skipped at first and added later with one button.

The boundary that cannot be bent
--------------------------------
Inside Docker, Naota runs as user `naota` (uid 10001) over a read-only source tree. Anything that
needs `apt-get` therefore has to be in the image already (the Dockerfile handles that, see the
WITH_BROWSER_DEPS layer); this module only does what can be downloaded into a writable folder.
Split that way, the image only grows by the system libraries, and the browser itself is fetched
only when someone asks for it.

Downloads go to `STATE_DIR/browsers`, not the user's default cache: STATE_DIR lives on the
mounted volume, so a download SURVIVES every update. Under `~/.cache` it would vanish whenever
the container is rebuilt, and the user would fetch a hundred MB again without knowing why.

Automatic download on first start
---------------------------------
A browser is now part of the basic experience (mbasic is gone, so reading pages and the Facebook
plugins need a real one), so the button is no longer the only way in. `auto_install_browser()`
runs once per server start and fetches the same headless shell in the background when the machine
has nothing Naota can drive. It still stays out of the Docker image, and in STATE_DIR it survives
updates. The download does not have to match the Playwright version the MCP runs: since
16/11/2026 Naota gives the MCP the exact file (`executable_env()`), because the two drifted apart
and broke every Playwright call. It is skipped when a system Chrome/Edge exists, when the user
pressed Remove (marker file), when NAOTA_SKIP_BROWSER is set, and when the image was built
without the system libraries (NAOTA_BROWSER_DEPS=0), since the download could not run there.
"""

import asyncio
import contextlib
import os
import platform
import shutil
import sys
import time
from pathlib import Path


import winproc
import localefmt
from config import STATE_DIR

# Where browsers are downloaded. Playwright reads this variable both when installing and when
# launching, so the Playwright connector must receive this SAME variable to find the copy.
BROWSERS_DIR = STATE_DIR / 'browsers'
ENV_BROWSERS_PATH = 'PLAYWRIGHT_BROWSERS_PATH'

# Python library folder that the old "browser driver library (playwright)" entry installed into,
# for the ChatGPT Web model only. That model is gone, so the folder (about 140 MB) is just junk on
# the mounted volume. The path is kept only so `don_thu_vien_cu()` can clean it up.
PYLIBS_DIR = STATE_DIR / 'pylibs'

# Written by `go()` and cleared by a manual install. It sits OUTSIDE BROWSERS_DIR because `go()`
# deletes that whole folder. Without it the next start would fetch again what the user removed.
REMOVED_MARKER = STATE_DIR / 'browser-removed'
ENV_SKIP = 'NAOTA_SKIP_BROWSER'
ENV_DEPS = 'NAOTA_BROWSER_DEPS'  # the Dockerfile sets it from the WITH_BROWSER_DEPS build-arg

# Upper bound on a download. A slow VPS link still finishes inside this; anything longer is a real
# failure rather than slowness, and hanging silently forever is the worst outcome of all.
TAI_TIMEOUT = 15 * 60.0

_LOG_KEEP = 4000  # how many trailing log characters the screen gets to show
_PROGRESS_WIDTH = 160
_viec: dict = {}  # tool id -> state of the install currently running for it
_TASKS: set = set()  # strong references, so the garbage collector cannot eat a running download

_NO_WINDOW_VALUES = ('false', '0', 'no', 'off')
_TRUE_VALUES = ('1', 'true', 'yes', 'on')


def _mo_ta_trinh_duyet() -> dict[str, str]:
    card = {
        'id': 'browser',
        'ten': localefmt.chu('Trình duyệt (Chromium)', 'Browser (Chromium)'),
        'mo_ta': localefmt.chu(
            'Cho Naota tự mở trang, chụp màn hình và kiểm thử giao diện sau khi sửa code. '
            'Cần cho kết nối Playwright.',
            'Lets Naota open pages, take screenshots and test the interface after editing code. '
            'Needed for the Playwright connection.',
        ),
        'dung_luong_uoc': localefmt.chu('khoảng 100 MB', 'about 100 MB'),
    }
    return card


def _ear():
    """The offline ear module, imported on first use so a browser-only call never loads it."""
    import local_stt

    return local_stt


def _mo_ta_tai_offline() -> dict[str, str]:
    return _ear().describe()


# The offline ear (`local_stt`) is the second optional tool. Its own module knows how it is
# checked, installed and removed; the branches below only hand the work over to it.
CONG_CU = {'browser': _mo_ta_trinh_duyet, 'local_ear': _mo_ta_tai_offline}


def _unknown_tool(tool: str) -> dict:
    return {
        'ok': False,
        'error': localefmt.chu(f'không có công cụ tên {tool!r}', f'no tool named {tool!r}'),
    }


def _known(tool: str) -> bool:
    return tool in CONG_CU


def _job(tool: str) -> dict:
    return _viec.get(tool) or {}


def _is_running(tool: str) -> bool:
    return bool(_job(tool).get('dang_chay'))


def _is_file(path: Path) -> bool:
    """`Path.is_file` that reads an unreadable entry as "not a file" instead of raising."""
    with contextlib.suppress(OSError):
        return path.is_file()
    return False


# Finding what is already there.


def _system_candidates(system: str) -> list:
    if system == 'darwin':
        return [
            Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'),
            Path('/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge'),
        ]
    found = []
    for env_name in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        base = os.getenv(env_name)
        if base:
            found.append(Path(base) / 'Google/Chrome/Application/chrome.exe')
            found.append(Path(base) / 'Microsoft/Edge/Application/msedge.exe')
    return found


_LINUX_BROWSER_COMMANDS = (
    'google-chrome',
    'google-chrome-stable',
    'chromium',
    'chromium-browser',
    'microsoft-edge',
)


def _chrome_he_thong() -> str:
    """Path of a Google Chrome or Edge installed on this machine, empty when there is none.

    A personal computer (Windows, macOS) nearly always has Chrome, which Playwright drives
    through `channel: chrome` with NOTHING to download; a Linux server almost never does. The
    check runs before any download is offered so personal machines skip a pointless 100 MB.
    """
    system = platform.system().lower()
    if system not in ('windows', 'darwin'):
        for command in _LINUX_BROWSER_COMMANDS:
            located = shutil.which(command)
            if located:
                return located
        return ''
    return next((str(c) for c in _system_candidates(system) if _is_file(c)), '')


# One `playwright install chromium` leaves TWO folders behind, not one, and their executables have
# DIFFERENT NAMES:
#   - full build:     browsers/chromium-1194/chrome-linux/chrome
#   - headless shell: browsers/chromium_headless_shell-1194/chrome-linux/headless_shell
# That caused a real bug: the old `_da_tai()` returned whichever folder `iterdir()` listed FIRST
# (disk order, unpredictable), and the executable lookup only knew the name `chrome`. Landing on
# the headless_shell folder found nothing, so the Tools page said "Ready" while the place that
# actually used it said there was no browser to drive: one machine, two opposite answers.
# KNOWN locations come first because they are cheap (a few `is_file` calls). Full builds before
# the trimmed headless ones, every OS in one list: a build folder holds exactly one of these, so
# there is no need to ask which OS this is.
_BINARY_TRONG_BUILD: tuple[str, ...] = (
    'chrome-linux/chrome',
    'chrome-win/chrome.exe',
    'chrome-mac/Chromium.app/Contents/MacOS/Chromium',
    'chrome-linux/headless_shell',
    'chrome-win/headless_shell.exe',
    'chrome-mac/headless_shell',
    # Playwright 1.57+ downloads the Chrome for Testing headless build, with both the folder and
    # the file renamed (`chromium_headless_shell-1248/chrome-headless-shell-linux64/...`).
    'chrome-headless-shell-linux64/chrome-headless-shell',
    'chrome-headless-shell-linux-arm64/chrome-headless-shell',
    'chrome-headless-shell-win64/chrome-headless-shell.exe',
    'chrome-headless-shell-mac-arm64/chrome-headless-shell',
    'chrome-headless-shell-mac-x64/chrome-headless-shell',
)

# Executable NAMES are the durable part: the wrapping folder changes with the Playwright release
# and the CPU (`chrome-linux`, `chrome-linux64`, `chrome-linux-arm64`...). Names are durable but
# not frozen: Playwright 1.57+ renamed `headless_shell` to `chrome-headless-shell`, and without
# that name the Tools page called a complete, working install (Playwright 1.64, headless shell
# 1248) "broken midway". Add a name when Playwright changes one, never replace the old ones:
# machines with an older install must still be recognised.
_TEN_FILE_CHAY = (
    'chrome',
    'chrome.exe',
    'headless_shell',
    'headless_shell.exe',
    'Chromium',
    'chrome-headless-shell',
    'chrome-headless-shell.exe',
)
_FULL_BUILD_NAMES = frozenset({'chrome', 'chrome.exe', 'Chromium'})

# How deep the scan may go. The deepest layout known is macOS,
# chrome-mac/Chromium.app/Contents/MacOS/Chromium, five levels. The cap stops a huge stray folder
# from freezing the Models page.
_SAU_QUET = 6  # folder levels below the build folder


def _scan_for_executable(folder: Path) -> str:
    """Walk `folder` for a file carrying one of the known executable names.

    A full build (`chrome`, `Chromium`) returns at once because it runs both headed and headless;
    a trimmed headless shell only runs hidden, so it is remembered while the walk goes on."""
    depth_base = len(folder.parts)
    fallback = ''
    with contextlib.suppress(OSError):
        for entry in folder.rglob('*'):
            too_deep = len(entry.parts) - depth_base > _SAU_QUET
            if too_deep or entry.name not in _TEN_FILE_CHAY or not _is_file(entry):
                continue
            if entry.name in _FULL_BUILD_NAMES:
                return str(entry)
            fallback = fallback or str(entry)
    return fallback


def _binary_trong(build: Path) -> str:
    """Runnable file inside ONE Playwright build folder, empty when there is none.

    Two passes, and the second is why this fix exists. The earlier version only had the first,
    a hard-coded list of paths, so users who updated still saw "no browser": their machine kept
    the executable in a layout the list did not know. Hard-coding paths that someone else
    generates is a bet that they never change, and Playwright has changed them several times
    (adding the headless_shell build, splitting folders by CPU).

    So when the cheap pass finds nothing, the folder is really scanned for the RIGHT executable
    name. Slower, but it only runs once the fast way has failed, and it does not depend on
    guessing the future correctly."""
    known = (build / rel for rel in _BINARY_TRONG_BUILD)
    hit = next((candidate for candidate in known if _is_file(candidate)), None)
    if hit is not None:
        return str(hit)
    return _scan_for_executable(build)


def chan_doan_trinh_duyet() -> str:
    """One sentence saying WHERE Naota looked and WHAT it found. Empty when nothing is worth saying.

    Why it matters: "no browser Naota can drive" is a dead end. Whoever reads it already pressed
    download and saw it finish, so the sentence says they are wrong without saying where. Users
    were stuck on exactly that sentence for two releases, each round of questions costing an
    update. This line turns a single screenshot into enough facts to fix the problem."""
    where = BROWSERS_DIR
    try:
        if not where.exists():
            return localefmt.chu(
                f'Naota đã tìm trong {where} nhưng thư mục đó chưa có.',
                f'Naota looked in {where} but that folder does not exist.',
            )
        names = sorted(entry.name for entry in where.iterdir() if entry.is_dir())
        if not names:
            return localefmt.chu(
                f'Naota đã tìm trong {where} nhưng thư mục đó rỗng.',
                f'Naota looked in {where} but that folder is empty.',
            )
        listed = ', '.join(names[:6])
        return localefmt.chu(
            f'Naota đã tìm trong {where}, thấy {listed} nhưng không có file chạy nào bên trong.',
            f'Naota looked in {where}, found {listed} but no executable inside.',
        )
    except OSError as exc:
        return localefmt.chu(
            f'Naota không đọc được {where}: {exc}', f'Naota could not read {where}: {exc}'
        )


def _so_ban(name: str) -> int:
    """Build number at the end of a folder name (`chromium-1194` -> 1194); 0 when there is none."""
    tail = name.rpartition('-')[2]
    return int(tail) if tail.isdigit() else 0


def _build_rank(folder: Path) -> tuple:
    # Full builds sort before trimmed headless shells, then newer before older, then by name.
    name = folder.name
    return (name.startswith('chromium_headless_shell'), -_so_ban(name), name)


def _cac_ban_da_tai() -> list[Path]:
    """Every Chromium build folder in BROWSERS_DIR, in PREFERENCE order.

    The FULL build comes before the trimmed headless one (see `_binary_trong`) and newer builds
    before older. The order has to be FIXED rather than whatever `iterdir()` yields: one machine
    giving a different answer on every call is a bug nobody can reproduce."""
    builds = []
    with contextlib.suppress(OSError):
        builds = [
            entry
            for entry in BROWSERS_DIR.iterdir()
            if entry.is_dir() and entry.name.startswith('chromium')
        ]
    return sorted(builds, key=_build_rank)


def downloaded_executable() -> str:
    """Runnable file of the browser Naota downloaded into BROWSERS_DIR, empty when there is none.

    Unlike `duong_dan_chrome()` it never falls back to a system Chrome: it answers "what did
    Naota itself put on this machine", the only file Naota may hand to the MCP unasked."""
    for build in _cac_ban_da_tai():
        executable = _binary_trong(build)
        if executable:
            return executable
    return ''


def duong_dan_chrome() -> str:
    """Path of a RUNNABLE browser file on this machine, empty when the machine has none.

    The ONE source of truth for the Tools page and every place that uses the browser. Each side
    used to check in its own way, so two pages contradicted each other while neither was wrong by
    its own logic. With a single answer that cannot happen again: the card says "Ready" exactly
    when a runnable file really exists."""
    return downloaded_executable() or _chrome_he_thong()


def _da_tai() -> str:
    """Folder of the Chromium build Naota downloaded, empty when there is none.

    It deliberately does NOT require an executable inside: it also answers "is there anything to
    remove" and "where should the size be measured". A half-broken download must still be
    removable with the button, or the user is stuck with a junk folder the interface ignores."""
    builds = _cac_ban_da_tai()
    return str(builds[0]) if builds else ''


def don_thu_vien_cu() -> bool:
    """Delete the playwright library folder left behind by the (removed) ChatGPT Web model.

    Safe to delete outright: ONLY the old "browser driver library (playwright)" button wrote here
    (`pip install --target`), and the only user of that library was the removed model. Without
    this, whoever once pressed install would carry about 140 MB of junk on the mounted volume
    forever, with no button left to remove it. Returns True when something was cleaned."""
    cleaned = False
    with contextlib.suppress(OSError):
        if PYLIBS_DIR.is_dir():
            shutil.rmtree(PYLIBS_DIR, ignore_errors=True)
            cleaned = True
            print(
                f'[cong-cu] đã dọn {PYLIBS_DIR} (thư viện của model ChatGPT Web đã gỡ)',
                file=sys.stderr,
            )
    return cleaned


def _file_size(path: str) -> int:
    with contextlib.suppress(OSError):
        return os.path.getsize(path)
    return 0


def _dung_luong(root: Path) -> int:
    total = 0
    with contextlib.suppress(OSError):
        for folder, _subfolders, files in os.walk(root):
            total += sum(_file_size(os.path.join(folder, name)) for name in files)
    return total


def doc_mb(size: int) -> str:
    if not size:
        return ''
    return f'{size / 1024 / 1024:.0f} MB'


def _browser_state(job: dict, downloaded: str, runnable: str) -> tuple:
    """(status code, sentence for the reader) of the browser card."""
    own_copy = bool(downloaded and runnable and runnable.startswith(str(BROWSERS_DIR)))
    if job.get('dang_chay'):
        return 'dang_cai', localefmt.chu(
            'Đang tải trình duyệt về, việc này mất vài phút.',
            'Downloading the browser, this takes a few minutes.',
        )
    if own_copy:
        return 'san_sang', localefmt.chu(
            'Naota đã tải sẵn một bản Chromium riêng.',
            'Naota has downloaded its own copy of Chromium.',
        )
    if runnable:
        return 'san_sang', localefmt.chu(
            f'Dùng trình duyệt có sẵn trên máy: {runnable}',
            f'Using the browser already on this machine: {runnable}',
        )
    if downloaded:
        broken = localefmt.chu(
            'Có thư mục trình duyệt nhưng thiếu file chạy, bản tải về hỏng dở. Bấm Gỡ rồi tải lại. ',
            'There is a browser folder but no executable, the download broke midway. '
            'Press Remove, then download again. ',
        )
        return 'chua_cai', broken + chan_doan_trinh_duyet()
    return 'chua_cai', localefmt.chu(
        'Máy này chưa có trình duyệt nào Naota lái được.',
        'This machine has no browser Naota can drive yet.',
    )


def _trang_thai_browser(card: dict, job: dict) -> dict:
    downloaded = _da_tai()
    # "Ready" has to mean a RUNNABLE FILE exists, not that a folder does. The card answers the one
    # thing the user cares about, whether they can carry on; reporting done after merely reading
    # a folder is right in words and wrong in fact, and the Models page would contradict it.
    runnable = duong_dan_chrome()
    code, reason = _browser_state(job, downloaded, runnable)
    card['trang_thai'] = code
    card['ly_do'] = reason
    card['go_duoc'] = bool(downloaded)  # only what NAOTA itself downloaded can be removed
    card['duong_dan'] = runnable or downloaded
    card['dung_luong'] = doc_mb(_dung_luong(BROWSERS_DIR)) if downloaded else ''
    return card


def trang_thai(cong_cu: str = 'browser') -> dict:
    """State of one optional tool, enough to draw its card on screen."""
    describe = CONG_CU.get(cong_cu)
    if describe is None:
        return _unknown_tool(cong_cu)
    card = dict(describe())
    job = _job(cong_cu)
    card['ok'] = True
    fill = _ear().status if cong_cu == 'local_ear' else _trang_thai_browser
    card = fill(card, job)
    for field in ('tien_do', 'log', 'loi'):
        card[field] = job.get(field, '')
    return card


def danh_sach() -> list[dict]:
    return list(map(trang_thai, CONG_CU))


# Installing and removing.


def _ghi_log(tool: str, text: str) -> None:
    job = _viec.setdefault(tool, {})
    job['log'] = (job.get('log', '') + text)[-_LOG_KEEP:]
    # Playwright progress lines look like "Downloading Chromium 141.0 (playwright build v1243)"
    # or "|#### | 45% of 158.2 MiB". The last line with any text is what the user gets to see.
    latest = next((line.strip() for line in reversed(text.splitlines()) if line.strip()), None)
    if latest is not None:
        job['tien_do'] = latest[:_PROGRESS_WIDTH]


def _lenh_cai(tool: str) -> tuple[list, str, dict, float, str]:
    """(command, working folder, env, time limit, error when the program cannot be found).

    Kept here so `_chay_tai` only does the RUNNING part: read the log, keep time, record the
    state. A third tool later only needs one more branch in this function."""
    if tool == 'local_ear':
        return _ear().install_command()
    os.makedirs(BROWSERS_DIR, exist_ok=True)
    env = {**os.environ, ENV_BROWSERS_PATH: str(BROWSERS_DIR)}
    # `--only-shell` fetches only the headless shell: much smaller than the full build and enough
    # for the Playwright MCP to run hidden on a server. It once switched to the full build so the
    # ChatGPT Web model could get past Cloudflare; that model is gone, so back to the light one.
    # Machines that already have the full build keep using it, `duong_dan_chrome()` prefers it.
    command = ['npx', '-y', 'playwright@latest', 'install', '--only-shell', 'chromium']
    missing = localefmt.chu(
        'Máy này không có Node (npx), không tải được trình duyệt.',
        'This machine has no Node (npx), so the browser cannot be downloaded.',
    )
    return command, str(BROWSERS_DIR), env, TAI_TIMEOUT, missing


def _kill_quietly(process: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(Exception):
        process.kill()


def _error_text(exc: BaseException) -> str:
    return f'{type(exc).__name__}: {exc}'


async def _pump_output(tool: str, process) -> None:
    while chunk := await process.stdout.read(4096):
        _ghi_log(tool, chunk.decode('utf-8', 'replace'))


async def _run_installer(tool: str, plan: tuple) -> tuple:
    """Run the install command of `plan`: (exit code, None) or (None, reason it failed)."""
    command, folder, env, limit, missing = plan
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
            cwd=folder,
            **winproc.kwargs_no_window(),
        )
    except FileNotFoundError:
        return None, missing
    except Exception as exc:
        return None, _error_text(exc)
    try:
        await asyncio.wait_for(
            asyncio.gather(_pump_output(tool, process), process.wait()), timeout=limit
        )
    except asyncio.TimeoutError:
        _kill_quietly(process)
        minutes = int(limit // 60)
        return None, localefmt.chu(
            f'Chạy quá {minutes} phút chưa xong nên đã dừng. Thử lại khi mạng rảnh hơn.',
            f'Still not done after {minutes} minutes, so it was stopped. '
            'Try again when the network is less busy.',
        )
    except asyncio.CancelledError:
        _kill_quietly(process)
        raise
    except Exception as exc:
        return None, _error_text(exc)
    return process.returncode, None


def _install_verdict(tool: str, exit_code: int) -> tuple:
    """(field, text) recorded once the installer has exited."""
    if exit_code != 0:
        return 'loi', localefmt.chu(
            f'Lệnh cài trả mã lỗi {exit_code}. Xem log bên dưới.',
            f'The install command returned error code {exit_code}. See the log below.',
        )
    if not _cai_xong(tool):
        return 'loi', localefmt.chu(
            'Lệnh chạy xong nhưng không thấy thứ vừa cài đâu.',
            'The command finished but what it installed cannot be found.',
        )
    return 'tien_do', localefmt.chu('Xong.', 'Done.')


async def _chay_tai(tool: str) -> None:
    """Install one optional tool in the background; whichever way it ends, the state says so.

    A cancel now also clears `dang_chay` when it lands while the process is still starting, so
    a card can no longer stay stuck on "installing" after an interrupted start."""
    job = _viec.setdefault(tool, {})
    job.update(
        dang_chay=True,
        loi='',
        log='',
        tien_do=localefmt.chu('Đang chuẩn bị...', 'Preparing...'),
        bat_dau=time.time(),
    )
    try:
        exit_code, failure = await _run_installer(tool, _lenh_cai(tool))
    except asyncio.CancelledError:
        job.update(dang_chay=False, loi=localefmt.chu('Đã dừng giữa chừng.', 'Stopped midway.'))
        raise
    job['dang_chay'] = False
    if failure is not None:
        job['loi'] = failure
        return
    field, text = _install_verdict(tool, exit_code)
    job[field] = text
    outcome = job.get('loi') or 'không'
    print(f'[cong-cu] tải {tool}: mã {exit_code}, lỗi={outcome}', file=sys.stderr)


def _cai_xong(tool: str) -> bool:
    """Whatever the install was for is now on disk and usable."""
    return _ear().installed() if tool == 'local_ear' else bool(duong_dan_chrome())


def bat_dau_cai(cong_cu: str = 'browser') -> dict:
    """Start the download in the BACKGROUND and return at once. The screen polls `trang_thai`."""
    if not _known(cong_cu):
        return _unknown_tool(cong_cu)
    if _is_running(cong_cu):
        return {
            'ok': True,
            'dang_chay': True,
            'note': localefmt.chu('đang tải rồi', 'already downloading'),
        }
    # A manual install cancels an earlier Remove, so the automatic download may run again later.
    if cong_cu == 'browser':
        REMOVED_MARKER.unlink(missing_ok=True)
    t = asyncio.get_event_loop().create_task(_chay_tai(cong_cu))
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)
    return {'ok': True, 'dang_chay': True}


def _remove_offline_ear() -> dict:
    if _is_running('local_ear'):
        return {
            'ok': False,
            'error': localefmt.chu(
                'Đang cài, chờ xong rồi gỡ.', 'Installing, wait until it finishes.'
            ),
        }
    _viec.pop('local_ear', None)
    return _ear().remove()


def go(cong_cu: str = 'browser') -> dict:
    """Delete the copy Naota downloaded itself. NEVER touches the machine's own browser."""
    if not _known(cong_cu):
        return _unknown_tool(cong_cu)
    if cong_cu == 'local_ear':
        return _remove_offline_ear()
    target = BROWSERS_DIR
    if not _da_tai():
        return {
            'ok': False,
            'error': localefmt.chu(
                'Không có bản nào do Naota cài để gỡ.',
                'There is no copy installed by Naota to remove.',
            ),
        }
    try:
        shutil.rmtree(target, ignore_errors=True)
        _viec.pop(cong_cu, None)
        with contextlib.suppress(OSError):
            REMOVED_MARKER.write_text(time.strftime('%Y-%m-%d %H:%M:%S'), encoding='utf-8')
    except Exception as exc:
        return {'ok': False, 'error': _error_text(exc)}
    return {'ok': True}


def _env_on(variable: str) -> bool:
    return os.getenv(variable, '').strip().lower() in _TRUE_VALUES


def auto_install_skip_reason() -> str:
    """Why the first-start download should NOT run on this machine; empty when it should.

    A reason instead of a bool, so the startup log names the gate that held it back."""
    if _env_on(ENV_SKIP):
        return f'{ENV_SKIP} is set'
    if os.getenv(ENV_DEPS, '').strip() == '0':
        return 'image built without the Chromium system libraries'
    if REMOVED_MARKER.exists():
        return 'the user removed the browser'
    if _is_running('browser'):
        return 'already downloading'
    present = duong_dan_chrome()
    if present:
        return f'browser already present: {present}'
    if not shutil.which('npx'):
        return 'no npx on PATH'
    return ''


async def auto_install_browser(on_ready=None) -> str:
    """Download the browser once in the background when this machine needs one.

    It awaits the same `_chay_tai` the Tools button uses, so the Tools card shows the progress
    and a button press during the download only gets "already downloading". `on_ready` runs after
    a successful download: an MCP hub built before it has no PLAYWRIGHT_BROWSERS_PATH and must be
    rebuilt to see the new copy. Returns what happened, for the log."""
    reason = auto_install_skip_reason()
    if reason:
        return f'skipped: {reason}'
    await _chay_tai('browser')
    failure = _job('browser').get('loi')
    if failure:
        # No retry in this run: the next start tries again, and the Tools button still works.
        return f'failed: {failure}'
    if on_ready:
        try:
            on_ready()
        except Exception as exc:  # noqa: BLE001 - the download itself succeeded
            print(
                f'[cong-cu] hub refresh after browser download failed: {_error_text(exc)}',
                file=sys.stderr,
            )
    return 'installed'


def env_cho_connector() -> dict[str, str]:
    """Env the Playwright MCP process needs so it can see the downloaded copy."""
    if not _da_tai():
        return {}
    return {ENV_BROWSERS_PATH: str(BROWSERS_DIR)}


def env_playwright() -> dict[str, str]:
    """Every env variable a Playwright MCP process needs on THIS machine.

    Gathered here so knowledge about Playwright lives in exactly ONE place: `mcp_store` only asks
    and does not need to know one connector's variable names. A browser the user picked in the
    form is already in their env, and the `setdefault` over there does not overwrite it."""
    return {**env_cho_connector(), 'PLAYWRIGHT_MCP_BROWSER': trinh_duyet_mac_dinh()}


ENV_EXECUTABLE = 'PLAYWRIGHT_MCP_EXECUTABLE_PATH'
# Ways a user points the Playwright MCP at a browser of their own. Any one of them present means
# Naota keeps out: a CDP endpoint, the browser extension or a config file all make an executable
# path pointless or wrong.
_OWN_BROWSER_ENV = (
    ENV_EXECUTABLE,
    'PLAYWRIGHT_MCP_CDP_ENDPOINT',
    'PLAYWRIGHT_MCP_ENDPOINT',
    'PLAYWRIGHT_MCP_EXTENSION',
    'PLAYWRIGHT_MCP_CONFIG',
)
_OWN_BROWSER_FLAGS = (
    '--browser',
    '--executable-path',
    '--cdp',
    '--cdp-endpoint',
    '--endpoint',
    '--extension',
    '--config',
)
_SHELL_NAMES = (
    'headless_shell',
    'headless_shell.exe',
    'chrome-headless-shell',
    'chrome-headless-shell.exe',
)


def _flag_in(args, flags: tuple) -> bool:
    def names_flag(arg: str) -> bool:
        return any(arg == flag or arg.startswith(f'{flag}=') for flag in flags)

    return any(names_flag(str(arg)) for arg in args or ())


def _env_text(env: dict, key: str) -> str:
    return str(env.get(key) or '').strip()


def executable_env(env: dict, args=()) -> dict:
    """`{PLAYWRIGHT_MCP_EXECUTABLE_PATH: <file>}` when the Playwright MCP should run Naota's copy.

    Why it exists (16/11/2026, a team chat where every Playwright call failed): the connector runs
    `@playwright/mcp@latest` while Naota's download button runs `playwright@latest install
    --only-shell chromium`. Two packages on their own release schedules: that day the MCP (0.0.85,
    playwright-core 1.66.0-alpha) asked for the full build `chromium-1254` while the button
    fetched `chromium_headless_shell-1255` through Playwright 1.65.1, and that install
    garbage-collected 1254. The MCP only looks for its own revision and never falls back to a headless shell, so it
    died with "Browser chrome-for-testing is not installed". Keeping the two versions in step is a
    race Naota cannot win for good; naming the file is not. With this variable the same MCP
    navigated and took screenshots on the 1255 headless shell.

    `env` is the connection's env as already resolved (the user's values first) and `args` its
    command arguments. Returns `{}` whenever the user chose a browser themselves (another browser,
    their own path, a CDP endpoint, the extension, a config file, a flag in the args), when Naota
    downloaded nothing, and when the only download is a headless shell while the user asked to
    see the window, which a headless shell cannot show."""
    user_chose = any(_env_text(env, key) for key in _OWN_BROWSER_ENV) or _flag_in(
        args, _OWN_BROWSER_FLAGS
    )
    wants_chromium = (_env_text(env, 'PLAYWRIGHT_MCP_BROWSER') or 'chromium').lower() == 'chromium'
    executable = '' if user_chose or not wants_chromium else downloaded_executable()
    shows_window = _env_text(env, 'PLAYWRIGHT_MCP_HEADLESS').lower() in _NO_WINDOW_VALUES
    if shows_window and Path(executable).name in _SHELL_NAMES:
        executable = ''
    return {ENV_EXECUTABLE: executable} if executable else {}


def trinh_duyet_mac_dinh() -> str:
    """Sensible `browser` value for the Playwright connector on this machine.

    A personal machine with Chrome or Edge uses the matching channel (`chrome` or `msedge`,
    nothing to download). A Linux server or a system Chromium uses `chromium`. Answering a hard
    `chrome` whenever `_chrome_he_thong()` is non-empty would make the Playwright MCP complain
    about missing Chrome on a Windows machine that only has Edge."""
    if _da_tai():
        return 'chromium'
    installed = _chrome_he_thong()
    lowered = Path(installed).name.lower() if installed else ''
    if 'edge' in lowered:
        return 'msedge'
    return 'chrome' if lowered and 'chromium' not in lowered else 'chromium'
