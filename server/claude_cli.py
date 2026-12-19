"""Plumbing shared by the CLI engines.

- `claude_engine()` builds the Claude engine, which always runs through claude_sdk_engine (the old
  Popen-based ClaudeCLI is gone, see the agent-sdk plan).
- `CodexCLI` drives `codex exec` for a ChatGPT plan, with Popen plus a reader thread so it works on
  every Windows event loop.
- Claude Code sign-in helpers, binary discovery, and a registry that stops child processes by tag.
"""

from __future__ import annotations

import asyncio, contextlib, functools, json, os, re  # noqa: E401
import shutil, subprocess, sys, threading, time, traceback  # noqa: E401
from pathlib import Path
from typing import AsyncIterator

import child_env

# Imported for strip_provider_markers only; engine never imports this module back.
import engine
import localefmt

# Live child processes, so a turn can be stopped midway: process -> tag ("chat", "chat:<id>",
# "metrics", "workflow", "loop"...). Stopping by tag only touches the matching family.
_ACTIVE_PROCS: dict[subprocess.Popen, str] = {}
_PROC_LOCK: threading.Lock = threading.Lock()


def _fallback(on_error, catch=Exception):
    """Decorator: an exception of type `catch` raised by the call is answered by `on_error(exc)`."""

    def decorate(fn):
        @functools.wraps(fn)
        def guarded(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except catch as exc:  # noqa: BLE001 - turned into the caller's answer
                return on_error(exc)

        return guarded

    return decorate


def _error_reply(**fields):
    """For the actions the dashboard calls: an exception comes back as the reply `fields` plus
    'error' ('Type: message') rather than a 500."""
    return _fallback(lambda exc: {**fields, 'error': f'{type(exc).__name__}: {exc}'})


def _or_default(make, catch=Exception):
    """For lookups where a failure only means "nothing found": an exception of type `catch` returns
    a fresh `make()` (False, [], {} or None)."""
    return _fallback(lambda _exc: make(), catch)


# Words that mean the failure is about access, quota or the network, never a lost thread.
_NOT_A_LOST_THREAD = (
    'unauthorized',
    '401',
    '403',
    'log in',
    'login',
    'sign in',
    'usage limit',
    'rate limit',
    'quota',
    'network',
    'timed out',
    'connection',
)
_THREAD_WORDS = ('resume', 'session', 'thread', 'rollout')
_MISSING_WORDS = (
    'not found',
    'does not exist',
    'could not find',
    'failed to load',
    'failed to resume',
    'unable to resume',
    'invalid session',
    'no session',
    'resume failed',
    'no rollout',
    'no thread',
)


def _looks_like_codex_resume_error(message: object) -> bool:
    """True when Codex could not reopen a thread, so the caller may rebuild it from SQLite once.

    Codex 0.161 says `thread/resume failed: no rollout found for thread id ... (code -32600)` after a
    move to another machine or VPS that left the local rollout behind. That wording has neither "not
    found" nor "failed to resume", so old chats used to fail forever instead of rebuilding context.
    Sign-in, quota and network errors are excluded: a rebuilt turn would fail the same way."""
    text = (message or '').lower()

    def mentions(words: tuple) -> bool:
        return any(word in text for word in words)

    if mentions(_NOT_A_LOST_THREAD):
        return False
    return mentions(_THREAD_WORDS) and mentions(_MISSING_WORDS)


def _taskkill(pid: int) -> None:
    """Windows: kill a process together with its children (claude starts node children)."""
    command = ['taskkill', '/F', '/T', '/PID', str(pid)]
    subprocess.run(command, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


def _quiet(action, *args) -> bool:
    """Run `action(*args)`, swallowing any error. False when it raised."""
    with contextlib.suppress(Exception):
        action(*args)
        return True
    return False


def _stop_one(proc) -> None:
    if os.name == 'nt':
        _taskkill(proc.pid)
        return
    import signal

    # Every registrant starts its child with start_new_session, so the child leads its own group and
    # the whole group gets the signal (agy and codex tools must not outlive Stop). The check comes
    # first because a child sharing NAOSO's own group would take NAOSO down with it.
    if os.getpgid(proc.pid) == proc.pid:
        os.killpg(proc.pid, signal.SIGTERM)
    else:
        proc.terminate()


def cancel_all(tag: str | None = None) -> int:
    """Stop running engine processes: every one when `tag` is None, else the tag's family.

    A family match means 'chat' also stops 'chat:abc' (one session per connection or chat_id) while
    'chat:abc' stops only that session; same for 'telegram' and 'telegram:<chat_id>'. Both engines
    are covered: Popen children here and live Agent SDK sessions in claude_sdk_engine."""
    family = None if tag is None else str(tag)
    with _PROC_LOCK:
        chosen = [
            proc
            for proc, owner in _ACTIVE_PROCS.items()
            if family is None or owner == tag or str(owner).startswith(family + ':')
        ]
    for proc in chosen:
        if not _quiet(_stop_one, proc):
            _quiet(proc.terminate)
    stopped = len(chosen)
    with contextlib.suppress(Exception):
        import claude_sdk_engine

        stopped += claude_sdk_engine.cancel_all(tag)
    return stopped


def _kill_tree(p: subprocess.Popen, grace_s: float = 2.0) -> None:
    """Kill one claude/codex process AND all of its children, for the idle watchdog.

    A hung process (stuck on sign-in, flailing on a missing path) otherwise lives forever, eating
    RAM and CPU and stalling the single-process server. POSIX signals the process group, which needs
    start_new_session=True. TERM goes first and KILL only after `grace_s` seconds: a bare SIGKILL
    can land while the CLI is writing ~/.claude/.credentials.json (an OAuth refresh) and a half
    written file looks exactly like being signed out at random. This runs on the watchdog THREAD,
    so the wait never blocks the event loop."""
    if os.name == 'nt':
        _quiet(_taskkill, p.pid)
        return
    with contextlib.suppress(Exception):
        import signal

        group = None
        with contextlib.suppress(Exception):
            group = os.getpgid(p.pid)
        polite = (p.terminate,) if group is None else (os.killpg, group, signal.SIGTERM)
        _quiet(*polite)
        deadline = time.time() + max(0.0, grace_s)
        while p.poll() is None and time.time() < deadline:
            time.sleep(0.1)  # ten checks a second
        if p.poll() is None:
            hard = (p.kill,) if group is None else (os.killpg, group, signal.SIGKILL)
            _quiet(*hard) or _quiet(p.kill)


# Install folders that a BACKGROUND process often lacks on PATH. macOS is the worst: launchd,
# `nohup` from install.sh, or an app started from Finder all get `/usr/bin:/bin:/usr/sbin:/sbin`,
# so a Homebrew (/opt/homebrew/bin on Apple Silicon) or nvm install of `claude`/`codex` is "not
# found" while a Terminal runs it fine. Upstream that shows as an empty model list with no reason.
_THU_MUC_BIN_THEM = (
    '/opt/homebrew/bin',
    '/usr/local/bin',
    '/opt/homebrew/opt/node/bin',
    '~/.local/bin',
    '~/.npm-global/bin',
    '~/.bun/bin',
    '~/.volta/bin',
    '~/Library/pnpm',
    '~/.yarn/bin',
)

# Windows has the same problem and worse, since PATH lives in the registry where every installer
# writes. All three failures below were seen on fresh Windows installs:
#   1. A server started in the background (start-naota.vbs / NAOTA.bat) keeps the PATH it started
#      with, so a CLI installed later stays invisible even though a new terminal finds it.
#   2. `setx PATH ...` truncates at 1024 characters. One installer using setx on a long PATH cut
#      `%APPDATA%\npm` off for good, right after Antigravity CLI was installed, and NAOSO reported
#      Claude missing while it sat untouched on disk.
#   3. npm global, nvm-windows, volta, scoop, bun and pnpm each use their own folder.
# Hence these extra folders, plus a memory of where each binary was last seen (_nho_binary). The
# official installers really put agy.exe in %LOCALAPPDATA%\agy\bin and grok.exe in ~\.grok\bin
# (seen on a clean windows-latest runner) and only add them to the USER PATH in the registry, which
# a NAOSO started right after the install does not have yet.
_THU_MUC_BIN_WINDOWS = (
    r'%APPDATA%\npm',
    r'%LOCALAPPDATA%\npm',
    r'%ProgramFiles%\nodejs',
    r'%ProgramFiles(x86)%\nodejs',
    r'%USERPROFILE%\.local\bin',
    r'%LOCALAPPDATA%\Programs\antigravity',
    r'%LOCALAPPDATA%\Programs\grok',
    r'%LOCALAPPDATA%\agy\bin',
    r'%USERPROFILE%\.grok\bin',
    r'%LOCALAPPDATA%\Volta\bin',
    r'%USERPROFILE%\.bun\bin',
    r'%LOCALAPPDATA%\pnpm',
    r'%USERPROFILE%\scoop\shims',
    r'%ProgramData%\chocolatey\bin',
    r'%NVM_SYMLINK%',
    r'%NVM_HOME%',
)


_RX_BIEN_WIN = re.compile(r'%([^%]+)%')


def _thu_muc_bin_windows() -> list[str]:
    """The Windows install folders above with their variables filled in; missing ones are dropped.

    `%NAME%` is expanded here rather than with `os.path.expandvars`, which only understands that
    syntax when RUNNING on Windows (ntpath). Elsewhere it returns the text unchanged, so the
    Windows-only code would be the one part CI could not test. Expanding by hand behaves the same on
    every system."""
    found = []
    for template in _THU_MUC_BIN_WINDOWS:
        unset = []

        def fill(match):
            value = os.environ.get(match.group(1), '')
            if not value:
                unset.append(match.group(1))
            return value

        with contextlib.suppress(Exception):
            folder = _RX_BIEN_WIN.sub(fill, template)
            if unset or not folder:
                continue
            if os.sep != '\\':
                folder = folder.replace('\\', os.sep)
            if os.path.isdir(folder):
                found.append(folder)
    return found


def _duong_dan_tim_binary() -> str:  # os.pathsep-joined
    """The current PATH PLUS the usual install folders. The real PATH stays first, so the
    precedence a user set up is kept."""
    search = [os.environ.get('PATH', '')]
    on_windows = os.name == 'nt'
    if on_windows:
        search.extend(_thu_muc_bin_windows())
    for folder in _THU_MUC_BIN_THEM:
        with contextlib.suppress(Exception):
            search.append(str(Path(folder).expanduser()))
    with contextlib.suppress(Exception):
        # nvm keeps one bin folder per Node version; the newest (reverse name order) goes first.
        node_root = _home_dir() / '.nvm' / 'versions' / 'node'
        newest = sorted(node_root.glob('*/bin'), reverse=True)[:5]
        search.extend(str(folder) for folder in newest)
    if on_windows:
        with contextlib.suppress(Exception):
            # nvm-windows: one folder per Node version under %NVM_HOME%\vX.Y.Z.
            nvm_root = os.path.expandvars(r'%NVM_HOME%')
            if '%' not in nvm_root and os.path.isdir(nvm_root):
                newest = sorted(Path(nvm_root).glob('v*'), reverse=True)[:5]
                search.extend(str(folder) for folder in newest)
    return os.pathsep.join(entry for entry in search if entry)


# Remembered binary locations. This is the fence for failure 2 above: when PATH is truncated or
# overwritten the binary is still on disk, only nothing points at it any more, so the ABSOLUTE path
# is saved whenever it is found. Two rules on purpose: the memory is used only after PATH missed
# (never over what PATH points to), and the file must still exist (an uninstalled CLI has to be
# reported as missing, not kept as a dead path).
_BIN_NHO_FILE = 'bin_paths.json'
_BIN_NHO = {'data': None}


def _state_dir() -> Path:  # NAOTA_STATE_DIR or this folder
    """NAOSO's state folder, read from the environment so this module needs no config import."""
    configured = os.getenv('NAOTA_STATE_DIR', '').strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent


def _doc_bin_nho() -> dict[str, str]:
    if _BIN_NHO['data'] is None:
        loaded = {}
        with contextlib.suppress(Exception):  # unreadable memory = empty memory
            saved = _state_dir() / _BIN_NHO_FILE
            if saved.exists():
                loaded = json.loads(saved.read_text(encoding='utf-8'))
        _BIN_NHO['data'] = loaded
    memory = _BIN_NHO['data']
    return memory if isinstance(memory, dict) else {}


def _nho_binary(ten: str, duong_dan: str | Path) -> None:
    memory = _doc_bin_nho()
    if memory.get(ten) == duong_dan:
        return
    memory[ten] = duong_dan
    _BIN_NHO['data'] = memory
    # The memory is a convenience; failing to save it changes nothing else.
    with contextlib.suppress(Exception):
        folder = _state_dir()
        folder.mkdir(parents=True, exist_ok=True)
        text = json.dumps(memory, ensure_ascii=False, indent=2)
        (folder / _BIN_NHO_FILE).write_text(text, encoding='utf-8')


def _binary_da_nho(ten: str) -> str | None:
    remembered = str(_doc_bin_nho().get(ten) or '')
    usable = False
    with contextlib.suppress(Exception):
        usable = bool(remembered) and os.path.isfile(remembered)
    if usable:
        print(
            f"[tim_binary] PATH không còn '{ten}', dùng lại chỗ đã nhớ: {remembered}",
            file=sys.stderr,
        )
    return remembered if usable else None


def tim_binary(ten: str) -> str | None:
    """Like `shutil.which`, but also looks in the usual install folders and remembers each hit."""
    hit = shutil.which(ten) or shutil.which(ten, path=_duong_dan_tim_binary())
    if hit:
        _nho_binary(ten, hit)
        return hit
    return _binary_da_nho(ten)


@_or_default(lambda: None)
def _sdk_bundled_claude() -> str | None:
    import importlib.util

    origin = importlib.util.find_spec('claude_agent_sdk').origin
    bundled = Path(origin).parent / '_bundled' / 'claude.exe'
    return str(bundled) if bundled.is_file() else None


def _is_windows() -> bool:  # patched by tests
    return os.name == 'nt'


def is_batch_script(path: str | Path) -> bool:
    """Whether `path` is a .cmd or .bat (Windows runs those through cmd.exe; PATHEXT may hand
    one back as `.CMD`)."""
    return str(path or '').rstrip('. ').lower().endswith(('.cmd', '.bat'))


# A real Claude Code executable weighs tens of MB, while the npm package also ships a tiny
# placeholder `bin/claude.exe` that its postinstall replaces. Anything this small is not the CLI.
_NATIVE_EXE_MIN_BYTES = 1024 * 1024
_RX_SHIM_EXE = re.compile(r'%~?dp0%?[\\/]([^"\r\n%]*?claude[^"\\/\r\n%]*\.exe)', re.IGNORECASE)


@_or_default(bool)
def _big_enough(candidate: Path) -> bool:
    return candidate.is_file() and candidate.stat().st_size >= _NATIVE_EXE_MIN_BYTES


def native_claude_exe(cli: str | None) -> str | None:
    """On Windows, the native `claude.exe` to run in place of npm's `claude.cmd` shim; otherwise
    `cli` as given.

    claude-agent-sdk will not spawn a .cmd/.bat (cmd.exe parses the command line again, so arguments
    could inject commands, the "BatBadBut" class). NAOSO passed the SDK whatever PATH found, `npm
    install -g` puts `claude.cmd` there, and once the SDK updated itself every Claude turn on such a
    machine died with "Refusing to execute batch script" (owner, 2026-11-10). The executable is
    nearly always present already: newer npm packages ship it beside the shim and the native
    installer puts one in ~/.local/bin. With no executable found the shim comes back unchanged, so
    callers that spawn it directly keep working."""
    if not cli or not (_is_windows() and is_batch_script(cli)):
        return cli  # nothing to swap
    shim = Path(str(cli))
    options = []
    with contextlib.suppress(Exception):
        head = shim.read_text(encoding='utf-8', errors='ignore')[:8192]
        options.extend(
            shim.parent / hit.group(1).replace('\\', '/') for hit in _RX_SHIM_EXE.finditer(head)
        )
    scope = shim.parent / 'node_modules' / '@anthropic-ai'
    options.append(scope / 'claude-code' / 'bin' / 'claude.exe')
    options.extend(scope / f'claude-code-win32-{arch}' / 'claude.exe' for arch in ('x64', 'arm64'))
    options.append(shim.parent / 'claude.exe')
    options.append(_home_dir() / '.local' / 'bin' / 'claude.exe')
    for search in (None, _duong_dan_tim_binary()):
        located = None
        with contextlib.suppress(Exception):
            located = shutil.which('claude.exe', path=search)
        # PATHEXT can answer "claude.exe.cmd", which is no better than the shim.
        if located and located.lower().endswith('.exe'):
            options.append(Path(located))
    chosen = next((option for option in options if _big_enough(option)), None)
    return str(chosen) if chosen is not None else cli


def claude_cli_for_sdk() -> str | None:
    """The `cli_path` for claude-agent-sdk, or '' to let the SDK use its own bundled binary.

    Never a .cmd/.bat on Windows (the SDK refuses those, and its Windows wheel bundles a working
    claude.exe), and never the SDK's own `_bundled` binary (see claude_sdk_engine)."""
    picked = (os.environ.get('NAOTA_CLAUDE_CLI') or '').strip() or (tim_binary('claude') or '')
    if not picked or '_bundled' in picked.replace('\\', '/'):
        return ''
    picked = native_claude_exe(picked) or ''
    refused = _is_windows() and is_batch_script(picked)
    return '' if refused else picked


# The value NAOSO itself put in NAOTA_CLAUDE_CLI; a value the user set is never recorded here.
_SDK_CLI_ENV = {'set': ''}


def use_native_claude_for_sdk() -> None:  # idempotent
    """Windows: point NAOTA_CLAUDE_CLI at a native claude.exe when PATH finds npm's shim.

    Why an environment variable: claude_sdk_engine.py and `tim_binary` are both pinned (the native
    qualification evidence hashes the first, improvement_trial_selection the second), and the one
    input both read before PATH is NAOTA_CLAUDE_CLI, so setting it keeps the chat engine and the
    trial resolver on one executable. When only the shim exists it is set to the SDK's bundled
    claude.exe: the engine drops a "_bundled" path and the SDK takes that file. A user's own value
    is respected unless it names a batch script the SDK would refuse."""
    if not _is_windows():
        return
    current = (os.environ.get('NAOTA_CLAUDE_CLI') or '').strip()
    mine = _SDK_CLI_ENV['set']
    user_owned = bool(current) and current != mine
    base = current if user_owned else (tim_binary('claude') or '')
    if not is_batch_script(base):
        if current and not user_owned:
            # PATH now finds a real executable, so NAOSO's override steps aside.
            os.environ.pop('NAOTA_CLAUDE_CLI', None)
            _SDK_CLI_ENV['set'] = ''
        return
    native = native_claude_exe(base) or ''
    target = native if native and not is_batch_script(native) else (_sdk_bundled_claude() or '')
    if not target or target == current:
        return
    os.environ['NAOTA_CLAUDE_CLI'] = target
    _SDK_CLI_ENV['set'] = target
    print(
        f'[claude] the SDK refuses batch scripts, using {target} instead of {base}', file=sys.stderr
    )


def find_claude_cli() -> str | None:
    """Locate the claude CLI. On Windows a native claude.exe wins over npm's claude.cmd shim."""
    return native_claude_exe(_find_claude_cli_raw())


def _first_existing(paths) -> Path | None:
    for path in paths:
        with contextlib.suppress(Exception):
            if path.exists():
                return path
    return None


def _find_claude_cli_raw() -> str | None:
    """Locate the claude CLI. NAOTA_CLAUDE_BIN is the way out for a machine with an odd install.

    The override matches `grok` (NAOTA_GROK_BIN), `agy` (NAOTA_AGY_BIN) and `codex`
    (NAOTA_CODEX_BIN). Before it existed, the most important CLI was the only one without a manual
    pointer, and an odd install location left nothing to do but edit PATH."""
    override = (os.environ.get('NAOTA_CLAUDE_BIN') or '').strip()
    if override and _first_existing([Path(override)]):
        return override
    on_path = tim_binary('claude')
    if on_path:
        return on_path
    if os.name == 'nt':
        # npm global sits in APPDATA or LOCALAPPDATA depending on how Node was installed, and
        # nvm-windows gives each Node its own folder. Listed outright because this is the most
        # common case on a fresh Windows install.
        local_bin = Path(os.environ.get('USERPROFILE', '')) / '.local' / 'bin'
        spots = [local_bin / 'claude.exe', local_bin / 'claude.EXE']
        for root in (os.environ.get('APPDATA', ''), os.environ.get('LOCALAPPDATA', '')):
            if root:
                spots.extend(Path(root) / 'npm' / name for name in ('claude.cmd', 'claude.exe'))
        for folder in _thu_muc_bin_windows():
            spots.extend(Path(folder) / name for name in ('claude.cmd', 'claude.exe'))
        hit = _first_existing(spots)
        if hit is not None:
            _nho_binary('claude', str(hit))
            return str(hit)
    unix_spots = ('/usr/local/bin/claude', '~/.local/bin/claude', '~/.npm-global/bin/claude')
    for spot in unix_spots:
        expanded = Path(spot).expanduser()
        if expanded.exists():
            return str(expanded)
    return _binary_da_nho('claude') or packaged_app_claude()


_PACKAGED_WARNED = {'path': ''}
_PACKAGED_GLOB = '*/LocalCache/Roaming/npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe'


def packaged_app_claude() -> str | None:
    """Windows: a Claude Code that npm installed from inside a packaged (MSIX) app such as Claude
    Desktop.

    Windows redirects %APPDATA% for every process a packaged app starts, so `npm install -g` from a
    terminal inside that app writes to %LOCALAPPDATA%\\Packages\\<app>\\LocalCache\\Roaming\\npm
    instead of %APPDATA%\\npm. Only processes inside the app see that copy: NAOSO started inside it
    works, the same NAOSO restarted by the watchdog (Task Scheduler) reports Claude Code missing,
    and reinstalling from the app repeats it. The file is an ordinary executable any process of the
    user may run, so it is the last place looked. `claude update` run through it reinstalls into the
    real %APPDATA%\\npm, which then wins."""
    if not _is_windows():
        return None
    local = (os.environ.get('LOCALAPPDATA') or '').strip()
    installs = []
    with contextlib.suppress(Exception):
        installs = sorted(Path(local, 'Packages').glob(_PACKAGED_GLOB)) if local else []
    usable = next((exe for exe in installs if _big_enough(exe)), None)
    if usable is None:
        return usable
    if _PACKAGED_WARNED['path'] != str(usable):
        _PACKAGED_WARNED['path'] = str(usable)
        print(
            f"[claude] Claude Code is only in an app's private AppData ({usable}): it was "
            'installed from inside a packaged app such as Claude Desktop. Using it; install it '
            'from a normal PowerShell to fix this for good.',
            file=sys.stderr,
        )
    return str(usable)


# What to say when a CLI is missing. Three things, since leaving any out strands the user: the
# install command, that NAOSO MUST BE RESTARTED after installing (the running process keeps its old
# PATH; everyone trips on this once and thinks the install failed), and the way out for odd
# install locations.
_LENH_CAI_CLI = {
    'claude': ('npm install -g @anthropic-ai/claude-code', 'NAOTA_CLAUDE_BIN'),
    'codex': ('npm install -g @openai/codex', 'NAOTA_CODEX_BIN'),
    'agy': (
        'irm https://antigravity.google/cli/install.ps1 | iex  (Windows) hoặc '
        'curl -fsSL https://antigravity.google/cli/install.sh | bash',
        'NAOTA_AGY_BIN',
    ),
    'grok': (
        'irm https://x.ai/cli/install.ps1 | iex  (Windows) hoặc '
        'curl -fsSL https://x.ai/cli/install.sh | bash',
        'NAOTA_GROK_BIN',
    ),
}


def cau_thieu_cli(ten: str, nhan: str = '') -> str:
    """The missing-CLI message, complete enough for the user to carry on alone."""
    command, override = _LENH_CAI_CLI.get(ten, ('', ''))
    label = nhan or ten
    vi = [f'{label} CLI chưa cài']
    en = [f'{label} CLI is not installed']
    if command:
        vi.append(f'Cài: {command}')
        en.append('Install: ' + command.replace('  (Windows) hoặc ', '  (Windows) or '))
    vi.append(
        'Cài rồi vẫn thấy dòng này thì KHỞI ĐỘNG LẠI NAOSO: tiến trình đang chạy giữ '
        'PATH của lúc nó bật nên không thấy binary vừa cài'
    )
    en.append(
        'Still seeing this after installing? RESTART NAOSO: the running process keeps the '
        'PATH from when it started, so it cannot see the newly installed binary'
    )
    if os.name == 'nt':
        vi.append(
            'Windows: một số installer ghi PATH bằng `setx` và cắt PATH ở 1024 ký tự, '
            'làm biến mất thư mục npm - lúc đó chỉ thẳng đường dẫn bằng biến môi trường '
            f'{override}'
        )
        en.append(
            'Windows: some installers write PATH with `setx`, which cuts PATH at 1024 characters '
            'and drops the npm folder - in that case point to the binary with the environment '
            f'variable {override}'
        )
        # A CLI installed from a terminal inside a packaged app (Claude Desktop) lands in that
        # app's private AppData, out of sight for a NAOSO outside the app (packaged_app_claude).
        vi.append(
            'Cài từ cửa sổ dòng lệnh BÊN TRONG một app (ví dụ Claude Desktop) thì Windows cất CLI '
            'vào vùng riêng của app đó, NAOSO chạy ngoài app không thấy: hãy cài lại từ PowerShell '
            'mở bằng menu Start'
        )
        en.append(
            'Installed from a terminal INSIDE an app (for example Claude Desktop)? Windows keeps '
            "the CLI in that app's private folder, which NAOSO outside the app cannot see: install "
            'it again from a PowerShell opened from the Start menu'
        )
    return localefmt.chu('. '.join(vi) + '.', '. '.join(en) + '.')


# ---- The model list of a Claude Code plan, read from the `claude` binary itself ----
# Why: the `anthropic-cli` provider runs on Claude Code's own sign-in, and NAOSO may NOT read that
# token (Anthropic forbids it, see claude_auth.py), which left `anthropic_api_key` as the only model
# source. Most users are on a subscription without a key, so the picker fell back to a few aliases
# hard-coded in config.py; and once `settings.json` remembered an old list, THAT list hid every new
# default, so even upgrading NAOSO showed no new model (seen: Fable 5.1 missing after an update).
# This source touches nothing of the user's: the `claude` binary embeds its own model catalog (`claude
# --model nonsense` answers "isn't described by this version's model catalog"), so reading the file
# tells which models the installed CLI understands. Updating Claude Code refreshes the list with no
# NAOSO change, and no credential is read. It is a HEURISTIC over CLI internals, so it fails soft:
# nothing readable means None and the caller keeps its default catalog.
_RX_MODEL_ID = re.compile(rb'"(claude-[a-z]+-[0-9][0-9a-z-]{0,24})"')
_MAX_QUET_MB = 600  # the Claude Code binary is about 215MB; anything past this is not it
_MODELS_CACHE = {'sig': None, 'ids': None}


def tach_phien_ban(mid: str) -> tuple:
    """`claude-opus-4-5-20251101` -> ('opus', (4, 5), 1); None when it is not a model id.

    The third value flags a dated id. Splitting the date off is required: left in,
    `claude-opus-4-20250514` would read as version 4.20250514, newer than `claude-opus-4-8`, and the
    picker would put last year's snapshot on top.

    This is also the one place that tells real models from look-alikes, since the binary contains
    `claude-code-20250219` (a client name) and `claude-desktop-3p`. Rule: after `claude-` comes an
    all-letter FAMILY name, then a version number of at most 2 digits (an 8-digit date never is)."""
    pieces = (mid or '').split('-')
    shaped = len(pieces) >= 3 and pieces[0] == 'claude' and pieces[1].isalpha()
    tail = pieces[2:] if shaped else []
    if not tail or len(tail[0]) > 2 or not all(piece.isdigit() for piece in tail):
        return None  # not a model id
    numbers = [int(piece) for piece in tail]
    dated = int(numbers[-1] > 9999)
    if dated:
        numbers.pop()
    return pieces[1], tuple(numbers), dated


def bac_phien_ban(ver: str) -> tuple[int, ...]:
    """A version -> a sort key that puts the NEWEST first, padded to two levels.

    The padding matters: `claude-opus-4` is (4,) and `claude-opus-4-8` is (4, 8), and compared raw
    the shorter tuple wins, putting a bare 4 above 4.8. Padding with zeros before negating gives the
    expected order 5.1 > 5 > 4.8 > 4."""
    padded = (list(ver[:2]) + [0, 0])[:2]
    return tuple(-level for level in padded)


def _doc_id_model(path: Path) -> list[str]:
    """Every model id embedded in a file, read in blocks so 200MB never sits in RAM at once."""
    found = {}
    carry = b''
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(1 << 22), b''):
            window = carry + block
            for hit in _RX_MODEL_ID.finditer(window):
                found.setdefault(hit.group(1).decode('ascii', 'ignore'), None)
            # An id cut across a block boundary is caught on the next pass.
            carry = window[-64:]
    return list(found)


_NPM_BUNDLES = (
    'node_modules/@anthropic-ai/claude-code/cli.js',
    '../lib/node_modules/@anthropic-ai/claude-code/cli.js',
    '../node_modules/@anthropic-ai/claude-code/cli.js',
)


def _file_co_danh_muc() -> Path | None:
    """The file holding the model catalog: the native binary, or `cli.js` for an npm install.

    On Windows the npm install is a few-hundred-byte .cmd pointing at cli.js, so scanning it finds
    nothing and the real bundle has to be followed."""
    exe = find_claude_cli()
    target = None
    with contextlib.suppress(Exception):
        target = Path(os.path.realpath(exe)) if exe else None
    if target is None:
        return target
    try:
        big = target.is_file() and target.stat().st_size > _NATIVE_EXE_MIN_BYTES
    except OSError:  # the file vanished between the lookup and now
        return None
    if big:
        return target
    for relative in _NPM_BUNDLES:
        with contextlib.suppress(OSError):
            bundle = (target.parent / relative).resolve()
            if bundle.is_file():
                return bundle
    return target if target.is_file() else None


def _claude_config_dir() -> Path:  # CLAUDE_CONFIG_DIR or ~/.claude
    return Path(os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude'))


@_or_default(list, OSError)
def _catalog_cache_files() -> list[Path]:
    """The JSON files of Claude Code's model-catalog cache, `<config dir>/cache/model-catalog/`.

    Claude Code downloads the model list from Anthropic and keeps it here, so a model released after
    the installed binary was built shows up here first. The files hold model names only, no
    credential, so reading them stays within the rule in the section header."""
    folder = _claude_config_dir() / 'cache' / 'model-catalog'
    return sorted(entry for entry in folder.glob('*.json') if entry.is_file())


def _catalog_cache_ids(files: list[Path]) -> list[str]:
    """Model ids listed in the catalog cache files; a file that fails to parse is skipped."""
    ids = []
    for cache in files or []:
        entries = []
        # A broken cache file must not hide the binary's list.
        with contextlib.suppress(Exception):
            parsed = json.loads(cache.read_text(encoding='utf-8'))
            config = (parsed.get('catalog') or {}).get('config') or {}
            entries = config.get('models') or []
        for entry in entries:
            model_id = str((entry or {}).get('id') or '') if isinstance(entry, dict) else ''
            if model_id and model_id not in ids and tach_phien_ban(model_id):
                ids.append(model_id)
    return ids


_FAMILY_TIERS = ('fable', 'mythos', 'opus', 'sonnet', 'haiku')


def sort_models(ids: list[str]) -> list[str]:
    """Full model ids -> family aliases first, then the ids NEWEST first. Non-ids are dropped.

    Families go by tier, strongest first; within a family the newer version leads, and the undated
    id sits above the dated one (`claude-haiku-4-5` before `claude-haiku-4-5-20251001`) because that
    is the name people type. Aliases in the input are ignored and rebuilt from the ids, so the result
    holds no duplicates."""
    parsed = {}
    for model_id in ids or []:
        version = tach_phien_ban(model_id)
        if version and model_id not in parsed:
            parsed[model_id] = version
    if not parsed:
        return []  # nothing that looks like a model id
    newest = {}
    for family, version, _dated in parsed.values():
        newest[family] = max(newest.get(family, ()), version)

    # Known families go by tier, strongest first: by version alone Haiku 5.5 would sit above Fable
    # 5.2. A family this code has never heard of comes after them, newest first, so a new line shows
    # up without a code change.
    def order(model_id: str) -> tuple:
        family, version, dated = parsed[model_id]
        tier = _FAMILY_TIERS.index(family) if family in _FAMILY_TIERS else len(_FAMILY_TIERS)
        return tier, bac_phien_ban(newest[family]), family, bac_phien_ban(version), dated, model_id

    ordered = sorted(parsed, key=order)
    families = list(dict.fromkeys(parsed[model_id][0] for model_id in ordered))
    return families + ordered


def merge_models(live: list[str], shipped: list[str]) -> list[str]:
    """The catalog read from the installed `claude` binary, plus the models this NAOSO release
    ships with.

    Owner report 2026-11-10: Fable 5.2 was out and NAOSO did not list it, because the binary's
    catalog was the ONLY list shown and a machine whose Claude Code had not updated yet (Docker waits
    for a new image, the daily updater can fail) never saw a model the NAOSO release already knew.
    The union lets either side bring a new model."""
    return sort_models([*(live or []), *(shipped or [])])


def _catalog_signature(binary: Path | None, cache_files: list):
    """(binary or None, signature tuple). The binary is dropped when it is too big to be Claude Code.
    Raises OSError when a file cannot be examined."""
    parts = []
    if binary is not None:
        info = binary.stat()
        fits = info.st_size <= _MAX_QUET_MB * (1 << 20)
        binary = binary if fits else None
        if fits:
            parts.append((str(binary), info.st_size, info.st_mtime_ns))
    for cache in cache_files:
        info = cache.stat()
        parts.append((str(cache), info.st_size, info.st_mtime_ns))
    return binary, tuple(parts)


def list_models() -> list | None:
    """Models of the Claude Code plan: aliases first, then full ids NEWEST first.

    None means nothing readable (no CLI, an unknown file, or a CLI with no embedded catalog), and the
    caller keeps the catalog it has. The result is cached by (path, size, mtime), so updating Claude
    Code triggers a rescan on the next call while normal calls never touch the disk."""
    binary = _file_co_danh_muc()
    cache_files = _catalog_cache_files()
    signature = ()
    if binary or cache_files:
        with contextlib.suppress(OSError):
            binary, signature = _catalog_signature(binary, cache_files)
    if not signature:
        return None  # nothing readable: the caller keeps its catalog
    if _MODELS_CACHE['sig'] == signature:
        cached = _MODELS_CACHE['ids']
        return list(cached) if cached else None
    raw_ids = []
    with contextlib.suppress(Exception):
        raw_ids = _doc_id_model(binary) if binary else []
    # Models Anthropic ships after the installed CLI was built (Fable 5.2, 2026-11) are not in the
    # binary: Claude Code fetches them into its model-catalog cache, so that list is merged in.
    raw_ids += [model_id for model_id in _catalog_cache_ids(cache_files) if model_id not in raw_ids]
    result = sort_models(raw_ids)[:40]
    _MODELS_CACHE.update(sig=signature, ids=list(result) if result else None)
    return result or None


# ---- Which flags the local `claude` has: probed once, then remembered ----
# Same lesson as `antigravity_cli.co_co`: passing a flag the installed CLI lacks makes it exit at once
# with "unknown option", killing the WHOLE chat turn over one optional setting. Users run Claude
# Code versions of every age, so every new flag goes through this check first.
_CO_CACHE = {'sig': None, 'help': ''}


def _help_text() -> str:  # cached per binary build
    """`claude --help`, cached by (path, size, mtime) so updating the CLI probes again."""
    exe = find_claude_cli()
    if not exe:
        return ''
    signature = (exe, 0, 0)
    with contextlib.suppress(OSError):
        info = Path(exe).stat()
        signature = (exe, info.st_size, info.st_mtime_ns)
    if _CO_CACHE['sig'] == signature:
        return _CO_CACHE['help']
    text = ''
    with contextlib.suppress(Exception):
        done = subprocess.run(
            [exe, '--help'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=20,
            creationflags=_no_window(),
            stdin=subprocess.DEVNULL,
        )
        text = (done.stdout or '') + (done.stderr or '')
    _CO_CACHE.update(sig=signature, help=text)
    return text


def co_co(co: str) -> bool:  # is this flag in `claude --help`
    """Whether the local `claude` knows this flag. A failed probe says False (safer not to pass it)."""
    return _help_text().find(co) >= 0


# ---- Claude Code sign-in (the Anthropic login the CLI engine runs on) ----
def _no_window() -> int:
    return subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0


# ---- An EMPTY MCP file for the learning fork (fully isolated) ----
# Claude Code's `--strict-mcp-config` only takes effect together with an --mcp-config file, and the
# fork must run with zero MCP servers, so a `{"mcpServers":{}}` file is written and passed strictly.
# `_empty_mcp_file()` returns a path that is guaranteed to exist and be non-empty. The caller must
# check it before spawning: None means REFUSE to spawn (fail closed), so the fork never inherits the
# machine's MCP servers.
import tempfile as _tempfile  # noqa: E402


@_or_default(lambda: None)
def _empty_mcp_file() -> str | None:
    marker = Path(_tempfile.gettempdir()) / 'naota-empty-mcp.json'
    if not marker.exists() or marker.stat().st_size <= 0:
        marker.write_text('{"mcpServers":{}}', encoding='utf-8')
    return str(marker) if marker.stat().st_size > 0 else None


# The last USABLE answer about the Claude sign-in, kept in RAM.
# Why: every visit to the Models page spawns a Node process (`claude auth status`), about a second on
# an idle machine. Switching Main Model to Antigravity redraws the page while `agy models` and
# /provider/models spawn their own children, and on a small VPS this call ran 25 seconds and raised
# TimeoutExpired. That used to return `connected: False`, drawn exactly like "not signed in" with a
# sign-in button, so users thought switching models had signed them out.
_AUTH_CACHE = {'ts': 0.0, 'val': None}
_AUTH_TTL = 90.0  # seconds a good answer is reused
# When the last FAILED check happened, and how long to wait before asking again.
# Why: the `except` branch below returns the cached answer but does NOT move `_AUTH_CACHE['ts']`, so
# a broken or hung `claude` made EVERY call spawn Node and wait the full 25 seconds, forever. The
# Models page calls this on every visit, so a machine with a broken claude had a Models page stuck
# for good. `antigravity_cli` hit and fixed the same hole (see _HELP_TTL_LOI there).
_AUTH_LOI = {'ts': 0.0}
_AUTH_TTL_LOI = 30.0  # seconds to rest after a failed check


def _ten_goi_dong(goi: str, email: str = '', folder=None, chi_ten_that: bool = False) -> str:
    """Name a Claude plan the way Anthropic names it now, never from a table NAOSO keeps.

    `claude auth status` only gives a CODE ("max" covers both Max and the Ultra rename of
    2026-10-30). The CLI also keeps the profile's `plan_display_name` in `.claude.json`, which wins;
    without it naota-store's plan-name catalog, then the code tidied ("max" -> "Max").
    `chi_ten_that`: answer '' instead of the tidied code, so a caller can tell a vendor's name from a
    guess."""
    if not goi:
        return ''
    with contextlib.suppress(Exception):  # no catalog: the tidied code below
        import plan_limits

        vendor_name = plan_limits.ten_goi_claude(folder, email)
        if vendor_name or chi_ten_that:
            return vendor_name or ''
        return plan_limits.ten_goi(goi, 'claude')
    return '' if chi_ten_that else goi


def _auth_status_json(r: subprocess.CompletedProcess) -> dict[str, object]:
    """The JSON that `claude auth status --json` printed. Raises when there is none, so the caller
    reports "unknown" and never "signed out": a Claude Code older than 2.1.41 has no `auth` command and
    prints only an error, which the card used to read as signed out forever, whatever the owner did."""
    printed = (getattr(r, 'stdout', '') or '').strip()
    start = printed.find('{')
    if start < 0:
        both = (getattr(r, 'stderr', '') or '') + ' ' + printed
        said = ' '.join(both.split())[:200]
        reason = localefmt.chu(
            'Claude Code không trả lời lệnh kiểm tra đăng nhập (có thể là bản cũ)',
            'Claude Code did not answer the sign-in check (it may be an old version)',
        )
        raise ValueError(reason + (f': {said}' if said else ''))
    parsed = json.loads(printed[start:])
    if not isinstance(parsed, dict):
        raise ValueError('claude auth status: not a JSON object')
    return parsed


def _stale_copy(cached: dict, **extra) -> dict:
    copy = dict(cached, stale=True)
    copy.update(extra)
    return copy


def _failure(error: str) -> dict:
    return {'connected': False, 'unknown': True, 'error': error}


@_or_default(dict)
def _signin_env() -> dict:
    """The credentials turns run with (claude_auth.env_cho_cli). With a long-lived token saved, the
    CLI reports "oauth_token" and counts as signed in whatever its own login file says."""
    import claude_auth

    return claude_auth.env_cho_cli()


def auth_status(bo_qua_cache: bool = False) -> dict[str, object]:
    """Claude Code sign-in state: {connected, email, plan, org}.

    Two DIFFERENT things the old version mixed up, now told apart by `unknown`:

    - `connected: False` means the CLI itself says it is not signed in; a sign-in button is right.
    - `unknown: True` means the question could not be asked (timeout, CLI error, broken JSON).
      Nothing is known, so never claim "not signed in": that would be invented, and the user would
      go and sign in again to an account that was never lost.

    A failed check after an earlier good one returns the cached answer with `stale: True`: a state a
    few seconds old is far closer to the truth than a guess."""
    exe = find_claude_cli()
    if not exe:
        # `cli_missing` lets the Models card show one install step instead of a sign-in button that
        # can only fail; `error` stays for callers that print it.
        return {'connected': False, 'cli_missing': True, 'error': cau_thieu_cli('claude', 'Claude')}
    now = time.time()
    cached = _AUTH_CACHE['val']
    if not bo_qua_cache:
        if cached and now - _AUTH_CACHE['ts'] < _AUTH_TTL:
            return dict(cached)
        # A check failed moments ago: do NOT spawn again. Without this gate a hung `claude` turns
        # every Models page visit into a 25-second wait.
        if now - _AUTH_LOI['ts'] < _AUTH_TTL_LOI:
            if cached:
                return _stale_copy(cached)
            return _failure(
                localefmt.chu(
                    'vừa hỏi hỏng, tạm nghỉ vài giây rồi thử lại',
                    'the last check failed, wait a few seconds and try again',
                )
            )
    try:
        extra_env = _signin_env()
        # 8 seconds while DRAWING the page, 25 for the "Check again" button (bo_qua_cache=True): a
        # user who pressed the button is willing to wait, one who only opened the page is not and
        # cannot know what they are waiting for.
        done = subprocess.run(
            [exe, 'auth', 'status', '--json'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=25 if bo_qua_cache else 8,
            creationflags=_no_window(),
            env={**os.environ, **extra_env} if extra_env else None,
        )
        info = _auth_status_json(done)
        goi = info.get('subscriptionType', '') or ''
        method = str(info.get('authMethod', '') or '')
        email = info.get('email', '')
        state = {'connected': bool(info.get('loggedIn')), 'email': email}
        # A long-lived token makes the CLI say "oauth_token": that is how it signed in, not a plan.
        state['plan'] = _ten_goi_dong(goi, email) or ('' if method == 'oauth_token' else method)
        state['org'] = info.get('orgName', '')
        state['auth_method'] = method
        # The plan CODE alone (pro, max...), never the auth method: the usage ring names the plan.
        state['goi'] = goi
        # The plan as Anthropic names it today ("Ultra"), from the CLI's own copy of the profile.
        state['goi_ten'] = _ten_goi_dong(goi, email, chi_ten_that=True)
        if (cached or {}).get('connected') and not state['connected']:
            # Signed in before, signed out now: log it WITH THE TIME, so the next "I get signed out
            # now and then" report can be matched to what happened around it.
            moment = time.strftime('%Y-%m-%d %H:%M:%S')
            print(
                f'[claude auth] CLI báo ĐÃ ĐĂNG XUẤT (trước đó đang đăng nhập) lúc {moment}',
                file=sys.stderr,
            )
        _AUTH_CACHE.update(ts=now, val=dict(state))
        return state
    except Exception as exc:
        _AUTH_LOI['ts'] = now  # close the gate so the next call does not wait all over again
        error = f'{type(exc).__name__}: {exc}'
        cached = _AUTH_CACHE['val']
        return _stale_copy(cached, error=error) if cached else _failure(error)


def auth_status_folder(folder: str | Path) -> dict[str, object]:
    """Sign-in state of an extra Claude account (its own CLAUDE_CONFIG_DIR). Not cached: it is asked
    only while that account signs in, and by the Models page through plan_accounts (which reads the
    folder first)."""
    exe = find_claude_cli()
    if not exe or not folder:
        return {'connected': False}
    child = dict(os.environ, CLAUDE_CONFIG_DIR=str(folder))
    # Ask with the account's own long-lived token, never account 1's from the server environment.
    child.pop('CLAUDE_CODE_OAUTH_TOKEN', None)
    token = ''
    with contextlib.suppress(Exception):
        import plan_accounts

        token = plan_accounts.claude_token(folder)
    if token:
        child['CLAUDE_CODE_OAUTH_TOKEN'] = token
    command = [exe, 'auth', 'status', '--json']
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=15,
            creationflags=_no_window(),
            env=child,
        )
        info = _auth_status_json(done)
        email = info.get('email', '')
        plan = _ten_goi_dong(info.get('subscriptionType', '') or '', email, folder=folder)
        return {'connected': bool(info.get('loggedIn')), 'email': email, 'plan': plan}
    except Exception as exc:  # noqa: BLE001
        return _failure(f'{type(exc).__name__}: {exc}')


def auth_quen_cache() -> None:
    """Forget the cached answer, after a sign-in or sign-out, so the card shows the new state now.

    The failure mark goes too: with the rest-after-error gate still open, a fresh sign-in would keep
    showing the old state for 30 more seconds, exactly while the user watches whether it worked."""
    _AUTH_CACHE.update(ts=0.0, val=None)
    _AUTH_LOI['ts'] = 0.0


# How long the CLI's last word on account 1's sign-in counts for routing. The health round asks again
# when it matters (main._claude_word_worth_asking); a Claude Code that stood aside stays not signed in
# past this age.
SIGNIN_WORD_MAX_AGE = 1800.0  # half an hour


def last_signed_in(now: float = None, max_age: float = SIGNIN_WORD_MAX_AGE) -> bool | None:
    """Account 1's sign-in as the CLI itself last reported it (`claude auth status`), or None when
    nobody asked yet, the answer is older than `max_age`, or the CLI could not be asked.

    Only the CLI's own word counts, never a guess from the login file: Claude Code also signs in with
    an API key kept in its own config, an `apiKeyHelper`, or Bedrock and Vertex variables, and routing
    must never take a working Claude Code for a signed-out one. Signing in or out on the Models page
    clears the word (`auth_quen_cache`)."""
    answer = _AUTH_CACHE.get('val')
    if not isinstance(answer, dict) or answer.get('unknown'):
        return None
    moment = time.time() if now is None else now
    age = moment - float(_AUTH_CACHE.get('ts') or 0.0)
    return None if age > max_age else bool(answer.get('connected'))


# ---- Credentials guard: against "signed out out of nowhere" ----
# The Claude CLI manages its token in ~/.claude/.credentials.json and rewrites the file on every
# OAuth refresh. NAOSO runs several claude processes at once and its watchdog kills hung ones; a kill
# landing mid-write leaves a truncated file, the next turn cannot read it and counts as signed out.
# Codex never suffers this, because NAOSO keeps the ChatGPT token and writes it atomically. The guard
# backs up a healthy file, and restores (loudly) a BROKEN or MISSING one when a backup exists. A
# DELIBERATE sign-out (a healthy file with no token, or Disconnect in the UI) deletes the backup, so
# a session the user just ended is never brought back.
def _cred_path() -> Path:  # the CLI login file
    return _home_dir() / '.claude' / '.credentials.json'


def _cred_bak_path() -> Path:  # the guard's spare copy
    return _cred_path().with_name('.credentials.json.naota-bak')


@_or_default(bool)
def _cred_co_token(raw: str | None) -> bool:
    oauth = (json.loads(raw) or {}).get('claudeAiOauth') or {}
    return bool(oauth.get('accessToken') or oauth.get('refreshToken'))


def _atomic_private_write(target: Path, text: str) -> None:
    """Write through a temp file and swap it in, with 0600 like the CLI's own file."""
    staging = target.with_name(target.name + '.tmp')
    staging.write_text(text, encoding='utf-8')
    with contextlib.suppress(Exception):
        os.chmod(staging, 0o600)
    os.replace(staging, target)


@_or_default(bool)
def _parses(raw: str) -> bool:
    json.loads(raw)
    return True


def _guard_healthy(raw: str, backup: Path) -> str:
    """A readable credentials file: back up a file with a token, drop the backup otherwise."""
    if _cred_co_token(raw):
        # Back up only when it changed, atomically.
        with contextlib.suppress(Exception):
            if not backup.exists() or backup.read_text(encoding='utf-8') != raw:
                _atomic_private_write(backup, raw)
                return 'backup'
        return ''
    # Healthy JSON with NO token: the CLI signed out properly, so the backup goes.
    with contextlib.suppress(Exception):
        backup.unlink(missing_ok=True)
    return 'logout'


def giu_credentials() -> str:  # a short status word
    """One guard round. Returns what it did: backup | restore | logout | hong | '' (nothing)."""
    current, backup = _cred_path(), _cred_bak_path()
    try:
        try:
            raw = current.read_text(encoding='utf-8')
        except FileNotFoundError:
            raw = None
        except Exception:
            return ''  # an odd read error (permissions...): draw no conclusion, touch nothing
        if raw is not None and _parses(raw):
            return _guard_healthy(raw, backup)
        # The file is MISSING or its JSON is BROKEN: restore from a healthy backup if there is one.
        # macOS (token in the Keychain, the file never exists) is safe by construction: with no
        # healthy file a backup was never made, so this branch never runs there.
        try:
            saved = backup.read_text(encoding='utf-8')
        except Exception:
            if raw is None:
                return ''
            print(
                '[claude auth] .credentials.json HỎNG (JSON không đọc được) và không có '
                'bản sao lưu - phải đăng nhập lại.',
                file=sys.stderr,
            )
            return 'hong'
        if not _cred_co_token(saved):
            return ''
        _atomic_private_write(current, saved)
        auth_quen_cache()
        what = 'hỏng' if raw is not None else 'biến mất'
        print(
            f'[claude auth] .credentials.json {what} - đã PHỤC HỒI từ bản sao lưu. Đây là dấu vết '
            'của một tiến trình claude bị giết giữa lúc ghi file token.',
            file=sys.stderr,
        )
        return 'restore'
    except Exception as exc:
        print(f'[claude auth] vệ sĩ credentials lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)
        return ''


def _missing_claude() -> dict:
    return {'ok': False, 'error': cau_thieu_cli('claude', 'Claude')}


@_error_reply(ok=False)
def auth_logout() -> dict[str, object]:
    exe = find_claude_cli()
    if not exe:
        return _missing_claude()
    subprocess.run(
        [exe, 'auth', 'logout'],
        capture_output=True,
        text=True,
        timeout=25,
        creationflags=_no_window(),
    )
    auth_quen_cache()  # the card must change NOW, not after the 90-second cache
    # A deliberate sign-out also deletes the guard's backup; otherwise the next guard round would
    # bring back the very session the user just ended.
    with contextlib.suppress(Exception):
        _cred_bak_path().unlink(missing_ok=True)
    return {'ok': True}


@_error_reply(ok=False)
def auth_login() -> dict[str, object]:
    """Start the (browser) sign-in in the background; it completes through a localhost callback
    and exits. Works on a machine with a browser (local). The page polls auth_status until signed in."""
    exe = find_claude_cli()
    if not exe:
        return _missing_claude()
    quiet = subprocess.DEVNULL
    subprocess.Popen(
        [exe, 'auth', 'login', '--claudeai'],
        stdout=quiet,
        stderr=quiet,
        creationflags=_no_window(),
    )
    return {'ok': True}


# ---- Claude sign-in RIGHT IN THE UI (works on a headless VPS too) ----
# Runs `claude auth login --claudeai` over pipes: the LINK it prints goes to the user, and the CODE the
# user pastes is written to its stdin. One sign-in at a time is enough, kept in _LOGIN. The server never
# opens a browser.
import re as _re_login  # noqa: E402

_LOGIN = {
    'proc': None,
    'url': '',
    'done': False,
    'error': '',
    'lines': [],
    'env': None,
    'verified': None,
    'finalized': False,
}
_LOGIN_URL_RE = _re_login.compile(r'https?://\S+')
# Lines the CLI prints for a code it will not take. It keeps waiting afterwards, so the user can paste
# again.
_LOGIN_BAD_CODE = ('invalid code', "wasn't accepted", 'login failed', 'oauth error')
_LOGIN_PROMPT = 'Paste code here if prompted >'


def _login_line_done(low: str) -> bool:  # `low` is lowercased
    """Only the CLI's own success line counts. A bare "logged in" (what an older version matched) is
    also inside "you are not logged in"."""
    return 'login successful' in low


def _login_line_error(low: str) -> bool:  # `low` is lowercased
    return low.startswith('error') or any(marker in low for marker in _LOGIN_BAD_CODE)


def _login_tail(n: int = 3) -> str:  # at most 400 characters
    """What the CLI printed last, without the sign-in link: its own reason when it refuses."""

    def telling(line: str) -> bool:
        lowered = line.lower()
        if _LOGIN_URL_RE.search(line) or lowered.startswith('opening browser'):
            return False
        return not _login_line_done(lowered)

    kept = [line for line in _LOGIN.get('lines', []) if telling(line)]
    return ' '.join(kept[-n:])[:400]


def _with_tail(message: str) -> str:
    tail = _login_tail()
    return f'{message} ({tail})' if tail else message


_KEYCHAIN_NOT_SAVED = (
    'Claude báo đăng nhập xong nhưng không lưu được phiên vào Keychain của Mac, nên máy vẫn chưa '
    'đăng nhập. Mở Terminal trên máy chạy NAOSO, gõ: claude auth login (nếu Keychain đang khoá thì '
    'mở khoá trước: security unlock-keychain), xong bấm Kiểm tra lại.',
    'Claude said the sign-in worked but could not save it to the Mac Keychain, so this machine is '
    'still signed out. Open Terminal on the machine running NAOSO and run: claude auth login (if the '
    'Keychain is locked, unlock it first: security unlock-keychain), then click Check again.',
)
_LOGIN_NOT_SAVED = (
    'Claude báo đăng nhập xong nhưng không lưu được phiên đăng nhập, nên máy vẫn chưa đăng nhập. '
    'Mở terminal trên máy chạy NAOSO, gõ: claude auth login, xong bấm Kiểm tra lại.',
    'Claude said the sign-in worked but could not save it, so this machine is still signed out. '
    'Open a terminal on the machine running NAOSO and run: claude auth login, then click Check '
    'again.',
)
_LOGIN_ENDED = (
    'Phiên đăng nhập này đã kết thúc. Bấm Đăng nhập Claude để lấy link mới.',
    'This sign-in has ended. Click Sign in to Claude for a new link.',
)


def _login_verify() -> dict[str, object]:
    """Check with a fresh `claude auth status` that the sign-in was really saved.

    `claude auth login` prints "Login successful." and exits 0 even when it could not SAVE the
    credentials (it only fails on a transient storage error). On a Mac the store is the Keychain, and
    a locked or unreachable one leaves the CLI signed out while the flow said yes: the Models card
    went straight back to "Not signed in" with no word of why."""
    folder = (_LOGIN.get('env') or {}).get('CLAUDE_CONFIG_DIR')
    if folder:
        state = auth_status_folder(folder)
    else:
        auth_quen_cache()
        state = auth_status(bo_qua_cache=True)
    # Unknown (the check timed out) is not a no: the CLI said yes and the card's own check settles it.
    if state.get('connected') or state.get('unknown'):
        return {'ok': True}
    recent = ' | '.join(_LOGIN.get('lines', [])[-6:])
    print(
        '[claude auth] login flow said success but `claude auth status` reports signed out. '
        f'CLI output: {recent}',
        file=sys.stderr,
    )
    wording = _KEYCHAIN_NOT_SAVED if sys.platform == 'darwin' else _LOGIN_NOT_SAVED
    return {'ok': False, 'error': _with_tail(localefmt.chu(*wording))}


def _login_settled() -> bool:
    return bool(_LOGIN['url'] or _LOGIN['done'] or _LOGIN['error'])


def _read_login_output(proc) -> None:
    """Reader thread of the sign-in process: catches the link, success and refusals."""
    try:
        for raw in proc.stdout:
            # The prompt has no newline, so the CLI's answer lands on the same line after it; dropping
            # the prompt leaves the answer.
            line = raw.replace(_LOGIN_PROMPT, '').strip()
            if not line:
                continue
            _LOGIN['lines'].append(line)
            link = None if _LOGIN['url'] else _LOGIN_URL_RE.search(line)
            if link:
                _LOGIN['url'] = link.group(0)
                continue
            lowered = line.lower()
            if _login_line_done(lowered):
                _LOGIN['done'] = True
            elif _login_line_error(lowered):
                _LOGIN['error'] = line
    except Exception as exc:
        _LOGIN['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        with contextlib.suppress(Exception):
            if proc.poll() is not None and proc.returncode == 0:
                _LOGIN['done'] = True


@_error_reply(ok=False)
def auth_login_ui_start(env: dict | None = None):
    """`env`: extra variables for the sign-in process; an extra Claude account passes its
    CLAUDE_CONFIG_DIR (plan_accounts) so the sign-in lands in that account's folder."""
    exe = find_claude_cli()
    if not exe:
        return _missing_claude()
    with contextlib.suppress(Exception):
        previous = _LOGIN['proc']
        if previous and previous.poll() is None:
            _kill_tree(previous)
    _LOGIN.update(
        proc=None,
        url='',
        done=False,
        error='',
        lines=[],
        env=dict(env or {}),
        verified=None,
        finalized=False,
    )
    proc = subprocess.Popen(
        [exe, 'auth', 'login', '--claudeai'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
        bufsize=1,
        creationflags=_no_window(),
        start_new_session=os.name != 'nt',
        env={**os.environ, **env} if env else None,
    )
    _LOGIN['proc'] = proc
    threading.Thread(target=_read_login_output, args=(proc,), daemon=True).start()
    # Up to about 12 seconds for a link, an early success or an error.
    deadline = 60
    while deadline and not _login_settled():
        time.sleep(0.2)
        deadline -= 1
    if not _login_settled():
        message = localefmt.chu(
            'Không lấy được link đăng nhập (claude CLI không in URL).',
            'Could not get the sign-in link (the claude CLI printed no URL).',
        )
        return {'ok': False, 'error': message}
    return {'ok': True, 'url': _LOGIN['url'], 'done': _LOGIN['done'], 'error': _LOGIN['error']}


def auth_login_ui_poll() -> dict[str, object]:
    """Did the sign-in started by auth_login_ui_start finish WITHOUT a pasted code?

    On a machine with a browser `claude auth login` opens it itself, with a link whose answer comes
    back to the CLI over localhost. That ends on platform.claude.com/oauth/code/success ("You're all
    set up"), which shows NO code, and the CLI saves the sign-in and exits. The card used to wait for a
    code that never came and asked `/claude/status`, whose 90 s cache kept saying "signed out" (seen on
    Windows: the success page in Edge, the card in Chrome asking for a code until a reload).

    Returns {connected: True} once (verified by a fresh `claude auth status`), {waiting: True} while
    the CLI still waits, or {ended: True, error} when it exited without signing in."""
    proc = _LOGIN.get('proc')
    if not proc:
        return {'ok': True, 'waiting': False, 'connected': False}
    if _LOGIN.get('verified'):
        return dict(_LOGIN['verified'])
    if not _LOGIN['done'] and proc.poll() is not None:
        time.sleep(0.3)  # let the reader take the last line
        _LOGIN['done'] = _LOGIN['done'] or proc.returncode == 0
    if _LOGIN['done']:
        outcome = _login_verify()
        if outcome.get('ok'):
            verdict = {'ok': True, 'connected': True}
        else:
            error = outcome.get('error', '')
            verdict = {'ok': False, 'connected': False, 'ended': True, 'error': error}
        _LOGIN['verified'] = verdict
        return dict(verdict)
    if proc.poll() is None:
        return {'ok': True, 'waiting': True, 'connected': False}
    ended = _with_tail(localefmt.chu(*_LOGIN_ENDED))
    return {'ok': False, 'connected': False, 'ended': True, 'error': ended}


def auth_login_ui_code(code: str | None) -> dict[str, object]:
    proc = _LOGIN.get('proc')
    if not proc:
        message = localefmt.chu(
            'Chưa bắt đầu đăng nhập (bấm Đăng nhập trước).',
            'Sign-in has not started (click Sign in first).',
        )
        return {'ok': False, 'error': message}
    if proc.poll() is not None and not _LOGIN['done']:
        return {'ok': False, 'error': _with_tail(localefmt.chu(*_LOGIN_ENDED))}
    # A wrong code leaves the CLI waiting for another; the old error must not answer the new code.
    _LOGIN['error'] = ''
    if not _LOGIN['done']:
        try:
            proc.stdin.write((code or '').strip() + '\n')
            proc.stdin.flush()
        except Exception as exc:
            message = localefmt.chu(
                f'Không gửi được code: {exc}', f'Could not send the code: {exc}'
            )
            return {'ok': False, 'error': message}
    for _tick in range(120):  # about 24 seconds
        if _LOGIN['done']:
            return _login_verify()
        if _LOGIN['error']:
            return {'ok': False, 'error': _LOGIN['error']}
        if proc.poll() is not None:
            time.sleep(0.3)  # let the reader take the last line
            if proc.returncode == 0 or _LOGIN['done']:
                return _login_verify()
            failed = localefmt.chu('Đăng nhập thất bại - thử lại.', 'Sign-in failed - try again.')
            return {'ok': False, 'error': _with_tail(failed)}
        time.sleep(0.2)
    silent = localefmt.chu(
        'Claude chưa trả lời sau 24 giây. Bấm Kiểm tra lại, hoặc lấy link mới.',
        'Claude has not answered after 24 seconds. Click Check again, or get a new link.',
    )
    return {'ok': False, 'error': _LOGIN.get('error') or silent}


# ---- Native MCP servers (OAuth servers: Claude Code handles the OAuth; user scope = every cwd) ----
def _run_claude(args, timeout: int, **extra):
    """`subprocess.run` of the claude CLI with captured text output and no console window."""
    return subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, creationflags=_no_window(), **extra
    )


@_error_reply(ok=False)
def mcp_native_add(name, url, transport='http', header=None, client_id=None):
    exe = find_claude_cli()
    if not exe:
        return _missing_claude()
    command = [exe, 'mcp', 'add', '--scope', 'user', '--transport', transport]
    for flag, value in (('--header', header), ('--client-id', client_id)):
        if value:
            command.extend((flag, value))
    command.extend((name, url))
    done = _run_claude(command, 30, encoding='utf-8', errors='replace')
    said = (done.stdout or done.stderr or '').strip()[:300]
    return {'ok': done.returncode == 0, 'out': said}


@_error_reply(ok=False)
def mcp_native_remove(name: str) -> dict[str, object]:
    exe = find_claude_cli()
    if not exe:
        return _missing_claude()
    _run_claude([exe, 'mcp', 'remove', '--scope', 'user', name], 30)
    return {'ok': True}


@_error_reply(authenticated=False, status='error')
def mcp_native_status(name: str) -> dict[str, object]:
    """State of a native OAuth server, {authenticated, status}, from `claude mcp get`
    ('Needs authentication' in its output)."""
    exe = find_claude_cli()
    if not exe:
        return {'authenticated': False, 'status': 'no_cli'}
    done = _run_claude([exe, 'mcp', 'get', name], 30, encoding='utf-8', errors='replace')
    said = ((done.stdout or '') + (done.stderr or '')).lower()
    if 'needs authentication' in said:
        status = 'needs_auth'
    elif done.returncode != 0 or 'not found' in said or 'no mcp server' in said:
        status = 'not_found'
    else:
        status = 'ok'
    return {'authenticated': status == 'ok', 'status': status}


def _parse_mcp_line(line: str) -> dict | None:
    """`<name>: <url> - <status>` from `claude mcp list`, or None for any other line."""
    line = line.strip()
    if ' - ' not in line:
        return None
    start = next((at for at in (line.find('http://'), line.find('https://')) if at >= 0), -1)
    if start < 0:
        return None
    address = line[start:]
    cut = address.rfind(' - ')
    if cut < 0:
        return None
    status = address[cut + 3 :].strip()
    ticked = '✔' in status or '✓' in status
    return {
        'name': line[:start].rstrip().rstrip(':').strip(),
        'url': address[:cut].strip(),
        'status': status,
        'connected': 'connected' in status.lower() or ticked,
    }


@_or_default(list)
def mcp_native_list() -> list[dict]:
    """MCP servers already in Claude Code (synced from claude.ai), for display only.
    Parses `<name>: <url> - <status>` lines (the health check makes this slowish)."""
    exe = find_claude_cli()
    if not exe:
        return []
    printed = _run_claude([exe, 'mcp', 'list'], 60, encoding='utf-8', errors='replace').stdout
    parsed = (_parse_mcp_line(line) for line in (printed or '').splitlines())
    return [entry for entry in parsed if entry]


_TERMINALS = ('x-terminal-emulator', 'gnome-terminal', 'konsole', 'xterm')


@_error_reply(ok=False)
def mcp_open_auth_terminal() -> dict[str, object]:
    """Open a terminal window running `claude` so the user can type /mcp for MCP OAuth (only on a
    local machine with a screen)."""
    exe = find_claude_cli()
    if not exe:
        return _missing_claude()
    if os.name == 'nt':
        subprocess.Popen('start "NAOSO - Xac thuc MCP (go /mcp)" cmd /k claude', shell=True)
        return {'ok': True}
    terminal = next((name for name in _TERMINALS if shutil.which(name)), None)
    if terminal is None:
        return {
            'ok': False,
            'error': localefmt.chu('Không tìm thấy terminal', 'No terminal found'),
        }
    subprocess.Popen([terminal, '-e', 'claude'])
    return {'ok': True}


_engine_env_warned = False


@contextlib.contextmanager
def _reported(prefix: str):
    """Run a block whose failure is logged as `prefix: Type: message` and never breaks a turn."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - reported, the turn goes on
        print(f'{prefix}: {type(exc).__name__}: {exc}', file=sys.stderr)


def claude_engine(system_prompt=None, cwd=None, tag='chat', allowed_tools=None, model=None):
    """The Claude engine FACTORY: every call site builds its engine here.

    The Claude engine runs ONLY on claude-agent-sdk (claude_sdk_engine.ClaudeSDK); the old Popen
    ClaudeCLI branch was removed once the SDK proved stable (log in ke-hoach-agent-sdk section 8).
    Without the SDK installed, ClaudeSDK reports it plainly from .query() with the pip command.
    NAOTA_CLAUDE_ENGINE=cli|sdk-loops is history now: ignored, with one log line."""
    global _engine_env_warned
    chosen = os.getenv('NAOTA_CLAUDE_ENGINE', 'sdk').strip().lower()
    if chosen in ('cli', 'sdk-loops') and not _engine_env_warned:
        _engine_env_warned = True
        print(
            f'[claude engine] NAOTA_CLAUDE_ENGINE={chosen} đã gỡ - engine Claude '
            'luôn chạy Agent SDK. Gặp lỗi hãy báo issue kèm log.',
            file=sys.stderr,
        )
    from claude_sdk_engine import ClaudeSDK

    # The wrappers below go on when the SDK is loaded anyway, never at server import (that would load
    # the whole SDK at startup, see test_khoi_dong_nhe). Order matters, lowest first:
    #   1. streamed answer text (StreamEvent text_delta), like Codex;
    #   2. "Autocompact is thrashing" turned into a lost thread;
    #   3. the cache-token count on the final event;
    #   4. Claude Code's rate_limit_event feeding the plan usage ring.
    # Each later one keeps its own "already wrapped?" check on top, so turns never stack wrappers.
    with contextlib.suppress(Exception):  # streaming must never stop a turn
        import claude_stream_text

        claude_stream_text.cai_vao_claude_sdk()
    with contextlib.suppress(Exception):  # never stop a turn over this
        import claude_thread_full

        claude_thread_full.install()
    with contextlib.suppress(Exception):  # a counter must never stop a turn
        _cai_dem_cache()
    with contextlib.suppress(Exception):  # a meter must never stop a turn
        import plan_limits

        plan_limits.cai_vao_claude_sdk()
    # The next wrappers report failures but never break a turn. All of them go on BEFORE the secret
    # hook, which must stay the outermost wrapper of _options because it looks for its mark only there.
    with _reported('[write scope] Claude hook not installed'):
        # A whitelisted run below Full access writes only ordinary files inside its brain.
        import claude_write_scope_hook

        claude_write_scope_hook.install()
    with _reported('[result reuse] Claude hook not installed'):
        # 2026-11-17: Claude Code compacting its conversation dropped the turn's record of repeated
        # tool results (tool_result_reuse).
        import claude_result_reuse

        claude_result_reuse.install()
    with _reported('[chrome] Claude wrapper not installed'):
        # --chrome for an owner chat that turned on Claude in Chrome.
        import claude_chrome

        claude_chrome.install()
    with _reported('[env scrub] Claude wrapper not installed'):
        # NAOSO's own secrets (admin password, its tokens) reach `claude` empty (child_env).
        import claude_env_scrub

        claude_env_scrub.install()
    with _reported('[secret guard] Claude hook not installed'):
        # Every Claude turn refuses tool calls on NAOSO's secret files (secret_guard.py).
        import claude_secret_hook

        claude_secret_hook.install()
    with _reported('[claude] exit reason wrapper not installed'):
        # 2026-11-12 (customer report): a `claude` that exits before answering names the reason it
        # printed, instead of the SDK's "Check stderr output for details".
        import claude_exit_reason

        claude_exit_reason.install()
    with _reported('[claude] native CLI lookup failed'):
        # 2026-11-10 (owner incident): the SDK refuses npm's claude.cmd on Windows.
        use_native_claude_for_sdk()
    eng = ClaudeSDK(
        system_prompt=system_prompt, cwd=cwd, tag=tag, allowed_tools=allowed_tools, model=model
    )
    # Every run (chat, loops, reminders, bots) skips the repo CLAUDE.md and compacts at about 180k,
    # and main._cli_fast keeps both settings.
    eng.fast_settings = naota_claude_settings()
    # Start every engine on the account that should run. The dashboard chat, Telegram and background
    # work used to pick the account from the card order, while other runs (the no-tool shortcut,
    # titles, bots with tools, the wiki lint, workflow steps) stayed on account 1 even when it was
    # switched off and refilled the usage ring with its plan. A caller that picks another account
    # (background work, a chat turn) still overrides this.
    with _reported('[plan accounts] claude engine'):  # account 1 runs as before
        import config as _cfg
        import plan_accounts

        chosen_model = _cfg.read_settings().get('model') or {}
        plan_accounts.apply(eng, 'anthropic-cli', chosen_model)
    return eng


def _claude_md_repo() -> list[str]:
    """The repo's own CLAUDE.md files, in both spellings Claude Code may compare against.

    `.claude/CLAUDE.md` holds the owner's dev rules for Claude Code sessions on this repo and is
    never meant for a NAOSO turn."""
    repo = Path(__file__).resolve().parent.parent
    spellings = []
    for doc in (repo / 'CLAUDE.md', repo / '.claude' / 'CLAUDE.md'):
        spellings.extend((str(doc), doc.as_posix()))
    return list(dict.fromkeys(spellings))


# Claude Code compacts a thread natively once it nears this many tokens. Its "auto" default follows
# the model's context window, measured at 980,000 on a 1M-context model, so a long chat re-read close
# to a million tokens every turn. 200k is the classic Claude window: a 200k model behaves exactly as
# before and a 1M model compacts at about 180k (Claude Code keeps a 20k buffer) with its own summary,
# keeping the thread. `NAOTA_CLAUDE_COMPACT_WINDOW=auto` restores the default.
CLAUDE_COMPACT_WINDOW = 200_000  # tokens


def _compact_window() -> int | None:
    raw = os.getenv('NAOTA_CLAUDE_COMPACT_WINDOW', '').strip().lower()
    if raw in ('auto', '0', 'off'):
        return None  # Claude Code's own default
    tokens = None if raw else CLAUDE_COMPACT_WINDOW
    with contextlib.suppress(ValueError):
        tokens = tokens or int(raw.rstrip('k')) * (1000 if raw.endswith('k') else 1)
    if tokens is None:
        return CLAUDE_COMPACT_WINDOW  # unreadable value
    # Outside 100k..1M Claude Code refuses the setting, so clamp into that range.
    return max(100_000, min(tokens, 1_000_000))


def naota_claude_settings(settings: str = None) -> str:
    """Claude Code settings JSON for every NAOSO run, merged over `settings`.

    - `claudeMdExcludes`: on a native install the brains live under the repo (BRAINS_DIR is
      <repo>/brains by default) and Claude Code loads every CLAUDE.md on the way up from its cwd.
      The repo's file IS the NAOSO system prompt, which NAOSO appends anyway, so each turn carried
      it twice (about 12k tokens, measured on a bare "chào em").
    - `autoCompactWindow`: see CLAUDE_COMPACT_WINDOW; it has to be a number ("200k" is ignored).
    - `fastMode` stays an explicit false unless the caller set it.
    Keys an older Claude Code does not know are simply ignored by it."""
    merged = {}
    with contextlib.suppress(TypeError, ValueError):
        merged = json.loads(settings) if settings else {}
    if not isinstance(merged, dict):
        merged = {}
    merged.setdefault('fastMode', False)
    earlier = merged.get('claudeMdExcludes')
    if not isinstance(earlier, list):
        earlier = []
    merged['claudeMdExcludes'] = list(dict.fromkeys(earlier + _claude_md_repo()))
    window = _compact_window()
    if window:
        merged.setdefault('autoCompactWindow', window)
    return json.dumps(merged, ensure_ascii=False)


_CONTEXT_KEYS = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')


def _context_size(usage) -> int:
    """Tokens the request carried, or 0 when the usage block is not trustworthy."""
    if not isinstance(usage, dict):
        return 0
    values = [usage.get(key, 0) for key in _CONTEXT_KEYS]
    if any(type(value) is not int or value < 0 for value in values):
        return 0
    return sum(values)


def _cai_dem_cache() -> bool:  # True once in place
    """Put `tokens_cache_read` on Claude Code's final event while leaving claude_sdk_engine.py as is.

    That file is pinned by the native qualification evidence (see plan_limits.cai_vao_claude_sdk), so
    its module-level `map_message` is wrapped the same way. Idempotent across the whole wrapper chain,
    whatever order the wrappers went on in."""
    import claude_sdk_engine as sdk_engine

    layer = sdk_engine.map_message
    while layer is not None:
        if getattr(layer, '_dem_cache', False):
            return True
        layer = getattr(layer, '__wrapped__', None)
    inner = sdk_engine.map_message

    def map_message(msg: object) -> tuple:
        mapped = inner(msg)
        kind = type(msg).__name__
        if kind == 'AssistantMessage' and not getattr(msg, 'parent_tool_use_id', None):
            size = _context_size(getattr(msg, 'usage', None))
            mapped[0].insert(0, {'type': 'request_context', 'input_tokens': size})
        if kind == 'ResultMessage':
            with contextlib.suppress(Exception):  # a counter must never break a turn
                usage = getattr(msg, 'usage', None) or {}
                cached = int(usage.get('cache_read_input_tokens') or 0)
                for event in mapped[0]:
                    if isinstance(event, dict) and event.get('type') == 'final':
                        event.setdefault('tokens_cache_read', cached)
        return mapped

    map_message._dem_cache = True
    map_message.__wrapped__ = inner
    sdk_engine.map_message = map_message
    return True


# ------------------------------------------------------------
# Codex CLI: `codex exec --json` for the ChatGPT OAuth provider (a subscription plan).
# Hermes drives codex the same way (through app-server); `exec` is leaner here. codex handles the
# subscription sign-in (~/.codex/auth.json), MCP (~/.codex/config.toml) and its NATIVE tools, which is
# how a ChatGPT plan gets MCP at all (the raw HTTP endpoint cannot).
# ------------------------------------------------------------
def _home_dir() -> Path:  # Path('') when nothing works
    """A home folder that holds up however the server was started.

    USERPROFILE alone is not enough: after a self-update restart, as a Windows service or a background
    task it can be empty, home becomes Path(''), every ~/.codex/... path turns relative and missing,
    and NAOSO wrongly reports "Codex CLI not installed" with the binary right there. Each source is
    tried in turn before giving up."""
    sources = [os.environ.get('USERPROFILE'), os.environ.get('HOME')]
    drive = os.environ.get('HOMEDRIVE', '')
    rest = os.environ.get('HOMEPATH', '')
    if drive and rest:
        sources.append(drive + rest)
    for source in filter(None, sources):
        with contextlib.suppress(Exception):
            if Path(source).exists():
                return Path(source)
    with contextlib.suppress(Exception):
        # Last resort: pathlib works it out (pwd on POSIX).
        fallback = Path.home()
        if fallback.exists():
            return fallback
    return Path('')


_CODEX_VERSIONS: dict[tuple, tuple | None] = {}
_RX_VERSION = re.compile(r'(\d+)\.(\d+)\.(\d+)')


def _codex_version(path: str) -> tuple | None:
    """(major, minor, patch) of a Codex binary, cached by (path, mtime): one `--version` process per
    build, measured again once that build is updated."""
    stamp = None
    with contextlib.suppress(OSError):
        stamp = (path, os.stat(path).st_mtime)
    if stamp is None or stamp in _CODEX_VERSIONS:
        return _CODEX_VERSIONS.get(stamp)
    version = None
    with contextlib.suppress(Exception):
        printed = subprocess.run(
            [path, '--version'],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=_no_window(),
        ).stdout
        found = _RX_VERSION.search(printed or '')
        if found:
            version = tuple(int(part) for part in found.groups())
    _CODEX_VERSIONS[stamp] = version
    return version


def find_codex_cli() -> str | None:
    override = os.environ.get('NAOTA_CODEX_BIN')  # the way out for an odd install location
    if override:
        with contextlib.suppress(Exception):
            if Path(override).exists():
                return override
    home = _home_dir()
    npm = Path(os.environ.get('APPDATA', '')) / 'npm'
    known = (
        home / '.codex' / '.sandbox-bin' / 'codex.exe',
        home / '.codex' / 'plugins' / '.plugin-appserver' / 'codex.exe',
        npm / 'codex.cmd',
        npm / 'codex.exe',
        home / '.codex' / '.sandbox-bin' / 'codex',
        home / '.local' / 'bin' / 'codex',
    )
    # The Windows Store can put a `codex.exe` app-execution alias on PATH that services and background
    # processes may not run (WinError 5), so that alias is only the last resort. Since PR 1608 the
    # PATH binary on Mac/Linux no longer wins outright either: it joins the candidates and the newest
    # one is asked.
    on_path = tim_binary('codex')
    found = [on_path] if on_path and 'windowsapps' not in on_path.lower() else []
    for candidate in known:
        with contextlib.suppress(Exception):
            if candidate.exists():
                found.append(str(candidate))
    # A machine often holds SEVERAL Codex builds: Codex Desktop exports one into ~/.codex/.sandbox-bin
    # and does not always update it, npm installs another. Before 0.71.1 the first one listed won; the
    # owner measured on 03/10/2026 a sandbox-bin stuck at 0.147 (August) next to npm's 0.160, so
    # `model/list` only offered GPT-5.6 and the Models page had no GPT-6.1-Sol. The model list is the
    # word of the binary asked, so the NEWEST must be asked. PR 1608 (2026-11-19): the same on
    # Mac/Linux (PATH, npm, ~/.local/bin). A binary whose version cannot be read is skipped; when none
    # can be read the search order above stands.
    if len(found) > 1:
        readable = [(path, _codex_version(path)) for path in found]
        readable = [pair for pair in readable if pair[1] is not None]
        if readable:
            return max(readable, key=lambda pair: pair[1])[0]
    if found:
        return found[0]
    if on_path:
        return on_path
    for spot in ('/usr/local/bin/codex', '~/.local/bin/codex'):
        expanded = Path(spot).expanduser()
        if expanded.exists():
            return str(expanded)
    return None


# ---- Codex's NATIVE MCP servers (its own ~/.codex/config.toml, managed with `codex mcp ...`) ----
# The counterpart of the Claude mcp_native_* helpers above: Codex keeps its own MCP list too (added by
# the user with `codex mcp add`, or written into config.toml by another app). NAOSO runs
# `codex exec -p naota`, and a profile only LAYERS over the base config, so the ChatGPT engine still
# loads this list. These helpers let NAOSO list, add, remove and check it, and open
# `codex mcp login <name>` for OAuth servers.
def _codex_run(sub_args: list[str], timeout: int = 30) -> subprocess.CompletedProcess | None:
    """Run `codex <sub_args...>` and return the CompletedProcess; None without a Codex CLI."""
    exe = find_codex_cli()
    if not exe:
        return None
    return subprocess.run(
        [exe, *sub_args],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        creationflags=_no_window(),
        env=codex_env(),
    )


def _codex_entries(data):
    """The server entries inside any of the shapes `codex mcp list --json` has used, or None."""
    inner = data
    if isinstance(data, dict):
        inner = data.get('servers') or data.get('mcp_servers') or data
    elif not isinstance(data, list):
        inner = None
    if inner is None or isinstance(inner, list):
        return inner
    if not isinstance(inner, dict):
        return None  # a shape no Codex build has used
    return [
        dict(value, name=value.get('name') or key)
        if isinstance(value, dict)
        else {'name': str(key)}
        for key, value in inner.items()
    ]


_LOGIN_STATES = ('unauthenticated', 'needs_login', 'not_logged_in', 'logged_out')


def _codex_server(entry: dict) -> dict | None:
    name = str(entry.get('name') or '').strip()
    if name == '':
        return None  # an entry with no name cannot be shown
    raw_transport = entry.get('transport')
    nested = raw_transport if isinstance(raw_transport, dict) else {}
    url = str(entry.get('url') or nested.get('url') or '')
    command = entry.get('command') or nested.get('command') or ''
    if not isinstance(command, str):
        command = ' '.join(str(part) for part in command)
    extra = entry.get('args') or nested.get('args') or []
    if command and extra:
        command = f'{command} {" ".join(str(arg) for arg in extra)}'.strip()
    kind = raw_transport if isinstance(raw_transport, str) else nested.get('type')
    kind = str(kind or ('http' if url else 'stdio' if command else ''))
    enabled = entry.get('enabled')
    auth = str(entry.get('auth_status') or entry.get('auth') or '').lower()
    needs_login = auth in _LOGIN_STATES
    if enabled is False:
        status = localefmt.chu('tắt', 'off')
    elif needs_login:
        status = localefmt.chu(
            'cần đăng nhập (codex mcp login)', 'sign-in needed (codex mcp login)'
        )
    else:
        status = localefmt.chu('đã khai báo', 'declared')
    usable = enabled is not False and not needs_login
    return {
        'name': name,
        'url': url,
        'command': command,
        'transport': kind,
        'status': status,
        'connected': usable,
    }


def codex_mcp_parse_list(out: str | None) -> list[dict]:
    """`codex mcp list --json` -> a normalised list of {name, url, command, transport, status,
    connected}. PURE (testable without codex). The --json format changed between Codex versions, so
    several shapes are accepted: a flat list, {"servers": [...]}, or a name -> config map. Anything
    unparsable gives [] instead of raising."""
    text = (out or '').strip()
    entries = None
    with contextlib.suppress(json.JSONDecodeError):
        entries = _codex_entries(json.loads(text)) if text else None
    parsed = (
        _codex_server(entry)
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict)
    )
    return [server for server in parsed if server]


_TABLE_RULE_CHARS = set('-─┼┤├┌┐└┘│| ')


def codex_mcp_parse_list_text(out: str | None) -> list[dict]:
    """Fallback for old Codex builds without `mcp list --json`: read the text table's name column.
    PURE. Header lines, table rules and 'No MCP servers configured' are skipped."""
    declared = localefmt.chu('đã khai báo', 'declared')
    servers = []
    for raw in (out or '').splitlines():
        row = raw.strip().strip('│|').strip()
        if not row or 'no mcp servers' in row.lower() or set(row) <= _TABLE_RULE_CHARS:
            continue
        name = row.split()[0]
        if name.lower() in ('name', 'server'):  # the table header
            continue
        servers.append(
            {
                'name': name,
                'url': '',
                'command': '',
                'transport': '',
                'status': declared,
                'connected': True,
            }
        )
    return servers


@_or_default(list)
def codex_mcp_native_list() -> list[dict]:
    """Codex's own MCP servers (~/.codex/config.toml), for display only, like mcp_native_list on the
    Claude side. `codex mcp list --json` first; old builds fall back to the text table."""
    listed = _codex_run(['mcp', 'list', '--json'], timeout=30)
    if listed is None:
        return []
    servers = codex_mcp_parse_list(listed.stdout) if listed.returncode == 0 else []
    if servers:
        return servers
    table = _codex_run(['mcp', 'list'], timeout=30)
    if table is None or table.returncode != 0:
        return []
    return codex_mcp_parse_list_text(table.stdout)


def _codex_mcp_add_args(
    name: str, url: str | None = None, command=None, bearer_env: str | None = None
) -> list[str]:
    """The argv after `codex` for `mcp add` (PURE, for tests). `url` -> an HTTP server (`bearer_env`
    is the NAME of the variable holding the token, never the token); `command` (str or list) -> a
    stdio server after '--'."""
    argv = ['mcp', 'add', name]
    if url:
        argv.extend(('--url', url))
        if bearer_env:
            argv.extend(('--bearer-token-env-var', bearer_env))
        return argv
    if command:
        parts = command if isinstance(command, list) else str(command).split()
        argv.append('--')
        argv.extend(str(part) for part in parts)
    return argv


def _missing_codex() -> dict:
    return {'ok': False, 'error': cau_thieu_cli('codex', 'Codex')}


@_error_reply(ok=False)
def codex_mcp_native_add(
    name: str, url: str | None = None, command=None, bearer_env: str | None = None
) -> dict[str, object]:
    """Register a server in Codex's own MCP list (`codex mcp add`). For an OAuth server add the url,
    then the user runs `codex mcp login <name>` ONCE (like claude -> /mcp on the Claude side)."""
    if not find_codex_cli():
        return _missing_codex()
    if not (url or command):
        return {
            'ok': False,
            'error': localefmt.chu('Thiếu url hoặc command', 'Missing url or command'),
        }
    done = _codex_run(_codex_mcp_add_args(name, url, command, bearer_env), timeout=30)
    if done is None:
        return {'ok': False, 'out': ''}
    said = ((done.stdout or '') + (done.stderr or '')).strip()[:300]
    return {'ok': done.returncode == 0, 'out': said}


@_error_reply(ok=False)
def codex_mcp_native_remove(name: str) -> dict[str, object]:
    if not find_codex_cli():
        return _missing_codex()
    _codex_run(['mcp', 'remove', name], timeout=30)
    return {'ok': True}


_CODEX_LOGIN_HINTS = ('not logged in', 'needs login', 'unauthenticated', 'login required')


@_error_reply(authenticated=False, status='error')
def codex_mcp_native_status(name: str) -> dict[str, object]:
    """State of one server in Codex's own list, from `codex mcp get` (looking for a sign-in
    request), the counterpart of mcp_native_status on the Claude side."""
    if not find_codex_cli():
        return {'authenticated': False, 'status': 'no_cli'}
    done = _codex_run(['mcp', 'get', name], timeout=30)
    said = ((done.stdout or '') + (done.stderr or '')).lower() if done else ''
    if done is None or done.returncode != 0 or 'not found' in said or 'no mcp server' in said:
        status = 'not_found'
    elif any(hint in said for hint in _CODEX_LOGIN_HINTS):
        status = 'needs_auth'
    else:
        status = 'ok'
    return {'authenticated': status == 'ok', 'status': status}


@_error_reply(ok=False)
def codex_mcp_open_login_terminal(name: str) -> dict[str, object]:
    """Open a terminal window running `codex mcp login <name>` so the user can finish OAuth for one of
    Codex's own MCP servers (only on a local machine with a screen, like mcp_open_auth_terminal)."""
    exe = find_codex_cli()
    if not exe:
        return _missing_codex()
    # The name ends up in a Windows shell string, so only letters, digits, '_' and '-' get through.
    wanted = str(name or '')
    safe = ''.join(ch for ch in wanted if ch.isalnum() or ch in '_-')
    if not safe or safe != str(name):
        return {
            'ok': False,
            'error': localefmt.chu('Tên server không hợp lệ', 'Invalid server name'),
        }
    if os.name == 'nt':
        subprocess.Popen(
            f'start "NAOSO - Dang nhap MCP Codex" cmd /k codex mcp login {safe}',
            shell=True,
            env=codex_env(),
        )
        return {'ok': True}
    terminal = next((program for program in _TERMINALS if shutil.which(program)), None)
    if terminal is None:
        return {
            'ok': False,
            'error': localefmt.chu('Không tìm thấy terminal', 'No terminal found'),
        }
    subprocess.Popen([terminal, '-e', exe, 'mcp', 'login', safe], env=codex_env())
    return {'ok': True}


# The sign that Codex's own sandbox cannot start in this environment.
# Seen: a background loop on ChatGPT where every file read or write answered `bwrap: Failed to make /
# slave: Permission denied`, and the Telegram report was a long account of the model's confusion. The
# cause is outside NAOSO: bubblewrap needs a user namespace and a propagation change on `/`, the NAOSO
# container runs as a plain user without CAP_SYS_ADMIN, and Ubuntu 24.04 also blocks unprivileged user
# namespaces through AppArmor.
# So INSIDE DOCKER the `read-only` (suggest) and `workspace-write` (auto) sandboxes of Codex never run.
# Loops created from chat default to suggest, so every ChatGPT background job in Docker went mute
# this way.
_SANDBOX_HONG = re.compile(r'bwrap:|Failed to make / slave', re.I)

_NOTE_SANDBOX_HONG = (
    '⚠ NAOSO tự kiểm: rào sandbox riêng của Codex (ChatGPT) KHÔNG khởi động được trên máy này (hệ '
    'điều hành chặn user namespace, hay gặp trong container và trên Ubuntu 24.04), nên mọi lệnh '
    'đọc/ghi file của nó đều bị chặn ngay từ đầu. Đây là giới hạn của máy chứ không phải lỗi của lượt '
    'chạy, và thử lại bao nhiêu lần cũng vậy. Hai lối ra: thêm dòng NAOTA_CODEX_SANDBOX=off vào tệp '
    '.env trong thư mục NAOSO (bản Docker tự dựng: vào mục environment của compose) rồi khởi động lại '
    'NAOSO, hoặc chuyển việc nền này sang bộ não Claude. Tắt rào thì việc nền ChatGPT ở mức chỉ đọc '
    'không còn bị chặn ghi file; rào tiền, đơn, đăng bài, gửi tin nằm ở MCP Hub nên vẫn giữ nguyên.'
)
_NOTE_SANDBOX_HONG_EN = (
    "⚠ NAOSO self-check: Codex's own sandbox (ChatGPT) CANNOT start on this machine (the system "
    'blocks user namespaces, common inside a container and on Ubuntu 24.04), so every file '
    'read/write command it runs is blocked from the start. This is a limit of the machine, not a '
    'failure of this run, and retrying will not change it. Two ways out: add the line '
    'NAOTA_CODEX_SANDBOX=off to the .env file in the NAOSO folder (a self-built Docker setup: under '
    'environment in compose), then restart NAOSO, or move this background work to the Claude brain. '
    'With the sandbox off, a ChatGPT background job at the read-only level is no longer stopped from '
    'writing files; the money, order, posting and messaging guards live in the MCP Hub and stay in '
    'place.'
)

_SANDBOX_FOR_MODE = {'suggest': 'read-only', 'auto': 'workspace-write', 'full': None}


def codex_sandbox_cho_mode(mode: str) -> str | None:
    """Codex's `--sandbox` value for one of NAOSO's permission levels; None sets no sandbox.

    `NAOTA_CODEX_SANDBOX=off` drops Codex's sandbox at EVERY level. Docker needs it: bubblewrap cannot
    run there, so the sandbox is not "stricter" but simply dead. The trade-off must be said plainly:
    with it off nothing stops Codex from writing files at `suggest`, because Codex has no per-call
    allowlist the way Claude does. Setting this flag means choosing the container as the only fence."""
    switch = str(os.getenv('NAOTA_CODEX_SANDBOX', 'auto')).strip().lower()
    if switch in ('off', '0', 'false', 'none'):
        return None
    return _SANDBOX_FOR_MODE.get(mode or 'full')


# How Codex reaches ChatGPT. By default Codex opens a WebSocket to
# `wss://chatgpt.com/backend-api/codex/responses`. Where WebSockets get closed midway ("websocket
# closed by server before response.completed"), EVERY Codex turn retries 5 times before falling back
# to HTTPS, printing an `error` event "Reconnecting... n/5" each time. `codex exec` is a fresh process
# per turn and never remembers that it fell back, so every turn pays again.
# No flag turns it off: `features.responses_websockets` is gone, `prefer_websockets` is declared per
# model by OpenAI's servers, and the built-in `openai` provider cannot be overridden. The way out is a
# SEPARATE provider with the same ChatGPT address and sign-in (requires_openai_auth) but
# supports_websockets=false. Tried for real on 0.147: it answers, and resuming a thread created under
# the `openai` provider keeps all of its context.
# NAOTA_CODEX_TRANSPORT: auto (default) = WebSocket like Codex, unless this machine just saw WebSockets
# fail, then HTTPS for a while; http = always HTTPS; ws = always let Codex decide.
CODEX_HTTP_PROVIDER = 'naota-chatgpt-http'
_WS_HONG_FILE = 'codex_ws_hong.json'
# After this, try WebSockets again: network-side and OpenAI-side faults both end at some point.
_WS_HONG_TTL = 3 * 86400
_RECONNECT_RE = re.compile(r'^\s*(Reconnecting\.\.\.|Falling back from WebSockets)', re.I)


def _codex_home() -> Path:  # CODEX_HOME or ~/.codex
    configured = os.getenv('CODEX_HOME')
    if configured:
        return Path(configured)
    return _home_dir() / '.codex'


def _windows() -> bool:  # patched by tests
    return os.name == 'nt'


def _read_toml(path: Path) -> dict:
    import tomllib

    with open(path, 'rb') as handle:
        return tomllib.load(handle) or {}


def codex_windows_sandbox_config(sandbox: str | None, codex_home=None) -> list:
    """`-c` overrides that make `--sandbox` mean what it says on Windows.

    On Windows, with no `[windows] sandbox` in config.toml, Codex quietly downgrades `workspace-write`
    to `read-only`: every background job at `auto` could read but not write, and stopped as if waiting
    for the owner. NAOSO asks for the unelevated Windows sandbox (no admin prompt) whenever it sets a
    sandbox. A choice already made in that Codex home's config.toml (for example `elevated`) is kept,
    since an override would beat it. Nothing on other systems, nothing without a sandbox (full
    access)."""
    if not sandbox or not _windows():
        return []
    config = Path(codex_home or _codex_home()) / 'config.toml'
    with contextlib.suppress(Exception):  # unreadable config: still ask for the sandbox that writes
        if config.is_file() and (_read_toml(config).get('windows') or {}).get('sandbox'):
            return []
    return ['windows.sandbox="unelevated"']


def _mark_env(env: dict, tag: str) -> dict:
    """`env` plus the background-work mark of turn `tag` (tien_trinh_nen.mark_env). Never fails a
    turn."""
    with contextlib.suppress(Exception):
        import tien_trinh_nen

        return tien_trinh_nen.mark_env(env, tag)
    return env  # unmarked, as before the mark existed


def codex_env(codex_home: str | None = None) -> dict:
    """Environment for EVERY Codex process NAOSO starts.

    `codex_home`: the folder of an extra ChatGPT account (plan_accounts); None = account 1, as before.
    It is the server's environment minus NAOSO's own secrets (child_env, after Harness2#37): Codex runs
    commands the model chooses, and an `env` it prints ends up in the transcript.

    Why CODEX_HOME is set: on Windows every ChatGPT turn died with "Codex lỗi (exit 1): WARNING:
    proceeding, even though we could not create PATH aliases: Could not find home directory". Codex
    finds home with `dirs::home_dir()`, which on Windows asks the user profile directly
    (SHGetKnownFolderPath) and does NOT read USERPROFILE. A broken or temporary profile, or an account
    with none, leaves Codex blind to home and to auth.json, while NAOSO (USERPROFILE/HOME through
    `_home_dir`) sees a full ChatGPT sign-in. With CODEX_HOME set Codex skips asking Windows, and both
    sides look at the same folder."""
    env = child_env.for_engine()
    if codex_home:
        env['CODEX_HOME'] = str(codex_home)
        return env
    if str(env.get('CODEX_HOME') or '').strip():
        return env  # the user pointed it elsewhere: respect that
    home = _home_dir()
    if str(home) in ('', '.'):
        return env  # NAOSO does not know home either: let Codex cope as before
    default_home = home / '.codex'
    # Codex requires CODEX_HOME to exist already (it canonicalizes it); a machine that never signed
    # in has none yet. A folder that cannot be made leaves the environment as it was.
    with contextlib.suppress(OSError):
        default_home.mkdir(parents=True, exist_ok=True)
    if not default_home.is_dir():
        return env
    env['CODEX_HOME'] = str(default_home)
    home_key = 'USERPROFILE' if os.name == 'nt' else 'HOME'
    if not env.get(home_key):
        env[home_key] = str(home)
    return env


# What Codex prints when a `required` MCP server does not come up
# (codex-mcp/src/connection_manager/required.rs). Scheduled background work makes the hub a required
# server (mcp_hub.CODEX_REQUIRED_KEY).
CODEX_REQUIRED_FAIL = 'required MCP servers failed to initialize'


def codex_loi_hub_bat_buoc(text: object) -> bool:
    """Whether this engine error is Codex's "required hub did not come up"."""
    return CODEX_REQUIRED_FAIL in str(text or '')


def codex_error_text(returncode: int, stderr_lines: list[str]) -> str:
    """The message when Codex exits midway. A missing home folder is explained in words the user
    understands, with what to do; Codex's own lines stay underneath for diagnosis."""
    raw = '\n'.join(stderr_lines[-5:])
    # A required hub that did not start: the reason goes FIRST. Codex's stderr opens with a few long
    # rmcp log lines (seen with codex-cli 0.161.0), while the chat card keeps 300 characters and
    # reminders.json 400, so left as is the one line with the reason was cut off.
    hub_line = next(
        (str(line).strip() for line in stderr_lines if CODEX_REQUIRED_FAIL in str(line)), ''
    )
    if hub_line:
        reason = hub_line[hub_line.find(CODEX_REQUIRED_FAIL) :][:240]
        return localefmt.chu(
            'Cổng công cụ của NAOSO (hub) không lên kịp nên Codex không mở phiên, việc chưa chạy. '
            'Chi tiết từ Codex (exit {code}): {ly_do}',
            'The NAOSO tool hub did not come up in time, so Codex did not open a session and the job '
            'did not run. Details from Codex (exit {code}): {ly_do}',
            code=returncode,
            ly_do=reason,
        )
    exit_part = f'(exit {returncode}):\n{raw}'
    if any('could not find home directory' in str(line).lower() for line in stderr_lines):
        return localefmt.chu(
            'Codex không tìm thấy thư mục người dùng trên máy này nên không đọc được đăng nhập '
            'ChatGPT. Hay gặp khi Windows đang dùng hồ sơ tạm hoặc NAOSO được bật bằng một tài '
            'khoản khác. Đăng xuất Windows rồi đăng nhập lại (hoặc khởi động lại máy), sau đó bật '
            'lại NAOSO bằng chính tài khoản đó.\n\nChi tiết từ Codex ' + exit_part,
            'Codex could not find the user folder on this computer, so it cannot read the ChatGPT '
            'sign-in. This usually happens when Windows is on a temporary profile or NAOSO was '
            'started under another account. Sign out of Windows and back in (or restart), then '
            'start NAOSO again from that same account.\n\nDetails from Codex ' + exit_part,
        )
    return 'Codex lỗi ' + exit_part


@_or_default(bool)
def _codex_dung_provider_rieng() -> bool:  # model_provider set by the user
    """The user pointed Codex at another provider (a proxy, Ollama...) in config.toml, so NAOSO must not
    take over: NAOSO's HTTPS provider only stands in for the default `openai`."""
    chosen = str(_read_toml(_codex_home() / 'config.toml').get('model_provider') or '').strip()
    return chosen not in ('', 'openai', CODEX_HTTP_PROVIDER)


def ghi_codex_ws_hong(ly_do: str = '') -> None:
    """Remember that Codex's WebSocket just failed on this machine (replaces the previous mark)."""
    mark = {'ts': time.time(), 'ly_do': str(ly_do)[:300]}
    try:
        target = _state_dir() / _WS_HONG_FILE
        target.write_text(json.dumps(mark, ensure_ascii=False), encoding='utf-8')
    except Exception as exc:
        print(f'[codex ws] không ghi được dấu hỏng: {exc}', file=sys.stderr)


@_or_default(bool)
def _ws_failed_recently() -> bool:
    mark = json.loads((_state_dir() / _WS_HONG_FILE).read_text(encoding='utf-8'))
    return time.time() - float(mark.get('ts') or 0) < _WS_HONG_TTL


def codex_transport() -> str:  # 'http' or 'ws'
    """'http' or 'ws' for the Codex turn about to run."""
    setting = str(os.getenv('NAOTA_CODEX_TRANSPORT', 'auto')).strip().lower()
    if setting in ('ws', 'websocket', 'websockets', 'off'):
        return 'ws'
    wants_http = setting in ('http', 'https', 'sse') or _ws_failed_recently()
    return 'http' if wants_http and not _codex_dung_provider_rieng() else 'ws'


def codex_http_config() -> list[str]:
    """The `-c` entries that declare NAOSO's HTTPS provider and select it."""
    prefix = f'model_providers.{CODEX_HTTP_PROVIDER}'
    settings = (
        ('name', '"OpenAI"'),
        ('base_url', '"https://chatgpt.com/backend-api/codex"'),
        ('wire_api', '"responses"'),
        ('requires_openai_auth', 'true'),
        ('supports_websockets', 'false'),
    )
    entries = [f'{prefix}.{key}={value}' for key, value in settings]
    entries.append(f'model_provider="{CODEX_HTTP_PROVIDER}"')
    return entries


def la_thong_bao_ket_noi_lai(msg: str | None) -> bool:
    """A line where Codex retries or falls back on its own: a passing notice, NOT a turn failure."""
    return _RECONNECT_RE.match(str(msg or '')) is not None


def cau_ket_noi_lai(msg: str | None) -> str:
    """The status line for a Codex retry notice (shown briefly, never as a chat bubble)."""
    text = str(msg or '')
    if text.lower().lstrip().startswith('falling back'):
        return localefmt.chu(
            'Codex chuyển sang đường HTTPS để tới ChatGPT…',
            'Codex is switching to HTTPS to reach ChatGPT…',
        )
    counter = re.search(r'(\d+)\s*/\s*(\d+)', text)
    vi_count = en_count = ''
    if counter:
        attempt, total = counter.groups()
        vi_count = f' (lần {attempt}/{total})'
        en_count = f' (attempt {attempt}/{total})'
    return localefmt.chu(
        f'Kết nối tới ChatGPT bị ngắt, Codex đang tự kết nối lại{vi_count}…',
        f'The connection to ChatGPT dropped, Codex is reconnecting{en_count}…',
    )


# Codex item types that are a WORK STEP (a machine command, a tool call, a web search), shown as a
# step in the chat.
_CODEX_TOOL_ITEMS = (
    'mcp_tool_call',
    'command_execution',
    'function_call',
    'tool_call',
    'local_shell_call',
    'web_search_call',
)


# A message Codex writes right before it works ("Let me check the class list.") is a lead-in, not
# part of the answer. Codex sends it as an agent message of its own, and both readers used to join
# every message of the turn into the answer, so a customer bot sent the lead-in too. Longer text
# before a step is kept, since it may be content.
CODEX_LEAD_IN_MAX = 280  # characters


def _is_lead_in(message: dict) -> bool:
    phase = message.get('phase')
    if phase in ('final_answer', 'commentary'):
        return phase == 'commentary'
    short = len(str(message.get('text') or '').strip()) <= CODEX_LEAD_IN_MAX
    return bool(message.get('before_step')) and short


def codex_answer_text(messages: list[dict]) -> str:
    """The turn's answer from its agent messages, without lead-ins. Each message is
    {"text", "phase", "before_step"}.

    `phase` comes from app-server ("commentary" / "final_answer"); `codex exec` and some models send
    none, and then a short message followed by a work step in the same turn counts as a lead-in. When
    that would leave nothing, every message is kept: an answer with a lead-in beats an empty reply."""
    kept = [message for message in messages if not _is_lead_in(message)] or list(messages)
    return '\n'.join(str(message.get('text') or '') for message in kept)


def codex_mark_step(messages: list[dict]) -> None:
    """A work step started, so every message so far came before a step."""
    for message in messages:
        message.update(before_step=True)


def _codex_tool_name(it: dict) -> str:  # at most 80 characters
    """A step's name is the KIND of work, never the whole command. Shell commands used to be named by
    their `command`, so Telegram printed `/bin/sh -lc "sed -n ..."` on the trace line. A Codex
    mcp_tool_call carries `server` + `tool`, and the tool says what is being done."""
    for key in ('tool', 'name', 'server', 'type'):
        if it.get(key):
            return str(it.get(key))[:80]
    return ''


# Text-only Codex (moved here from team_engine so every text-only caller shares ONE recipe: the group
# turn, `aux_engine.strip_tools` and the Auto goal turn). Native tools go off with
# `-c features.<name>=false`; a name a given Codex does not know is ignored (tested), so the list may be
# longer than what one build has. Seen in practice (GPT-6 astra): with only `code_mode_host` off, Codex
# 0.171 still offered the model code mode's run-code tool, the model called it, got "code-mode host is
# disabled" and told the team it "could not read the config". So `code_mode` and `code_mode_only` go
# off too.
CODEX_TEXT_ONLY_OFF_FEATURES = (
    'shell_tool',
    'unified_exec',
    'view_image',
    'goals',
    'apps',
    'multi_agent',
    'multi_agent_v2',
    'image_generation',
    'browser_use',
    'browser_use_external',
    'computer_use',
    'plugins',
    'tool_suggest',
    'skill_search',
    'sleep_tool',
    'code_mode',
    'code_mode_only',
    'code_mode_host',
    'in_app_browser',
    'shell_snapshot',
    'js_repl',
    'memories',
)
_CODEX_TEXT_ONLY_PREFIXES = ('mcp_servers', 'features.', 'web_search', 'service_tier=')


def _text_only_switches() -> list:
    switches = ['mcp_servers={}', 'web_search="disabled"']
    switches.extend(f'features.{feature}=false' for feature in CODEX_TEXT_ONLY_OFF_FEATURES)
    return switches


def codex_text_only(cc: CodexCLI) -> CodexCLI:
    """Put a CodexCLI in text-only mode: no profile (`-p` is where the hub lives), no hub turn key, no
    live steering, `mcp_servers={}`, web search off, every native tool feature off, and ALWAYS
    `--sandbox read-only`, even when the machine sets `NAOTA_CODEX_SANDBOX=off`: a text-only turn runs
    no command, so a sandbox that cannot start in Docker does not hurt the answer, while a leftover
    tool (`apply_patch`) is refused at the policy layer.

    Checked with Codex 0.172.0 against a fake Responses server: gpt-5.5 is offered only
    `request_user_input` and `apply_patch` (without these flags: exec_command, web_search, view_image,
    goals and more); an `apply_patch` to an absolute or relative path answers "patch rejected: writing
    is blocked by read-only sandbox", and `exec_command`/`shell` answer "unsupported call".
    gpt-6-astra still lists code mode and the agent tools, but `exec` answers "code-mode host is
    disabled" and `spawn_agent` "unsupported call". No file was written."""
    cc.profile = None  # `-p` is where the hub lives
    cc.hub_turn = cc.steer = False
    cc.sandbox = 'read-only'
    kept = [
        entry
        for entry in cc.extra_config or []
        if not str(entry).startswith(_CODEX_TEXT_ONLY_PREFIXES)
    ]
    # Fast mode: a text-only turn runs at the normal tier whatever config.toml says.
    cc.extra_config = kept + _text_only_switches() + ['service_tier="default"']
    cc.text_only = True
    return cc  # for chaining


def codex_is_text_only(cc: object) -> bool:
    """True only while `cc` still holds exactly what `codex_text_only` set. A later `-c` that adds an
    MCP server back or turns a feature on, or a profile, hub key, steering or looser sandbox, makes it
    False."""
    if getattr(cc, 'text_only', False) is not True:
        return False
    loosened = (
        getattr(cc, 'profile', None)
        or getattr(cc, 'hub_turn', False)
        or getattr(cc, 'steer', False)
    )
    if loosened or getattr(cc, 'sandbox', None) != 'read-only':
        return False
    entries = [str(entry) for entry in getattr(cc, 'extra_config', None) or []]
    required = set(_text_only_switches())
    if not required.issubset(entries):
        return False
    # Nothing else may touch MCP, features or web search (in Codex the last `-c` for a key wins).
    touching = (
        entry for entry in entries if entry.startswith(('mcp_servers', 'features.', 'web_search'))
    )
    return all(entry in required for entry in touching)


def _post(loop, queue, item) -> None:
    """Hand one item from a worker thread to the asyncio queue of the turn."""
    asyncio.run_coroutine_threadsafe(queue.put(item), loop)


def _silence_message(kind: str, seconds: int) -> str:
    """The message when the watchdog stops a Codex process that went quiet for too long."""
    if kind == 'tool':
        return localefmt.chu(
            f'Tool chạy quá {seconds}s chưa xong - đã dừng để tránh treo server. (tăng '
            'NAOTA_CLAUDE_TOOL_TIMEOUT nếu tác vụ thật sự dài hơn, đặt 0 để bỏ hẳn trần)',
            f'A tool ran over {seconds}s without finishing - stopped to avoid hanging the server. '
            '(raise NAOTA_CLAUDE_TOOL_TIMEOUT if the job really takes longer, set 0 to remove the '
            'limit)',
        )
    if kind == 'dau':
        return localefmt.chu(
            f'Codex chưa trả lời gì sau {seconds}s - đã dừng để tránh treo server. Hay gặp khi '
            'hội thoại đã rất dài: lượt đầu phải nạp lại toàn bộ ngữ cảnh nên lâu. '
            'Mở hội thoại mới thường hết ngay. (NAOTA_CLAUDE_FIRST_TIMEOUT=0 để bỏ hẳn trần này)',
            f'Codex had not answered after {seconds}s - stopped to avoid hanging the server. Common '
            'when the conversation is very long: the first turn must reload the whole context, '
            'which is slow. A new conversation usually fixes it. (NAOTA_CLAUDE_FIRST_TIMEOUT=0 '
            'removes this limit)',
        )
    return localefmt.chu(
        f'Codex đang trả lời rồi im {seconds}s - đã dừng để tránh treo server. '
        '(NAOTA_CLAUDE_IDLE_TIMEOUT=0 để bỏ hẳn trần này)',
        f'Codex went silent for {seconds}s mid-answer - stopped to avoid hanging the server. '
        '(NAOTA_CLAUDE_IDLE_TIMEOUT=0 removes this limit)',
    )


_NO_CODEX = (
    'Không tìm thấy Codex CLI (cần ChatGPT login qua codex).',
    'Codex CLI not found (ChatGPT sign-in through codex is needed).',
)
_CODEX_QUIT_EARLY = (
    'Codex dừng giữa chừng, chưa trả lời và không báo lỗi. Thử gửi lại; vẫn vậy thì đổi model '
    'khác (model này có thể chưa dùng được với gói ChatGPT đang đăng nhập).',
    'Codex stopped before answering and reported no error. Send again; if it repeats, pick another '
    'model (this one may not be available on the ChatGPT plan signed in).',
)
_PLAN_EVENTS = ('item.started', 'item.updated', 'item.completed')


class CodexCLI:
    def __init__(
        self,
        cwd: str | None = None,
        tag: str = 'chat',
        model: str | None = None,
        instructions: str | None = None,
    ):
        self.cli_path: str | None = find_codex_cli()
        self.cwd: str = cwd or os.getcwd()
        self.tag: str = tag
        self.model: str | None = model  # gpt-5.5, gpt-5.4 ...
        self.instructions: str | None = instructions
        # Extra '-c key=value' overrides (for example more mcp_servers).
        self.extra_config: list[str] = []
        # Codex profile name (-p); NAOSO writes naota.config.toml to add its MCP servers.
        self.profile: str | None = None
        # The Codex thread_id; when set the turn runs `codex exec resume <id>`.
        self.session_id: str | None = None
        # Codex's sandbox. None = full access (the default, chat and workflows unchanged).
        # Background work sets 'read-only' / 'workspace-write' to match a loop's suggest/auto
        # level: Codex has NO per-call allowlist like Claude, so this is the only real fence.
        self.sandbox: str | None = None
        # The brain that receives images Codex draws (anh_codex). None = cwd. A Coding page session
        # has the repo as cwd, so its caller must set this or images land in the source tree.
        self.vault_root: str | None = None
        # 'http' / 'ws' forces the transport; None lets codex_transport() choose every turn.
        self.transport: str | None = None
        # True only when the profile's `naota` entry is the hub (main._apply_codex_hub): each query
        # then carries the current turn's key so hub hooks know who is talking (turn_context). Off
        # otherwise, because an override under mcp_servers.naota with no hub entry would leave a
        # broken half-entry.
        self.hub_turn: bool = False
        # True only on the main engine of a chat turn (web or chat channel, set by main.py): the turn
        # then runs on `codex app-server` and takes the owner's messages midway (codex_steer.py).
        self.steer: bool = False
        # Folder of an extra ChatGPT account (plan_accounts.use). None = account 1 (~/.codex).
        self.codex_home: str | None = None

    def is_available(self) -> bool:  # a Codex binary was found
        return isinstance(self.cli_path, str)

    def _turn_key(self) -> str | None:
        """This query's hub turn key. Built per query: one CodexCLI serves many turns (and several
        people of one group chat), so the key can never live in extra_config."""
        try:
            import turn_context

            return turn_context.codex_override()
        except Exception as exc:  # noqa: BLE001 - no key means "nobody", never a broken turn
            print(f'[codex] khoá lượt lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)
            return None

    def _build_args(self) -> list[str]:  # binary first
        """The argv of a new or resumed turn.

        Sandbox, approval, model, profile and config flags are GLOBAL Codex CLI flags. Some builds
        take them after ``exec``, but the one on the VPS rejects ``exec --ask-for-approval`` and
        exits 2, so every global flag goes before the subcommand to suit old and new builds."""
        if self.sandbox:
            argv = [self.cli_path, '--sandbox', self.sandbox, '--ask-for-approval', 'never']
        else:
            argv = [self.cli_path, '--dangerously-bypass-approvals-and-sandbox']
        for flag, value in (('-m', self.model), ('-p', self.profile)):
            if value:
                argv.extend((flag, value))
        overrides = list(self.extra_config or [])
        overrides.extend(codex_windows_sandbox_config(self.sandbox, self.codex_home))
        key = self._turn_key() if self.hub_turn else None
        overrides.extend([key] if key else [])
        if (self.transport or codex_transport()) == 'http':
            overrides.extend(codex_http_config())
        for override in overrides:
            argv.extend(('-c', override))
        argv.extend(('exec', '--json', '--skip-git-repo-check'))
        argv.extend(('resume', self.session_id) if self.session_id else ())
        argv.append('-')  # the prompt arrives on stdin
        return argv

    async def query(self, prompt: str) -> AsyncIterator[dict[str, object]]:
        steered = None
        if self.cli_path:
            import codex_steer

            if codex_steer.wanted(self):
                steered = codex_steer.run(self, prompt)
        if steered is not None:
            try:
                opening = await steered.__anext__()
            except StopAsyncIteration:
                return
            except codex_steer.Fallback:
                # app-server would not start: take the exec path below, as before.
                opening = None
            if opening is not None:
                try:
                    yield opening
                    async for event in steered:
                        yield event
                finally:
                    # Stop or an abandoned turn: close app-server now, not at garbage collection.
                    await steered.aclose()
                return
        async for event in self._query_exec(prompt):
            yield event

    def _run_process(self, argv, full_prompt, loop, queue, done_marker, exit_info) -> None:
        """Worker thread of one `codex exec` run: starts it, feeds the prompt, watches for silence and
        forwards every stdout line (or an `__error__` dict) to the turn's queue."""
        from claude_sdk_engine import tran_watchdog

        proc = None
        tinfo = {'timed_out': False}
        last = {'t': time.time()}
        # Three limits, None = unlimited. Same as the Claude SDK engine, defaults included: all three
        # are off, the 1 hour TOOL wait too; NAOTA_CLAUDE_TOOL_TIMEOUT brings it back.
        IDLE = tran_watchdog('NAOTA_CLAUDE_IDLE_TIMEOUT', '0')
        TOOL_IDLE = tran_watchdog('NAOTA_CLAUDE_TOOL_TIMEOUT', '0')
        FIRST_IDLE = tran_watchdog('NAOTA_CLAUDE_FIRST_TIMEOUT', '0')
        busy = {'n': 0}  # tool or command items started and not yet completed
        seen = {'dong_dau': False}  # has a first line arrived (decides which limit applies)
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cwd,
                text=True,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
                creationflags=flags,
                start_new_session=os.name != 'nt',
                env=_mark_env(codex_env(getattr(self, 'codex_home', None)), self.tag),
            )
            with _PROC_LOCK:
                _ACTIVE_PROCS[proc] = self.tag
            # Remember the pid (= the process group id) under the turn's tag: a group still alive
            # after the turn means Codex left a command running, and NAOSO takes it over
            # (tien_trinh_nen).
            with contextlib.suppress(Exception):
                import tien_trinh_nen

                tien_trinh_nen.ghi_nhom(self.tag, proc.pid)
            err_lines: list[str] = []
            stderr_reader = self._start_helpers(proc, full_prompt, err_lines)

            def _watchdog(p):
                while p.poll() is None:
                    if busy['n'] > 0:
                        limit, kind = TOOL_IDLE, 'tool'
                    elif seen['dong_dau']:
                        limit, kind = IDLE, 'im'
                    else:
                        limit, kind = FIRST_IDLE, 'dau'
                    # A None limit is switched off: let codex run, the user can press Stop and
                    # background work keeps its own wall-clock limit.
                    if limit and time.time() - last['t'] > limit:
                        tinfo['timed_out'] = True
                        _kill_tree(p)
                        _post(loop, queue, {'__error__': _silence_message(kind, int(limit))})
                        return
                    time.sleep(5.0)

            threading.Thread(target=_watchdog, args=(proc,), daemon=True).start()
            for raw in proc.stdout:
                last['t'] = time.time()
                seen['dong_dau'] = True  # text arrived: from here the short IDLE limit applies
                line = raw.strip()
                if not line:
                    continue
                # Count tool items still running so the watchdog widens its limit at the right time.
                is_tool = any(kind in line for kind in _CODEX_TOOL_ITEMS)
                if is_tool and '"item.started"' in line:
                    busy['n'] += 1
                elif is_tool and '"item.completed"' in line:
                    busy['n'] = max(0, busy['n'] - 1)
                _post(loop, queue, line)
            proc.wait()
            stderr_reader.join(timeout=2)
            code = exit_info['rc'] = proc.returncode
            # A non-zero exit is an error even with nothing on stderr (the chat used to show "(no
            # content returned)"). A process killed by a signal (Stop, a cancelled turn) stays quiet.
            failed = code not in (0, None) and not tinfo['timed_out']
            if failed and (err_lines or code > 0):
                text = codex_error_text(code, err_lines or ['(no output)'])
                _post(loop, queue, {'__error__': text})
        except Exception as exc:
            traceback.print_exc()
            _post(loop, queue, {'__error__': f'Codex subprocess: {type(exc).__name__}: {exc}'})
        finally:
            with contextlib.suppress(Exception):
                if proc is not None:
                    with _PROC_LOCK:
                        _ACTIVE_PROCS.pop(proc, None)
            _post(loop, queue, done_marker)

    @staticmethod
    def _start_helpers(proc, full_prompt, err_lines) -> threading.Thread:
        """Feed the prompt on stdin and collect stderr, each on a thread of its own; returns the
        stderr reader so the caller can wait for it."""

        def feed():
            with contextlib.suppress(Exception):
                proc.stdin.write(full_prompt)
                proc.stdin.close()

        def drain():
            for raw in proc.stderr:
                kept = raw.rstrip()
                if kept:
                    err_lines.append(kept)

        threading.Thread(target=feed, daemon=True).start()
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        return reader

    def _finish_text(self, messages, sandbox_dead, started_at) -> str:
        """The answer carried by a turn.completed event, with the sandbox note and Codex's own
        images."""
        answer = codex_answer_text(messages)
        # The explanation goes into the report itself. Without it the owner receives a long account
        # of the model's confusion, and nobody can tell the fix belongs to the container.
        if sandbox_dead:
            note = localefmt.chu(_NOTE_SANDBOX_HONG, _NOTE_SANDBOX_HONG_EN)
            answer = f'{answer}\n\n{note}' if answer else note
        # Images Codex draws with its own imagegen skill land in ~/.codex/generated_images, outside
        # the brain: copy them to attachments/ and embed them again so the chat and Telegram can show
        # them. Done here, every Codex path (chat, Telegram, workflows, background work) gets it.
        try:
            import anh_codex

            answer, _ = anh_codex.dua_anh_ve_brain(
                answer, self.session_id or '', started_at, self.vault_root or self.cwd
            )
        except Exception as exc:
            print(f'[anh codex] {type(exc).__name__}: {exc}', file=sys.stderr)
        return answer

    async def _query_exec(self, prompt: str) -> AsyncIterator[dict[str, object]]:
        if not self.cli_path:
            yield {'type': 'error', 'content': localefmt.chu(*_NO_CODEX)}
            return
        resuming = bool(self.session_id)
        started_at = time.time()
        argv = self._build_args()
        # `codex exec` takes no separate system prompt, so the instructions (the agent's role) go at
        # the top of the prompt. The prompt goes in on STDIN (positional "-") rather than argv, which
        # avoids Windows' 32767 character command line limit (WinError 206 on a long paste).
        full_prompt = f'{self.instructions.strip()}\n\n{prompt}' if self.instructions else prompt
        event_loop = asyncio.get_running_loop()
        inbox: asyncio.Queue = asyncio.Queue()
        done_marker = object()
        exit_info = {'rc': None}  # the process's exit code, read when the stream ends
        threading.Thread(
            target=self._run_process,
            args=(argv, full_prompt, event_loop, inbox, done_marker, exit_info),
            daemon=True,
        ).start()

        def failure(message: str) -> dict:
            lost = resuming and _looks_like_codex_resume_error(message)
            return {'type': 'error', 'content': message, 'resume_failed': lost}

        messages = []  # this turn's agent messages, joined into the answer at the end
        sandbox_dead = False
        # 2026-11-16: each agent message is its own paragraph in the live chat, as on the app-server
        # path (codex_steer); they used to arrive glued together ("...xong.Bước tiếp...").
        import text_breaks

        para = text_breaks.Joiner()
        settled = False  # the turn finished or failed: it has an outcome
        while True:
            entry = await inbox.get()
            if entry is done_marker:
                if not settled and (exit_info['rc'] or 0) >= 0:
                    # Codex left without ending the turn and without an error (exit 0 before the end
                    # event): say so rather than leave an empty bubble.
                    yield {'type': 'error', 'content': localefmt.chu(*_CODEX_QUIT_EARLY)}
                break
            if isinstance(entry, dict) and '__error__' in entry:
                settled = True
                # An error only on stderr (Codex quit before any JSON event) can still be a lost
                # rollout: flag it so the caller rebuilds context from history, like the JSON branch.
                yield failure(entry['__error__'])
                continue
            # Checked on the RAW line: command output is spread over item shapes that differ between
            # CLI builds, while bwrap's trace always passes here verbatim.
            if not sandbox_dead and isinstance(entry, str) and _SANDBOX_HONG.search(entry):
                sandbox_dead = True
                print(
                    '[codex sandbox] rào riêng của Codex không khởi động được '
                    f'(sandbox={self.sandbox or "bypass"}) - xem _NOTE_SANDBOX_HONG',
                    file=sys.stderr,
                )
            try:
                record = json.loads(entry)
            except json.JSONDecodeError:
                continue
            kind = record.get('type')
            it = record.get('item') or {}
            if kind == 'turn.completed':
                settled = True
                usage = record.get('usage') or {}
                yield {
                    'type': 'final',
                    'content': self._finish_text(messages, sandbox_dead, started_at),
                    'session_id': self.session_id,
                    # Codex already counts cached_input_tokens inside input_tokens.
                    'tokens_in': usage.get('input_tokens') or 0,
                    'tokens_cache_read': usage.get('cached_input_tokens') or 0,
                    'tokens_out': usage.get('output_tokens') or 0,
                }
            elif kind == 'thread.started':
                new_thread = record.get('thread_id') or ''
                if new_thread:
                    self.session_id = new_thread
                    # Sent at once so the caller saves it even if the turn breaks off midway.
                    yield {'type': 'session', 'session_id': new_thread}
            elif kind in _PLAN_EVENTS and it.get('type') == 'todo_list':
                # Codex's plan for this turn (update_plan). Every update carries the whole list and
                # the chat draws it as a checklist (turn_plan.py); it used to be dropped.
                yield {'type': 'tool_call', 'name': 'todo_list', 'item': it}
            elif kind == 'item.started':
                # Codex reports when a step STARTS (measured on Codex 0.160: a 5 second `ping` had
                # item.started at 8.8 s and item.completed at 14 s). NAOSO used to hear only
                # item.completed, so the chat sat silent through a long command and looked hung.
                # `progress` shows the running step at once; a place that does not know this kind
                # ignores it, and the `tool_call` on completion is unchanged.
                if it.get('type') in _CODEX_TOOL_ITEMS:
                    codex_mark_step(messages)
                    step = _codex_tool_name(it)
                    yield {
                        'type': 'progress',
                        'name': step,
                        'item': it,
                        'id': str(it.get('id') or ''),
                    }
            elif kind == 'item.completed':
                for event in self._completed_item(it, messages, para):
                    yield event
            elif kind in ('error', 'stream.error') and la_thong_bao_ket_noi_lai(
                record.get('message')
            ):
                # "Reconnecting... 2/5 (...)": Codex is retrying and the turn has NOT failed. Shown as
                # an error, the user saw five red bubbles for one turn that still answered. A broken
                # WebSocket is remembered so the next turn goes straight to HTTPS (codex_transport).
                yield self._retry_event(record.get('message'))
            elif kind in ('error', 'turn.failed', 'thread.error', 'stream.error'):
                settled = True
                nested = record.get('error') or {}
                reason = record.get('message') or nested.get('message') or json.dumps(record)[:200]
                event = failure(str(reason))
                event['content'] = f'Codex: {reason}'
                yield event

    @staticmethod
    def _retry_event(message) -> dict:
        text = str(message or '')
        if 'websocket' in text.lower():
            ghi_codex_ws_hong(text)
        return {'type': 'retry', 'content': text}

    def _completed_item(self, it: dict, messages: list, shown):
        """Yield the events for one `item.completed`."""
        kind = it.get('type')
        if kind in ('context_compaction', 'contextCompaction'):
            # Codex summarised the thread, so earlier tool results may be gone (tool_result_reuse).
            import tool_result_reuse

            tool_result_reuse.forget_current_turn()
        if kind == 'agent_message':
            # OpenAI's internal citation marks come off BEFORE the text goes anywhere. Left in, those
            # three invisible characters show as boxes mid-answer AND go into the history, where the
            # next turn reads "turn4view0" as a real source to cite again.
            text = engine.strip_provider_markers(it.get('text') or '')
            if text.strip():
                # Streamed live as before; only the `final` answer drops lead-ins (codex_answer_text).
                messages.append({'text': text, 'phase': it.get('phase')})
                shown.tool()  # a new message: a new paragraph after earlier text
                yield {'type': 'text', 'content': shown.text(text)}
        elif kind in _CODEX_TOOL_ITEMS:
            codex_mark_step(messages)
            # The RAW `item` goes along. Codex has no normalised file_path field like Claude: paths
            # are spread over changes[]/arguments/command depending on the item, and the shape moves
            # between CLI builds, so the caller digs them out (channel_context
            # .candidate_paths_from_tool, tool_label.chi_tiet for the command) instead of this layer
            # guessing one fixed shape.
            step = _codex_tool_name(it)
            yield {'type': 'tool_call', 'name': step, 'item': it, 'id': str(it.get('id') or '')}
        elif kind == 'error' and la_thong_bao_ket_noi_lai(it.get('message')):
            # The same notice as the `error` event branch, in item form (some CLI builds print
            # warnings as items). Never shown as a tool step.
            yield self._retry_event(it.get('message'))
        elif kind:
            if kind == 'file_change':
                codex_mark_step(messages)
            # Any other item (a file patch, say) is NOT drawn as a tool call, to keep the chat quiet,
            # but its payload still goes up so the caller can find the file paths just written.
            yield {'type': 'item', 'item': it}
