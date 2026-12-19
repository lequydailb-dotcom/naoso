"""Bundled plugin: open, close and list apps on the very machine that runs Naota.

Why a plugin and not a separate Desktop Agent (roadmap Phase 5): wherever Naota IS running on the
user's own Windows machine, two Python files already deliver most of the value. When Naota runs
in Docker on a VPS, `check_fn` refuses and says why; driving a machine OTHER than the one running
Naota is a job for the later Desktop Agent. See voice-call-spec appendix A6.

Three tools, three permission levels:
  - naota_app_list   readonly  installed apps plus running apps
  - naota_app_open   safe      open an app by (fuzzy) name, an http(s) URL, or an absolute path
  - naota_app_close  full      close a running app; POLITE by default (the app may ask to save),
                               `force=true` kills it

Settled: opening and closing both happen AT ONCE, with no second question. Two safety catches
stay because they are not questions: a path to open must sit inside the user's home folder or the
brain, and a close is polite first so an app holding unsaved work still gets to ask.

Every system call goes through a module-level function (`_launch`, `_list_running`, `_kill`,
`_scan_installed`, `_raise_window`) so tests swap in fakes and nothing real opens on the test box.

Outcome words: each result starts with what was CHECKED, not what was attempted. `[done]` means it
was read back (a new process answering to the app, the window in front, the process gone);
`[unverified]` means the request went out and nothing could confirm it; `[ask]` means nothing was
done because doing it would be a guess; `[started]` means it is under way; a failure stays
`ERROR: [failed] ...` so the hub still counts it as an error. A launcher returning proves nothing:
on Windows `os.startfile` returns as soon as a shell starts, not when an app does.
"""

import contextlib
import csv
import difflib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

try:
    import deploy_info
except Exception:  # pragma: no cover - only outside the server, never inside the app
    deploy_info = None

try:
    import winproc

    _no_window = winproc.no_window  # flag that hides the console window on Windows, 0 elsewhere
except Exception:  # pragma: no cover

    def _no_window():
        if os.name != 'nt':
            return 0
        return getattr(subprocess, 'CREATE_NO_WINDOW', 0)


IS_WIN = os.name == 'nt'
IS_MAC = sys.platform == 'darwin'

_BROWSERS = ('google chrome', 'chrome', 'microsoft edge', 'msedge', 'firefox')
_VS_CODE = ('visual studio code', 'code')
_EXPLORER = ('file explorer', 'explorer')
_CALCULATOR = ('calculator', 'calc')

# Words people say for an app -> strings searched for in app names and process images.
# Written without diacritics, in lower case.
ALIASES: dict[str, tuple[str, ...]] = {
    'chrome': ('google chrome', 'chrome'),
    'trinh duyet': _BROWSERS,
    'browser': _BROWSERS,
    'edge': ('microsoft edge', 'msedge'),
    'firefox': ('firefox',),
    'word': ('word', 'winword'),
    'excel': ('excel',),
    'powerpoint': ('powerpoint', 'powerpnt'),
    'outlook': ('outlook',),
    'notepad': ('notepad',),
    'ghi chu': ('notepad', 'notes'),
    'may tinh': _CALCULATOR,
    'calculator': _CALCULATOR,
    'explorer': _EXPLORER,
    'file explorer': _EXPLORER,
    'terminal': ('terminal', 'windows terminal', 'wt', 'cmd'),
    'cmd': ('cmd',),
    'vscode': _VS_CODE,
    'vs code': _VS_CODE,
    'code': _VS_CODE,
    'zalo': ('zalo',),
    'telegram': ('telegram',),
    'spotify': ('spotify',),
    'obsidian': ('obsidian',),
    'antigravity': ('antigravity',),
    'cursor': ('cursor',),
    'paint': ('paint', 'mspaint'),
    'capcut': ('capcut',),
}

# Windows command names `os.startfile` opens directly even without a shortcut (App Paths / PATH).
_WIN_COMMANDS = frozenset(
    'notepad calc mspaint explorer cmd wt code winword excel powerpnt outlook msedge chrome '
    'firefox'.split()
)

