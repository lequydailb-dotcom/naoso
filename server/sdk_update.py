"""Daily self-update of the Claude Agent SDK, the Python package Naota uses to drive Claude Code.

Added 2026-11-10. Claude Code updates itself every day (claude_update.py), but the
`claude-agent-sdk` package that speaks to it only changed when a Naota release edited
`requirements.txt`. The two drifted apart, and SDK fixes (CVE-2026-96620, fixed in 0.2.121, is
what prompted this) sat waiting for someone to bump a number by hand.

Once a day, behind the same switch as the Claude Code update (Models page, or
NAOTA_CLAUDE_AUTO_UPDATE=0), this module asks PyPI for a newer release and installs it. That puts
a package from the Internet into the server's own environment, so each step has a fence:

- Same series only. An installed `X.Y.*` may move to a newer `X.Y.*`, never to the next minor,
  since that is where the SDK changes its interface. `requirements.txt` has the same ceiling.
- Cooled down. A release qualifies only COOLDOWN_S after its upload, and never when yanked or a
  pre-release, so a bad upload can be withdrawn before any Naota picks it up.
- Nothing else moves. pip runs with a constraints file made of every exact pin in
  `requirements.txt`; a release that wants another fastapi or starlette fails to install
  instead of pulling them along.
- Proven before it stays. A fresh Python process imports the new package and builds real engine
  options through Naota's own `claude_sdk_engine`. On failure the previous version is put back
  and the bad one is remembered, so it is not retried tomorrow.

The running server keeps the version it imported at start; the new one takes effect at the next
restart, and `status()` reports that. The Docker image is not touched here (its packages belong
to root and come with every image), just like Claude Code itself."""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import time
from contextlib import suppress
from importlib import invalidate_caches, metadata
from pathlib import Path
from subprocess import DEVNULL, TimeoutExpired
from subprocess import run as run_process
from tempfile import mkstemp
from urllib.request import Request, urlopen

import claude_update
import config
import deploy_info
import localefmt
import winproc

PACKAGE = 'claude-agent-sdk'
PYPI_URL = 'https://pypi.org/pypi/claude-agent-sdk/json'
PERIOD_S = 86400  # one day between two checks
COOLDOWN_S = 3 * PERIOD_S  # a release must be this old before it is taken
_STATE_FILE = 'sdk-update.json'
# Plain release numbers only: no rc, dev, post or local segment.
_VERSION_RE = re.compile(r'^\d+(\.\d+){1,3}$')
_PIN_NAME = r'[A-Za-z0-9_.\-]+'
_REQ_PIN_RE = re.compile(rf'^\s*({_PIN_NAME})(\[[^\]]*\])?\s*==\s*({_PIN_NAME})\s*(?:#.*)?$')
_MAX_BAD = 20  # failed releases remembered, newest kept
_LIVE_KEYS = ('installed', 'loaded', 'restart_needed')  # computed on read, never stored
_PIP_TIMEOUT_S = 900
_SMOKE_TIMEOUT_S = 180
_TAIL_CHARS = 300
_SMOKE_PREFIX = 'SMOKE-OK '
_SERVER_DIR = Path(__file__).resolve().parent

# What a fresh interpreter has to manage with the new package before Naota keeps it: import
# every SDK name the server uses, then build engine options through Naota's own engine module,
# the code that will really run on top of it.
_SMOKE = """
from sys import argv, exit, path

server_dir = argv[1]
path.insert(0, server_dir)
import claude_agent_sdk as sdk_package
from claude_agent_sdk import (
    AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher, PermissionResultAllow,
    PermissionResultDeny, ResultMessage, StreamEvent, SystemMessage, TextBlock, ToolResultBlock,
    ToolUseBlock, UserMessage, create_sdk_mcp_server, tool,
)

required = {
    "allowed_tools", "can_use_tool", "cwd", "disallowed_tools", "hooks", "mcp_servers",
    "permission_mode", "resume", "system_prompt",
}
lost = sorted(required - set(getattr(ClaudeAgentOptions, "__dataclass_fields__", {})))
if lost:
    exit("ClaudeAgentOptions lost fields: " + ", ".join(lost))

import claude_sdk_engine

if not getattr(claude_sdk_engine, "_SDK_OK", False):
    exit("claude_sdk_engine does not accept this SDK")
engine = claude_sdk_engine.ClaudeSDK(
    system_prompt="smoke", cwd=server_dir, tag="sdk-smoke", allowed_tools=["Read"]
)
if engine._options() is None:
    exit("engine built no options")
print(f"SMOKE-OK {sdk_package.__version__}")"""


