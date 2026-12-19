"""Locate git, and install it when the machine has none.

Background: the GitHub card on the Connections page once only said that git was missing, so a
Windows owner could connect GitHub yet never clone. The owner asked for git to be checked (and
installed if needed) before connecting, so the card's Connect button now comes through here.

Public calls:
    find()     path of a working git, or "". It also looks in the folders installers write to,
               because a server started before git was installed keeps its old PATH. A git
               found that way has its folder prepended to os.environ["PATH"], so later git
               calls from this process and its children find it as well.
    plan()     the unattended install methods for this machine, best first:
                 Windows  winget with user scope, then the official Git for Windows installer
                          with /CURRENTUSER (the same order as packaging/windows/bootstrap.ps1);
                          neither needs admin rights.
                 macOS    Homebrew if present, then Apple's developer tools: `xcode-select
                          --install` shows Apple's dialog and Naota waits for the owner to
                          press Install.
                 Linux    the distro package manager, only as root (Docker, most VPS) or with
                          password-less sudo.
               An empty plan means Naota cannot install here; manual() gives the command.
    start()    runs the plan on a background thread (installs take minutes); state() is what
               the dashboard polls.

On macOS /usr/bin/git is a stub that opens Apple's install dialog when run. That path therefore
counts as git only when `xcode-select -p` reports the developer tools, and it is never executed
as a probe.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import localefmt
import winproc

# A package manager on a slow connection can take minutes; beyond this the step has failed.
INSTALL_TIMEOUT = 20 * 60
# Time allowed for the owner to accept Apple's dialog and for the download behind it.
XCODE_WAIT = 30 * 60
XCODE_POLL = 5
GFW_LATEST = 'https://api.github.com/repos/git-for-windows/git/releases/latest'
# The real installer weighs around 65 MB; a file below this is an error page.
MIN_INSTALLER_BYTES = 20 * 1024 * 1024
MANUAL_URL = 'https://git-scm.com/downloads'

LINUX_INSTALL: dict[str, list[str]] = {
    'apt-get': ['apt-get', 'install', '-y', 'git'],
    'dnf': ['dnf', 'install', '-y', 'git'],
    'yum': ['yum', 'install', '-y', 'git'],
    'apk': ['apk', 'add', '--no-cache', 'git'],
    'pacman': ['pacman', '-S', '--noconfirm', '--needed', 'git'],
    'zypper': ['zypper', '--non-interactive', 'install', 'git'],
}

_WINDOWS_ENV_KEYS = (
    'Environment',
    r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment',
)
_MAC_DIRS = ['/opt/homebrew/bin', '/usr/local/bin', '/Library/Developer/CommandLineTools/usr/bin']
_SILENT_INSTALLER_FLAGS = [
    '/VERYSILENT',
    '/NORESTART',
    '/NOCANCEL',
    '/SP-',
    '/SUPPRESSMSGBOXES',
    '/CURRENTUSER',
]
_UA = {'User-Agent': 'naota'}

_LOCK = threading.Lock()
_JOB: dict[str, Any] = {
    'install': 'idle',
    'method': '',
    'wait_user': False,
    'error': '',
    'version': '',
    'started': 0.0,
}
# Only a positive answer is remembered: the tools can appear later, they do not vanish.
_tools_seen = {'ok': False}


class _Fail(Exception):
    """An install step failed. The text is the tool's own last output line, not translated."""


def _quiet_run(argv, **options):
    """subprocess.run with no console window and no stdin, capturing output."""
    return subprocess.run(
        argv,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        creationflags=winproc.no_window(),
        **options,
    )