# Processes this tool NEVER closes, however well a fuzzy name happens to match them.
_PROTECTED = frozenset(
    'explorer.exe csrss.exe winlogon.exe wininit.exe services.exe lsass.exe svchost.exe dwm.exe '
    'system python.exe pythonw.exe naota.exe uvicorn.exe finder launchd systemd init'.split()
)

# Outcome words, see the module docstring. The tool descriptions tell the model how each may be
# put into words; change both together.
DONE = '[done]'
UNVERIFIED = '[unverified]'
ASK = '[ask]'
STARTED = '[started]'
FAILED = 'ERROR: [failed]'
OUTCOME_RULE = (
    'Kết quả mở đầu bằng [done] (đã kiểm tra thật), [unverified] (đã gửi lệnh nhưng không '
    'xác nhận được: KHÔNG BAO GIỜ nói là đã xong, nói rõ là chưa chắc), [ask] (chưa làm vì '
    'phải đoán: hỏi lại người dùng), [started] (đang chạy) hoặc ERROR: [failed] (không làm được).'
)

# A name shorter than this must match exactly: "wp" begins far too many program names (it hit
# wps.exe and the assistant called WPS Office WhatsApp in the project this code came from).
SHORT_NAME = 4
VERIFY_S = 4.0  # how long a launch is watched for a new process
VERIFY_STEP_S = 0.5
_CLOSE_SETTLE_S = 1.5  # pause before reading back whether a closed app is really gone

_LIST_MAX = 60  # entries per list in naota_app_list
_CACHE: dict = {'t': 0.0, 'apps': []}
_CACHE_TTL = 60.0  # seconds an installed-app scan stays fresh

_ERR_PREFIX = '__ERR__'
_NAME_EXTENSIONS = ('.exe', '.lnk', '.app', '.desktop', '.url')
_SPOKEN_PREFIXES = ('app ', 'ung dung ', 'phan mem ', 'chuong trinh ', 'application ')


# Normalising names and fuzzy matching.


def khong_dau(text: str) -> str:
    """Lower case, no diacritics, `_` and `-` read as spaces, runs of spaces collapsed."""
    folded = str(text or '').strip().lower().replace('đ', 'd')
    bare = ''.join(
        ch for ch in unicodedata.normalize('NFKD', folded) if not unicodedata.combining(ch)
    )
    return ' '.join(bare.replace('_', ' ').replace('-', ' ').split())


def _stem_khong_ext(filename: str) -> str:
    stem = khong_dau(filename)
    for extension in _NAME_EXTENSIONS:
        stem = stem.removesuffix(extension)
    return stem.strip()


def _cum_tim(name: str) -> list[str]:
    """Phrases to match for what the user said: the words themselves plus their aliases."""
    spoken = khong_dau(name)
    for prefix in _SPOKEN_PREFIXES:
        spoken = spoken.removeprefix(prefix)
    return [phrase for phrase in (spoken, *ALIASES.get(spoken, ())) if phrase]


def _letters(phrase: str) -> int:
    return len(phrase.replace(' ', ''))


def score(spoken: str, label: str) -> float:
    """0..1: exact 1.0, prefix 0.95, whole word 0.92, substring 0.9, otherwise difflib."""
    wanted, name = khong_dau(spoken), _stem_khong_ext(label)
    if not (wanted and name):
        return 0.0
    ladder = (
        (wanted == name, 1.0),
        (name.startswith(wanted), 0.95),
        (wanted in name.split() or f' {wanted} ' in f' {name} ', 0.92),
        (wanted in name, 0.9),
    )
    fixed = next((value for hit, value in ladder if hit), None)
    if fixed is not None:
        return fixed
    return difflib.SequenceMatcher(None, wanted, name).ratio()


def best_match(name: str, candidates: list[str], threshold: float = 0.75) -> tuple[str, float]:
    winner, top = '', 0.0
    for phrase in _cum_tim(name):
        exact_only = _letters(phrase) < SHORT_NAME
        for candidate in candidates:
            value = score(phrase, candidate)
            # A two-letter query only counts when it is the whole name.
            counts = value >= 1.0 or not exact_only
            if counts and value > top:
                winner, top = candidate, value
    if top < threshold:
        return '', top
    return winner, top