def _state_file() -> Path:
    return Path(config.STATE_DIR) / _STATE_FILE


def _stored() -> dict:
    """The saved state file; {} when it is missing, unreadable or empty. May return a non-dict
    when the file holds some other JSON value."""
    with suppress(Exception):
        return json.loads(_state_file().read_text(encoding='utf-8')) or {}
    return {}


def status() -> dict:
    """The last stored attempt, plus what is installed on disk and loaded in memory. Never raises."""
    record = _stored()
    if not isinstance(record, dict):
        record = {}
    on_disk, in_memory = installed(), loaded()
    record['installed'] = on_disk
    record['loaded'] = in_memory
    record['restart_needed'] = bool(on_disk and in_memory and on_disk != in_memory)
    return record


def _save(record: dict) -> None:
    durable = {name: value for name, value in record.items() if name not in _LIVE_KEYS}
    with suppress(Exception):
        target = _state_file()
        target.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(durable, ensure_ascii=False, indent=2)
        target.write_text(body, encoding='utf-8', newline='\n')


def installed() -> str:
    """The version on disk, i.e. what the next start will import."""
    version = ''
    with suppress(Exception):
        invalidate_caches()
        version = metadata.version(PACKAGE)
    return version


def loaded() -> str:
    """The version this process imported, or "" while the SDK has not been imported."""
    module = sys.modules.get('claude_agent_sdk')
    if not module:
        return ''
    return str(getattr(module, '__version__', '') or '')


def enabled(cfg: dict | None = None) -> bool:
    """Shares the daily Claude Code update switch: one choice for the owner, one env var for ops."""
    return claude_update.bat(cfg)


def due(now: float | None = None) -> bool:
    moment = time.time() if now is None else now
    last_run = 0.0
    with suppress(Exception):
        last_run = float(_stored().get('ts') or 0)
    return moment - last_run >= PERIOD_S


def _release_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split('.')))


def _uploaded_at(file_info: dict) -> float:
    """Upload time of one release file as a Unix timestamp; 0.0 when absent or unparsable."""
    stamp = str(file_info.get('upload_time_iso_8601') or file_info.get('upload_time') or '')
    seconds = 0.0
    with suppress(ValueError):
        when = datetime.datetime.fromisoformat(stamp.replace('Z', '+00:00')) if stamp else None
        if when is not None:
            aware = when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)
            seconds = aware.timestamp()
    return seconds


def _python_fits(files: list, python=None) -> bool:
    """Whether every `requires_python` the release declares admits the target interpreter."""
    target = python or '.'.join(str(part) for part in sys.version_info[:3])
    declared = {str(f.get('requires_python') or '') for f in files if isinstance(f, dict)} - {''}
    fits = not declared
    with suppress(Exception):
        from packaging.specifiers import SpecifierSet

        fits = fits or all(
            SpecifierSet(spec).contains(target, prereleases=True) for spec in declared
        )
    return fits