def _probe(argv, **options):
    """Run a quick check command; None when it could not be run or timed out."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return _quiet_run(argv, **options)
    return None


# ---- Locating git ----


def _windows_registry():
    """The winreg module on Windows, None anywhere else."""
    if os.name != 'nt':
        return None
    try:
        import winreg
    except ImportError:
        return None
    return winreg


def _windows_path_entries() -> list[str]:
    """PATH entries a brand-new Windows process would get (user, then machine) from the registry.

    An installer that ran after this server started updated these, not our os.environ.
    """
    winreg = _windows_registry()
    if winreg is None:
        return []
    hives = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    entries: list[str] = []
    for hive, key_path in zip(hives, _WINDOWS_ENV_KEYS):
        try:
            with winreg.OpenKey(hive, key_path) as key:
                value = winreg.QueryValueEx(key, 'Path')[0]
        except OSError:
            continue
        for piece in str(value or '').split(';'):
            if piece.strip():
                entries.append(os.path.expandvars(piece).strip())
    return entries


def _candidate_dirs() -> list[str]:
    """Folders where installers put git, which the PATH of this process may not include."""
    if os.name == 'nt':
        local = os.environ.get('LOCALAPPDATA')
        roots = [
            os.environ.get('ProgramW6432'),
            os.environ.get('ProgramFiles'),
            os.environ.get('ProgramFiles(x86)'),
            os.path.join(local, 'Programs') if local else None,
        ]
        git_dirs = [os.path.join(root, 'Git', 'cmd') for root in roots if root]
        return git_dirs + _windows_path_entries()
    if sys.platform == 'darwin':
        return _MAC_DIRS + ['/usr/bin']
    return ['/usr/bin', '/usr/local/bin', '/bin']


def _dev_tools_installed() -> bool:
    """True when Apple's developer tools exist, which makes /usr/bin/git real. Never runs git."""
    if not _tools_seen['ok']:
        answer = _probe(['xcode-select', '-p'], text=True, timeout=10)
        folder = '' if answer is None else (answer.stdout or '').strip()
        _tools_seen['ok'] = bool(folder) and answer.returncode == 0 and os.path.isdir(folder)
    return _tools_seen['ok']


def _is_real_git(candidate: str) -> bool:
    if sys.platform == 'darwin' and os.path.realpath(candidate) == '/usr/bin/git':
        return _dev_tools_installed()
    return os.path.isfile(candidate)


def _prepend_to_path(folder: str) -> None:
    entries = [entry for entry in os.environ.get('PATH', '').split(os.pathsep) if entry]
    known = {os.path.normcase(entry) for entry in entries}
    if os.path.normcase(folder) not in known:
        os.environ['PATH'] = os.pathsep.join([folder, *entries])


def find() -> str:
    """Path of a usable git, or "". Only a PATH lookup and file checks; git is not started."""
    on_path = shutil.which('git')
    if on_path and _is_real_git(on_path):
        return on_path
    binary = 'git.exe' if os.name == 'nt' else 'git'
    for place in _candidate_dirs():
        candidate = os.path.join(place, binary)
        if os.path.isfile(candidate) and _is_real_git(candidate):
            _prepend_to_path(place)
            return candidate
    return ''


def available() -> bool:
    return bool(find())


def version(path: str = '') -> str:
    """Version from `git --version` (e.g. "2.47.0.windows.2"), or "" if it does not look like git."""
    git = path or find()
    if not git:
        return ''
    answer = _probe([git, '--version'], text=True, encoding='utf-8', errors='replace', timeout=20)
    if answer is None:
        return ''
    found = re.match(r'\s*git version\s+(\S+)', answer.stdout or '')
    return found.group(1) if found else ''


# ---- Choosing an install method ----


def _is_root() -> bool:
    geteuid = getattr(os, 'geteuid', None)
    return geteuid is not None and geteuid() == 0


def _sudo_without_password() -> bool:
    """sudo that needs no password; Naota must never hang on a prompt nobody sees."""
    if not shutil.which('sudo'):
        return False
    answer = _probe(['sudo', '-n', 'true'], timeout=10)
    return answer is not None and answer.returncode == 0


def _linux_package_manager() -> str:
    return next((manager for manager in LINUX_INSTALL if shutil.which(manager)), '')


def _brew_path() -> str:
    spots = (shutil.which('brew'), '/opt/homebrew/bin/brew', '/usr/local/bin/brew')
    return next((spot for spot in spots if spot and os.path.isfile(spot)), '')


def plan() -> list[str]:
    """Install methods worth trying here, best first; [] when Naota cannot install git alone."""
    if os.name == 'nt':
        methods = ['winget'] if shutil.which('winget') else []
        return methods + ['installer']
    if sys.platform == 'darwin':
        # brew will not run as root.
        methods = ['brew'] if _brew_path() and not _is_root() else []
        return methods + ['xcode']
    manager = _linux_package_manager()
    if not manager or not (_is_root() or _sudo_without_password()):
        return []
    return [manager]