def _phrase_owns_image(phrase: str, stem: str) -> bool:
    if score(phrase, stem) >= 0.85 and (_letters(phrase) >= SHORT_NAME or phrase == stem):
        return True
    # "visual studio code" -> code.exe, "microsoft edge" -> msedge.exe: a long word of the name
    # inside the image stem, or the whole stem being one of the name's words.
    words = phrase.split()
    if len(stem) >= SHORT_NAME and stem in words:
        return True
    return any(word in stem for word in words if len(word) >= SHORT_NAME)


def image_matches(app_name: str, image: str) -> bool:
    """True when a process image (chrome.exe, Code.exe, msedge.exe) belongs to the app named
    `app_name` (Google Chrome, Visual Studio Code, Microsoft Edge); watches a launch land."""
    process_stem = _stem_khong_ext(image)
    phrases = (p for p in _cum_tim(app_name) if p)
    return bool(process_stem) and any(_phrase_owns_image(p, process_stem) for p in phrases)


# The system layer (tests replace these).


def _start_menu_dirs() -> list[Path]:
    roots = (os.environ.get(variable) for variable in ('ProgramData', 'APPDATA'))
    menus = (Path(root) / 'Microsoft/Windows/Start Menu/Programs' for root in roots if root)
    return [menu for menu in menus if menu.is_dir()]


def _desktop_entry_name(entry: Path) -> str:
    """The `Name=` line of a .desktop file, or the file stem when there is none."""
    with contextlib.suppress(Exception):
        lines = entry.read_text(encoding='utf-8', errors='ignore').splitlines()
        named = next((line for line in lines if line.startswith('Name=')), None)
        if named is not None:
            return named[len('Name=') :].strip()
    return entry.stem


def _installed_candidates():
    """(display name, path) pairs from wherever this OS keeps its app launchers."""
    if IS_WIN:
        for menu in _start_menu_dirs():
            for shortcut in menu.rglob('*.lnk'):
                yield shortcut.stem, shortcut
        return
    if IS_MAC:
        roots = (Path('/Applications'), Path.home() / 'Applications', Path('/System/Applications'))
        for root in roots:
            if root.is_dir():
                for bundle in root.glob('*.app'):
                    yield bundle.stem, bundle
        return
    for root in (Path('/usr/share/applications'), Path.home() / '.local/share/applications'):
        if root.is_dir():
            for entry in root.glob('*.desktop'):
                yield _desktop_entry_name(entry), entry


def _scan_installed() -> list[dict]:
    """[{name, path}] of installed apps: Start Menu .lnk on Windows, /Applications on macOS,
    .desktop files on Linux. The first app of each normalised name wins."""
    found: list[dict] = []
    keys = set()
    for label, location in _installed_candidates():
        key = khong_dau(label)
        uninstaller = IS_WIN and key.startswith('uninstall')
        if key and key not in keys and not uninstaller:
            keys.add(key)
            found.append({'name': label, 'path': str(location)})
    return found


def _installed() -> list[dict]:
    moment = time.time()
    stale = moment - _CACHE['t'] > _CACHE_TTL
    if stale or not _CACHE['apps']:
        scanned = []
        with contextlib.suppress(Exception):
            scanned = _scan_installed()
        _CACHE.update(apps=scanned, t=moment)
    return _CACHE['apps']


def _run(cmd: list[str], timeout: float = 8.0) -> str:
    try:
        done = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding='utf-8',
            errors='ignore',
            creationflags=_no_window(),
        )
    except Exception as exc:
        return f'{_ERR_PREFIX} {type(exc).__name__}: {exc}'
    return done.stdout or ''


# NOT `tasklist /V`: it asks every window for its title and took over 8 seconds on a busy machine
# (measured). Get-Process returns the same facts in under a second. Output is forced to UTF-8,
# otherwise Vietnamese window titles come back as question marks.
_PS_PROCESSES = (
    '[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; '
    'Get-Process | Select-Object ProcessName,Id,MainWindowTitle | '
    'ConvertTo-Csv -NoTypeInformation'
)