def _eligible(version, files, current: tuple, now: float, bad, python) -> bool:
    """One release passes every fence: plain number, not marked bad, same series and newer, no
    yanked file, cooled down, and installable on this Python."""
    plain = bool(_VERSION_RE.match(str(version)))
    if not plain or version in bad or not (isinstance(files, list) and files):
        return False
    candidate = _release_key(version)
    if candidate[:2] != current[:2] or candidate <= current:
        return False
    entries = [f for f in files if isinstance(f, dict)]
    if any(f.get('yanked') for f in entries):
        return False
    uploaded = max(map(_uploaded_at, entries), default=0.0)
    cooled = bool(uploaded) and now - uploaded >= COOLDOWN_S
    return cooled and _python_fits(files, python)


def pick(current: str, releases: dict, now: float | None = None, bad=(), python=None) -> str:
    """The version to move to, or "" to stay put. Pure: `releases` is the `releases` object of
    PyPI's JSON answer."""
    if not _VERSION_RE.match(current or ''):
        return ''
    moment = time.time() if now is None else now
    base = _release_key(current)
    winners = [
        version
        for version, files in (releases or {}).items()
        if _eligible(version, files, base, moment, bad, python)
    ]
    # max() keeps the first of equal keys, like a strict "greater than" scan would.
    return max(winners, key=_release_key, default='')


def _pypi_releases() -> dict:
    request = Request(PYPI_URL, headers={'Accept': 'application/json', 'User-Agent': 'naota'})
    with urlopen(request, timeout=30) as reply:  # noqa: S310 - fixed https URL
        if reply.status != 200:
            raise OSError(f'PyPI answered {reply.status}')
        payload = json.loads(reply.read(20_000_000).decode('utf-8'))
    releases = payload.get('releases') if isinstance(payload, dict) else None
    if isinstance(releases, dict):
        return releases
    raise ValueError('PyPI answer has no releases')


def requirements_path() -> Path:
    return _SERVER_DIR.parent / 'requirements.txt'


def constraints_text(req_text: str) -> str:
    """Each exact pin of requirements.txt except the SDK itself, as `name==version` lines."""
    pins = []
    for found in map(_REQ_PIN_RE.match, (req_text or '').splitlines()):
        name, version = (found.group(1), found.group(3)) if found else ('', '')
        if name and name.lower().replace('_', '-') != PACKAGE:
            pins.append(f'{name}=={version}')
    return ''.join(f'{pin}\n' for pin in pins)


def _run_quiet(command: list, timeout: int):
    quiet = {
        'PYTHONDONTWRITEBYTECODE': '1',
        'PIP_DISABLE_PIP_VERSION_CHECK': '1',
        'PIP_NO_INPUT': '1',
    }
    return run_process(
        command,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        env={**os.environ, **quiet},
        stdin=DEVNULL,
        creationflags=winproc.no_window(),
    )


def _last_line(text: str, fallback: str = '') -> str:
    """The last non-blank line of `text` (or `fallback`), capped for storage."""
    lines = [line for line in text.splitlines() if line.strip()]
    return (lines[-1] if lines else fallback)[:_TAIL_CHARS]


def _pip_install(version: str, constraints: str) -> tuple[bool, str]:
    """Install `version` under `constraints`; returns success and pip's final output line."""
    handle, pin_file = mkstemp(prefix='naota-sdk-constraints-', suffix='.txt')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            out.write(constraints)
        command = [sys.executable, '-m', 'pip', 'install', '--quiet', f'{PACKAGE}=={version}']
        if constraints.strip():
            command.extend(['-c', pin_file])
        done = _run_quiet(command, _PIP_TIMEOUT_S)
        return done.returncode == 0, _last_line((done.stdout or '') + (done.stderr or ''))
    except TimeoutExpired:
        return False, 'pip did not finish in 15 minutes'
    except Exception as exc:  # noqa: BLE001
        return False, f'{type(exc).__name__}: {exc}'
    finally:
        with suppress(OSError):
            os.unlink(pin_file)