def manual() -> str:
    """What to type by hand when Naota cannot install git on its own."""
    if os.name == 'nt':
        return 'winget install -e --id Git.Git'
    if sys.platform == 'darwin':
        return 'xcode-select --install'
    words = LINUX_INSTALL[_linux_package_manager() or 'apt-get']
    return 'sudo ' + ' '.join(words)


# ---- Install steps ----


def _tail(text: str) -> str:
    """Final meaningful line of installer output. Progress bars redraw with \\r, so split there."""
    meaningful = [
        piece.strip()
        for piece in re.split(r'[\r\n]+', str(text or ''))
        if piece.strip() and re.search(r'[A-Za-z]{3}', piece.strip())
    ]
    return meaningful[-1][:300] if meaningful else ''


def _run(argv: list[str], timeout: int = INSTALL_TIMEOUT, env: dict | None = None):
    """Run one install command; return (exit code, stdout + stderr). Raises _Fail."""
    try:
        done = _quiet_run(
            argv, text=True, encoding='utf-8', errors='replace', timeout=timeout, env=env
        )
    except FileNotFoundError:
        raise _Fail(f'{argv[0]}: not found')
    except subprocess.TimeoutExpired:
        raise _Fail(f'{os.path.basename(argv[0])} ran over {timeout} s and was stopped')
    return done.returncode, f'{done.stdout or ""}\n{done.stderr or ""}'


def _check(code: int, output: str, label: str) -> None:
    """A non-zero exit is only a failure when git still cannot be found afterwards."""
    if code != 0 and not find():
        raise _Fail(_tail(output) or f'{label} exit {code}')


def _via_winget() -> None:
    # User scope avoids admin rights and a UAC prompt the owner might never see. winget exits
    # non-zero for "already installed" too, so success is judged by find(), not the exit code.
    command = [shutil.which('winget') or 'winget', 'install', '-e', '--id', 'Git.Git']
    command += ['--scope', 'user', '--silent']
    command += ['--accept-source-agreements', '--accept-package-agreements']
    _check(*_run(command), 'winget')


def pick_asset(assets: list[dict[str, Any]], machine: str = '') -> dict[str, Any] | None:
    """The Git for Windows setup .exe for this CPU among release assets (skips portable/MinGit)."""
    arch = (machine or platform.machine() or '').lower()
    flavour = 'arm64' if arch in ('arm64', 'aarch64') else '64-bit'
    wanted = re.compile(rf'^Git-[0-9.]+-{re.escape(flavour)}\.exe$')
    return next((item for item in assets or [] if wanted.match(str(item.get('name') or ''))), None)


def _latest_installer_asset(httpx) -> dict:
    headers = {'Accept': 'application/vnd.github+json', **_UA}
    try:
        reply = httpx.get(GFW_LATEST, headers=headers, timeout=60, follow_redirects=True)
        reply.raise_for_status()
        asset = pick_asset(reply.json().get('assets') or [])
    except Exception as exc:  # noqa: BLE001 - network or JSON trouble becomes one readable failure
        raise _Fail(f'git-for-windows release: {exc}')
    if not asset:
        raise _Fail('git-for-windows release: no installer for this CPU')
    return asset


def _download(httpx, url: str, target: Path) -> str:
    """Stream url into target and return the file's sha256 hex digest."""
    hasher = hashlib.sha256()
    with httpx.stream('GET', url, headers=_UA, timeout=120, follow_redirects=True) as reply:
        reply.raise_for_status()
        with open(target, 'wb') as sink:
            for block in reply.iter_bytes(1 << 16):
                sink.write(block)
                hasher.update(block)
    return hasher.hexdigest()


def _via_official_installer() -> None:
    """Git for Windows from its GitHub release, silent, per user (%LOCALAPPDATA%\\Programs\\Git)."""
    import httpx

    import config as cfgmod

    asset = _latest_installer_asset(httpx)
    cache = Path(cfgmod.STATE_DIR) / 'cache' / 'git-installer'
    cache.mkdir(parents=True, exist_ok=True)
    setup_exe = cache / str(asset['name'])
    try:
        checksum = _download(httpx, str(asset['browser_download_url']), setup_exe)
        if setup_exe.stat().st_size < MIN_INSTALLER_BYTES:
            raise _Fail('git installer download too small')
        published = str(asset.get('digest') or '')
        if published.startswith('sha256:') and published[7:].lower() != checksum:
            raise _Fail('git installer checksum does not match the release')
        _check(*_run([str(setup_exe), *_SILENT_INSTALLER_FLAGS]), 'git installer')
    except _Fail:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _Fail(f'git installer: {exc}')
    finally:
        with contextlib.suppress(OSError):
            setup_exe.unlink()