def _list_running() -> list[dict]:
    """[{image, pid, title}] of running processes (with the window title on Windows)."""
    if not IS_WIN:
        listing = _run(['ps', '-eo', 'pid=,comm='])
        rows = (line.strip().split(None, 1) for line in listing.splitlines())
        return [
            {'image': Path(row[1]).name, 'pid': row[0], 'title': ''}
            for row in rows
            if len(row) == 2
        ]
    table = _run(['powershell', '-NoProfile', '-Command', _PS_PROCESSES], timeout=15.0)
    processes = []
    for row in csv.reader(io.StringIO(table)):
        if len(row) < 3 or row[0] == 'ProcessName':
            continue
        process_name, pid, title = row[:3]
        if process_name and not process_name.startswith(_ERR_PREFIX):
            processes.append({'image': f'{process_name}.exe', 'pid': pid, 'title': title or ''})
    return processes


def _spawn_detached(argv: list[str]) -> None:
    subprocess.Popen(
        argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_no_window(),
    )


def _quick_run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=10, creationflags=_no_window()
    )


def _open_with_os(location: str, kind: str) -> str:
    if IS_WIN:
        os.startfile(location)  # type: ignore[attr-defined]  # Windows only
        return ''
    if IS_MAC:
        mac = _quick_run(['open', '-a', location] if kind == 'app' else ['open', location])
        return '' if mac.returncode == 0 else (mac.stderr or 'open lỗi').strip()
    if kind in ('url', 'path'):
        _spawn_detached(['xdg-open', location])
        return ''
    # A .desktop entry goes through gtk-launch first; when that fails it is spawned directly.
    launched = location.endswith('.desktop') and (
        _quick_run(['gtk-launch', Path(location).name]).returncode == 0
    )
    if not launched:
        _spawn_detached([location])
    return ''


def _launch(location: str, kind: str) -> str:
    """Really open something. kind: lnk | path | url | command | app (macOS/Linux name).
    Returns "" when it went fine, otherwise the error."""
    try:
        return _open_with_os(location, kind)
    except Exception as exc:
        return f'{type(exc).__name__}: {exc}'


def _applescript_text(value: str) -> str:
    """`value` as an AppleScript string literal, so a quote in an app name cannot break out."""
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _kill_command(image_name: str, force: bool) -> list[str]:
    if IS_WIN:
        return ['taskkill', '/IM', image_name, *(('/F', '/T') if force else ())]
    if not IS_MAC:
        return ['pkill', '-f' if force else '-x', image_name]
    if force:
        return ['pkill', '-x', image_name]
    app = _applescript_text(_stem_khong_ext(image_name))
    return ['osascript', '-e', f'tell application {app} to quit']


def _kill(image_name: str, force: bool) -> str:
    """Close processes by image (chrome.exe). Returns the output or the error as text."""
    return _run(_kill_command(image_name, force))


_NOT_RAISED = (False, False)


def _foreground_script(pid: str) -> str:
    # AppActivate asks; GetForegroundWindow reads back who is really in front, because Windows may
    # deny a background process the foreground and only flash its taskbar button.
    return (
        '$ok = (New-Object -ComObject WScript.Shell).AppActivate([int]' + pid + '); '
        'Start-Sleep -Milliseconds 300; '
        "Add-Type -Namespace J -Name Fg -MemberDefinition '"
        '[DllImport("user32.dll")] public static extern System.IntPtr GetForegroundWindow(); '
        '[DllImport("user32.dll")] public static extern uint '
        "GetWindowThreadProcessId(System.IntPtr h, out uint p);'; "
        '$p = [uint32]0; [void][J.Fg]::GetWindowThreadProcessId('
        '[J.Fg]::GetForegroundWindow(), [ref]$p); '
        'Write-Output "$ok $p"'
    )