def _smoke(version: str) -> tuple[bool, str]:
    """(ok, reason when not). A fresh interpreter imports what is on disk now, not what this
    server loaded at start."""
    try:
        done = _run_quiet([sys.executable, '-c', _SMOKE, str(_SERVER_DIR)], _SMOKE_TIMEOUT_S)
    except TimeoutExpired:
        return False, 'the check did not finish in 3 minutes'
    except Exception as exc:  # noqa: BLE001
        return False, f'{type(exc).__name__}: {exc}'
    printed = (done.stdout or '').strip().splitlines()
    if done.returncode == 0 and printed and printed[-1] == _SMOKE_PREFIX + version:
        return True, ''
    combined = f'{done.stderr or ""}\n{done.stdout or ""}'
    return False, _last_line(combined, f'exit code {done.returncode}')


def _finish(result: dict) -> dict:
    _save(result)
    return result


def _install_checked(target: str, constraints: str, pip_install, smoke) -> tuple:
    """(ok, why not): pip first, then the smoke check on what pip installed."""
    installed_ok, reason = pip_install(target, constraints)
    if not installed_ok:
        return False, reason
    passed, reason = smoke(target)
    if passed:
        return True, reason
    lead = localefmt.chu('Bản mới không qua bước chạy thử: ', 'The new version failed its check: ')
    return False, lead + reason


def update(
    reason: str = 'manual', *, fetch=None, pip_install=None, smoke=None, now: float | None = None
) -> dict:
    """Look for a newer SDK and install it. Never raises: any failure comes back in `error`.

    `fetch`, `pip_install` and `smoke` are the three outside steps, swappable in tests."""
    moment = time.time() if now is None else now
    fetch = fetch or _pypi_releases
    pip_install = pip_install or _pip_install
    smoke = smoke or _smoke
    previous = _stored()
    bad = [str(item) for item in (previous.get('bad') or []) if isinstance(item, str)]
    bad = bad[-_MAX_BAD:]
    result = {'ok': False, 'ts': moment, 'reason': reason, 'bad': bad, 'changed': False}
    if deploy_info.deploy_mode() == 'docker':
        result['docker'] = True
        result['error'] = localefmt.chu(
            'Bản Docker nhận Claude Agent SDK mới theo mỗi bản cập nhật Naota, không cập nhật riêng được.',
            'The Docker build gets a new Claude Agent SDK with each Naota update; it cannot be updated on its own.',
        )
        # Not stored: nothing was tried, and the image is read-only for this user.
        return result

    current = installed()
    result['from'] = result['to'] = current
    if not current:
        result['error'] = localefmt.chu(
            'Chưa cài Claude Agent SDK.', 'The Claude Agent SDK is not installed.'
        )
        return _finish(result)
    try:
        target = pick(current, fetch(), moment, bad)
    except Exception as exc:  # noqa: BLE001
        detail = f'{type(exc).__name__}: {exc}'[:200]
        result['error'] = localefmt.chu('Không hỏi được PyPI: ', 'Could not ask PyPI: ') + detail
        return _finish(result)
    if target:
        return _finish(_move_to(target, current, bad, result, pip_install, smoke))
    result['ok'] = True
    return _finish(result)


def _move_to(target: str, current: str, bad: list, result: dict, pip_install, smoke) -> dict:
    """Install `target`, or put `current` back and mark `target` bad when that fails."""
    constraints = ''
    with suppress(OSError):
        constraints = constraints_text(requirements_path().read_text(encoding='utf-8'))
    moved, why = _install_checked(target, constraints, pip_install, smoke)
    if moved:
        result.update(ok=True, to=target, changed=True)
        return result

    # Restore the previous version whether pip stopped half way or the check failed, and never
    # try this release again.
    restored, restore_why = pip_install(current, constraints)
    result['bad'] = [*bad, target][-_MAX_BAD:]
    message = (why or localefmt.chu('pip không cài được', 'pip could not install it'))[:400]
    if not restored:
        message += (
            localefmt.chu(
                ' Cài lại bản cũ cũng lỗi: ', ' Putting the old version back failed too: '
            )
            + restore_why
        )
    result['error'] = message
    result['rolled_back'] = bool(restored)
    result['to'] = installed() or current
    return result