def _via_brew() -> None:
    quiet_env = dict(os.environ, NONINTERACTIVE='1', HOMEBREW_NO_ENV_HINTS='1')
    _check(*_run([_brew_path(), 'install', 'git'], env=quiet_env), 'brew')


def _via_xcode() -> None:
    """Show Apple's developer tools dialog, then wait for the owner to accept and the download."""
    code, output = _run(['xcode-select', '--install'], timeout=60)
    if code != 0 and 'already installed' not in output.lower():
        raise _Fail(_tail(output) or f'xcode-select exit {code}')
    _set(wait_user=True)
    give_up_at = time.time() + XCODE_WAIT
    while time.time() < give_up_at:
        if find():
            return
        time.sleep(XCODE_POLL)
    raise _Fail('Apple developer tools were not installed in time')


def _install_linux(pm: str) -> None:
    prefix = [] if _is_root() else ['sudo', '-n']
    apt_env = dict(os.environ, DEBIAN_FRONTEND='noninteractive')
    command = prefix + LINUX_INSTALL[pm]
    code, output = _run(command, env=apt_env)
    if code != 0 and pm == 'apt-get':
        # New containers and VPS images often ship without package lists.
        _run(prefix + ['apt-get', 'update'], env=apt_env)
        code, output = _run(command, env=apt_env)
    _check(code, output, pm)


_STEPS: dict[str, Callable[[], None]] = {
    'winget': _via_winget,
    'installer': _via_official_installer,
    'brew': _via_brew,
    'xcode': _via_xcode,
}


def _runner(method: str) -> Callable[[], None]:
    if method not in LINUX_INSTALL:
        return _STEPS[method]
    return functools.partial(_install_linux, method)


# ---- Background install job ----


def _set(**changes: Any) -> None:
    with _LOCK:
        _JOB.update(changes)


def _try_methods(order: list[str]) -> None:
    reason = ''
    for method in order:
        _set(method=method, wait_user=False)
        try:
            _runner(method)()
        except _Fail as exc:
            reason = str(exc)
            continue
        except Exception as exc:  # noqa: BLE001 - a broken step must not leave the job stuck
            reason = f'{method}: {exc}'
            continue
        git = find()
        if git:
            _set(install='ok', version=version(git), wait_user=False, error='')
            return
        reason = f'{method}: git still not found after the install'
    _set(install='failed', wait_user=False, error=reason or 'unknown')


def _worker(order: list[str]) -> None:
    try:
        _try_methods(order)
    except Exception as exc:  # noqa: BLE001
        _set(install='failed', wait_user=False, error=str(exc))


def _launch(order: list[str]) -> None:
    """Start the worker thread for order unless an install is already running."""
    with _LOCK:
        if not order or _JOB['install'] == 'installing':
            return
        _JOB.update(
            install='installing',
            method=order[0],
            wait_user=False,
            error='',
            version='',
            started=time.time(),
        )
        threading.Thread(target=_worker, args=(order,), name='git-install', daemon=True).start()


def start() -> dict[str, Any]:
    """Begin installing git unless it is present or an install is running. Returns state()."""
    if not available():
        _launch(plan())
    return state()


def state() -> dict[str, Any]:
    """Dashboard view. `install` is idle, installing, ok or failed (this process's last try)."""
    git = find()
    with _LOCK:
        snapshot = dict(_JOB)
    running = snapshot['install'] == 'installing'
    view: dict[str, Any] = {
        'has_git': bool(git),
        'install': snapshot['install'],
        'method': snapshot['method'],
        'wait_user': bool(snapshot['wait_user']) and running,
        'version': snapshot['version'],
        'manual': manual(),
        'manual_url': MANUAL_URL,
        'error': '',
    }
    # plan() is only asked while git is missing, because on Linux it may run `sudo -n true`.
    view['can_install'] = True if git else (running or bool(plan()))
    if snapshot['install'] == 'failed' and not git:
        view['error'] = localefmt.chu(
            'Chưa cài được git: {d}', 'Could not install git: {d}', d=snapshot['error']
        )
    return view