def _raise_window(entry: dict, running: list[dict]) -> tuple[bool, bool]:
    """Bring an app that is already running to the front. Returns (asked, verified): `asked` when
    the OS took the request, `verified` when the foreground window read back as that app."""
    image = str(entry.get('image') or '')
    # macOS: `open -a` already raises a running app, so the launch takes care of it.
    if IS_MAC:
        return _NOT_RAISED
    if not IS_WIN:
        if shutil.which('wmctrl') is None:
            return _NOT_RAISED
        reply = _run(['wmctrl', '-x', '-a', _stem_khong_ext(image)])
        return not reply.startswith(_ERR_PREFIX), False
    pid = str(entry.get('pid') or '')
    answer = []
    if pid.isdigit():
        script = _foreground_script(pid)
        answer = _run(['powershell', '-NoProfile', '-Command', script], timeout=10.0).split()
    if len(answer) < 2 or answer[0].lower() != 'true':
        return _NOT_RAISED
    wanted = image.lower()
    own_pids = {str(r.get('pid')) for r in running if str(r.get('image', '')).lower() == wanted}
    return True, answer[1] in own_pids


# When the plugin may run at all.


def _deploy_mode() -> str:
    if deploy_info:
        return deploy_info.deploy_mode()
    return 'windows' if IS_WIN else 'native'


def _has_display() -> bool:
    return bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))


def check_ready() -> str | None:
    if _deploy_mode() == 'docker':
        return (
            'Naota đang chạy trong Docker trên máy chủ, không phải trên máy của bạn, nên không '
            'mở hay đóng app trên máy bạn được. Muốn dùng tính năng này hãy chạy Naota ngay '
            'trên máy tính đang ngồi.'
        )
    if IS_WIN or IS_MAC or _has_display():
        return None
    return 'Máy chạy Naota là Linux không có màn hình (không có DISPLAY), nên không mở app đồ hoạ được.'


# Extensions the OS RUNS rather than shows in a viewer. This tool is `safe` (allowed at auto) and
# naota_write_file can write any extension into the brain, so without this list an auto-level turn
# could write a .bat and then launch it. Apps are opened by NAME (the installed scan, kind
# "lnk"/"app"), never by path, so refusing these paths costs nothing legitimate.
_DUOI_CHAY_DUOC = frozenset(
    '.exe .bat .cmd .com .ps1 .psm1 .vbs .vbe .js .jse .wsf .wsh '
    '.msi .msc .msp .scr .cpl .pif .hta .reg .lnk .url .appref-ms '
    '.jar .sh .bash .command .tool .app .desktop .run .bin .appimage '
    '.py .pyw .rb .pl'.split()
)


def _has_exec_bit(candidate: Path) -> bool:
    try:
        return candidate.is_file() and os.access(candidate, os.X_OK)
    except OSError:
        # Unreadable: count it as runnable, since refusing is the safe side.
        return True


def _la_file_chay_duoc(candidate: Path) -> bool:
    by_extension = candidate.suffix.lower() in _DUOI_CHAY_DUOC
    return by_extension or (not IS_WIN and _has_exec_bit(candidate))


def _resolved(raw) -> Path | None:
    try:
        return Path(raw).resolve()
    except Exception:
        return None


def _duong_dan_cho_phep(target: Path, vault_root: str | None) -> bool:
    """True when `target` lies inside the user's home folder or inside the brain."""
    real = _resolved(target)
    brain = _resolved(vault_root) if vault_root else None
    allowed = [Path.home().resolve(), *([brain] if brain is not None else [])]
    return real is not None and any(real.is_relative_to(root) for root in allowed)


# Tool handlers.


def _window_groups(running: list[dict]) -> list[dict]:
    """Running processes grouped by image, keeping the first meaningful window title."""
    groups: dict[str, dict] = {}
    for process in running:
        image = process['image']
        group = groups.setdefault(image, {'image': image, 'count': 0, 'title': ''})
        group['count'] += 1
        if process.get('title') and not group['title']:
            group['title'] = process['title']
    return [
        {
            'app': _stem_khong_ext(group['image']),
            'image': group['image'],
            'windows': group['count'],
            'title': group['title'][:80],
        }
        for group in groups.values()
        if group['title']
    ]


def _list(args: dict | None, ctx) -> str:
    needle = khong_dau((args or {}).get('filter') or '')
    names = [app['name'] for app in _installed()]
    windows = _window_groups(_list_running())
    if needle:
        names = [label for label in names if needle in khong_dau(label)]
        windows = [
            w for w in windows if needle in khong_dau(w['image']) or needle in khong_dau(w['title'])
        ]
    report = {
        'installed': sorted(names, key=khong_dau)[:_LIST_MAX],
        'installed_total': len(names),
        'running': windows[:_LIST_MAX],
        'hint': 'Gọi naota_app_open với name là tên trong installed (hoặc bí danh như chrome, '
        'word, máy tính); naota_app_close với name khớp app/title trong running.',
    }
    return json.dumps(report, ensure_ascii=False)


def _resolve_path(raw: str, vault_root: str | None) -> tuple[str, str, str]:
    path = Path(raw)
    if not path.exists():
        return '', '', f'không thấy đường dẫn {raw}.'
    if not _duong_dan_cho_phep(path, vault_root):
        return (
            '',
            '',
            'đường dẫn nằm ngoài thư mục người dùng và ngoài brain, tool không mở '
            'để tránh chạy nhầm file hệ thống.',
        )
    if _la_file_chay_duoc(path):
        return (
            '',
            '',
            'đây là file CHẠY ĐƯỢC (script, chương trình, lối tắt), tool không mở '
            'để không chạy mã vừa được ghi trong lượt chat. Mở app thì dùng tên app; '
            'muốn chạy file này thì người dùng tự mở.',
        )
    return str(path), 'path', str(path)


def resolve_open(name: str, vault_root: str | None) -> tuple[str, str, str]:
    """(target, kind, description), or ("", "", why nothing was found)."""
    raw = str(name or '').strip()
    if not raw:
        return '', '', 'thiếu name: tên app, URL hoặc đường dẫn.'
    if raw.lower().startswith(('http://', 'https://')):
        return raw, 'url', raw
    # An absolute path: allowed only inside the home folder or the brain.
    if Path(raw).is_absolute():
        return _resolve_path(raw, vault_root)
    apps = _installed()
    labels = [app['name'] for app in apps]
    chosen, _value = best_match(raw, labels)
    if chosen:
        path = next(app['path'] for app in apps if app['name'] == chosen)
        return path, 'lnk' if IS_WIN else 'app', chosen
    if IS_MAC:
        return raw, 'app', raw  # `open -a` looks the name up itself
    if IS_WIN:
        commands = (phrase.replace(' ', '') for phrase in _cum_tim(raw))
        command = next((c for c in commands if c in _WIN_COMMANDS), None)
        if command is not None:
            return command, 'command', command
    near = [label for label in labels if best_match(raw, [label])[1] >= 0.5][:5]
    if near:
        # Close but not certain: opening the nearest name would be a guess.
        return (
            '',
            'ask',
            f"không chắc '{raw}' là app nào. Gần giống: {', '.join(near)}. Hỏi lại người dùng "
            'muốn mở app nào, hoặc gọi naota_app_list để xem danh sách.',
        )
    return (
        '',
        '',
        f"không thấy app nào tên giống '{raw}' trong máy. Gọi naota_app_list để xem danh sách.",
    )


def _is_protected(image: str) -> bool:
    return f'{_stem_khong_ext(image)}.exe' in _PROTECTED or image.lower() in _PROTECTED


def _running_for(name: str, running: list[dict]) -> list[dict]:
    return [
        process
        for process in running
        if image_matches(name, process.get('image', ''))
        and not _is_protected(str(process.get('image', '')))
    ]


def _send_to_handler(target: str, kind: str, label: str) -> str:
    failure = _launch(target, kind)
    if failure:
        return f'{FAILED} không mở được {label} ({failure}).'
    where = 'trình duyệt' if kind == 'url' else 'app mặc định của loại file này'
    # No read-back is possible: the default handler may already have been open in another tab.
    return f'{UNVERIFIED} Đã gửi {label} tới {where}, không kiểm tra được nó đã hiện lên chưa.'


def _bring_forward(label: str, before: list[dict]) -> str | None:
    """Raise a copy that already runs with a window; None when a launch is still needed."""
    if IS_MAC:
        return None
    windowed = [p for p in _running_for(label, before) if p.get('title') or not IS_WIN]
    if not windowed:
        return None
    asked, verified = _raise_window(windowed[0], before)
    if not asked:
        # It could not be raised (no window API, a tray-only app): launching brings it back.
        return None
    if verified:
        return f'{DONE} {label} đang chạy sẵn, đã đưa cửa sổ lên trước.'
    return (
        f'{UNVERIFIED} {label} đang chạy sẵn, đã yêu cầu đưa cửa sổ lên trước nhưng không '
        'xác nhận được (Windows có thể chỉ nháy biểu tượng ở thanh tác vụ).'
    )


def _new_process_seen(label: str, known_pids: set) -> bool:
    """Poll for up to VERIFY_S seconds for a process of `label` that was not there before."""

    def snapshots():
        for _step in range(int(round(VERIFY_S / VERIFY_STEP_S))):
            time.sleep(VERIFY_STEP_S)
            yield _running_for(label, _list_running())

    return any(any(str(p.get('pid')) not in known_pids for p in fresh) for fresh in snapshots())


def _open(args: dict | None, ctx) -> str:
    asked_for = str((args or {}).get('name') or '')
    destination, kind, label = resolve_open(asked_for, getattr(ctx, 'vault_root', None))
    if not destination:
        return f'{ASK} Chưa mở gì: {label}' if kind == 'ask' else f'{FAILED} {label}'
    if kind in ('url', 'path'):
        return _send_to_handler(destination, kind, label)
    earlier = _list_running()
    # Already running with a window: raise it instead of starting a second copy.
    raised = _bring_forward(label, earlier)
    if raised is not None:
        return raised
    failure = _launch(destination, kind)
    if failure:
        return f'{FAILED} không mở được {label} ({failure}).'
    if _new_process_seen(label, {str(p.get('pid')) for p in earlier}):
        return f'{DONE} Đã mở app {label} (đã thấy tiến trình của nó chạy).'
    if _running_for(label, earlier):
        # Single-instance apps pass the request to the copy already running and exit at once.
        return (
            f'{UNVERIFIED} Đã gửi lệnh mở {label}; nó vốn đang chạy nên không thấy tiến trình '
            'mới để xác nhận.'
        )
    return (
        f'{UNVERIFIED} Đã gửi lệnh mở {label} nhưng sau {int(VERIFY_S)} giây chưa thấy app chạy. '
        'Có thể app khởi động chậm, hoặc lối tắt đã hỏng. Đừng nói là đã mở.'
    )


def _title_hit(phrase: str, title: str) -> bool:
    folded = khong_dau(title)
    # A short name only counts as a whole word of the title.
    return phrase in (folded.split() if _letters(phrase) < SHORT_NAME else folded)


def _match_by_title(raw: str, running: list[dict]) -> str:
    """Image of the process whose window title fits `raw` best, empty when none does."""
    chosen, top = '', 0.0
    phrases = [phrase for phrase in _cum_tim(raw) if phrase]
    titled = (p for p in running if p.get('title'))
    for process in titled:
        hits = (phrase for phrase in phrases if _title_hit(phrase, process['title']))
        for phrase in hits:
            value = 0.85 + min(0.1, len(phrase) / 100)
            if value > top:
                chosen, top = process['image'], value
    return chosen


def resolve_close(name: str, running: list[dict]) -> tuple[str, str]:
    """(image, empty reason) or ("", reason)."""
    raw = str(name or '').strip()
    if not raw:
        return '', 'thiếu name: tên app đang chạy.'
    # Match on the process image first, then on window titles.
    images = sorted({process['image'] for process in running})
    chosen = best_match(raw, images, threshold=0.8)[0] or _match_by_title(raw, running)
    if not chosen:
        return (
            '',
            f"không thấy app nào đang chạy khớp '{raw}'. Gọi naota_app_list để xem app đang chạy.",
        )
    if chosen.lower() in _PROTECTED:
        return '', f"'{chosen}' là tiến trình hệ thống hoặc chính Naota, tool không đóng."
    return chosen, ''


def _close(args: dict | None, ctx) -> str:
    request = args or {}
    force = bool(request.get('force'))
    image, why = resolve_close(str(request.get('name') or ''), _list_running())
    if not image:
        return f'{FAILED} {why}'
    reply = _kill(image, force)
    if reply.startswith(_ERR_PREFIX):
        return f'{FAILED} không đóng được {image} ({reply[len(_ERR_PREFIX) + 1 :]}).'
    # Both modes are read back: a polite close may sit on a "save changes?" dialog, and even a
    # forced kill can be refused (a process of another user, access denied).
    time.sleep(_CLOSE_SETTLE_S)
    survivors = [p for p in _list_running() if p['image'].lower() == image.lower()]
    if survivors and not force:
        return (
            f'{UNVERIFIED} Đã gửi lệnh đóng tới {image} nhưng nó vẫn đang chạy '
            f'({len(survivors)} cửa sổ), có thể đang hỏi lưu tài liệu. '
            'Người dùng muốn ép tắt thì gọi lại với force=true.'
        )
    if survivors:
        return f'{FAILED} đã ép tắt {image} nhưng nó vẫn đang chạy ({len(survivors)} tiến trình).'
    suffix = ' (ép tắt)' if force else ''
    return f'{DONE} Đã đóng {image}.{suffix}'


def _named_schema(**extra: str) -> dict:
    """A fresh object schema with a required string `name` plus any extra typed fields."""
    fields = {'name': {'type': 'string'}}
    fields.update({key: {'type': kind} for key, kind in extra.items()})
    return {'type': 'object', 'properties': fields, 'required': ['name']}


def _tool_specs() -> tuple[dict, ...]:
    listing = {
        'name': 'naota_app_list',
        'description': (
            'Liệt kê app đã cài và app đang chạy trên máy đang chạy Naota. '
            "Dùng khi người dùng hỏi 'đang mở app nào', 'máy có app gì', "
            'hoặc trước khi mở/đóng mà chưa chắc tên. filter: lọc theo chuỗi (tuỳ chọn).'
        ),
        'handler': _list,
        'min_mode': 'readonly',
        'schema': {'type': 'object', 'properties': {'filter': {'type': 'string'}}},
    }
    opening = {
        'name': 'naota_app_open',
        'description': (
            'MỞ một app / địa chỉ web / file trên máy đang chạy Naota, làm ngay không hỏi lại. '
            'name: tên app (khớp mờ, có bí danh: chrome, edge, word, excel, máy tính, '
            'notepad, vscode, zalo...), hoặc URL http(s), hoặc đường dẫn tuyệt đối trong '
            "thư mục người dùng / trong brain. Dùng khi người dùng nói 'mở Chrome', "
            "'bật Excel lên', 'mở trang youtube.com'. App đang chạy sẵn thì đưa cửa sổ lên "
            'trước, không mở bản thứ hai. ' + OUTCOME_RULE
        ),
        'handler': _open,
        'min_mode': 'safe',
        'schema': _named_schema(),
    }
    closing = {
        'name': 'naota_app_close',
        'description': (
            'ĐÓNG một app đang chạy trên máy đang chạy Naota, làm ngay không hỏi lại. '
            'name: tên app hoặc tiêu đề cửa sổ. Mặc định đóng lịch sự (app có tài liệu chưa '
            "lưu sẽ tự hỏi lưu); force=true chỉ khi người dùng nói 'ép tắt' / 'tắt hẳn'. "
            "Dùng khi người dùng nói 'tắt Chrome', 'đóng Excel'. " + OUTCOME_RULE
        ),
        'handler': _close,
        'min_mode': 'full',
        'schema': _named_schema(force='boolean'),
    }
    return listing, opening, closing


def register(ctx) -> None:
    for spec in _tool_specs():
        ctx.register_tool(check_fn=check_ready, **spec)
