"""Updating the Codex CLI that Naota runs, so new ChatGPT-plan models appear on the Models page.

Naota learns the ChatGPT model list from Codex itself (`codex_models.list_models` talks to
`codex app-server`). An outdated Codex misses the newest models or returns nothing, and the card
then tells the owner to run `npm i -g @openai/codex@latest`, which most owners cannot do. Codex
never updates itself while Naota drives it in the background, the same as Claude Code.

This module gives Codex the same treatment as `claude_update`: an Update button on its card, an
auto-update switch, and an npm registry check whenever the Models page opens.

Update route, by where the installed Codex lives:
- installed by Homebrew: `brew upgrade codex`;
- otherwise: `npm install -g @openai/codex@latest`. If the global npm folder is read-only (Node
  installed by root on Linux or macOS, or the Docker image, where Naota runs as `naota`), the
  same package is installed under `~/.local`. `claude_cli.find_codex_cli` checks
  `~/.local/bin/codex` and prefers the newest copy, so the old one never needs touching. In
  Docker `~/.local` is on the data volume, so the update outlives an image upgrade.

The card switch turns the automatic part off; NAOTA_CODEX_AUTO_UPDATE=0 turns it off for good.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import claude_cli
import claude_update
import config as cfgmod
import deploy_info
import localefmt
import npm_latest
import winproc

PACKAGE = '@openai/codex'
PERIOD_S = 24 * 60 * 60
TIMEOUT_S = 5 * 60  # the timeout message below says 5 minutes
# Key inside settings['model'] for the switch on the ChatGPT card.
SETTING_KEY = 'codex_auto_update'

_KILL_SWITCH_ENV = 'NAOTA_CODEX_AUTO_UPDATE'
_FALSY_WORDS = {'0', 'false', 'no', 'off'}
_STATE_NAME = 'codex-update.json'
# The daily loop, the page-open check and the button never install at the same time.
_install_lock = threading.Lock()

_PERMISSION_MARKERS = ('eacces', 'eperm', 'permission denied', 'access is denied')
_IN_USE_MARKERS = ('ebusy', 'resource busy or locked', 'being used by another process')
_BREW_PATH_PARTS = ('/cellar/', '/homebrew/', '/linuxbrew/')
_QUIET_NPM_ENV = {
    'NPM_CONFIG_UPDATE_NOTIFIER': 'false',
    'NPM_CONFIG_FUND': 'false',
    'NPM_CONFIG_AUDIT': 'false',
}


# ---------------------------------------------------------------- switch


def env_off() -> bool:
    """True when the environment variable forces auto-update off, regardless of the card switch."""
    value = os.environ.get(_KILL_SWITCH_ENV) or ''
    return value.strip().lower() in _FALSY_WORDS


def setting_on(cfg: dict | None = None) -> bool:
    """The card switch as saved. Absent or unreadable settings count as on."""
    try:
        settings = cfgmod.read_settings() if cfg is None else cfg
        model_section = (settings or {}).get('model') or {}
        switch = model_section.get(SETTING_KEY, True)
    except Exception:  # noqa: BLE001
        switch = True
    return switch is not False


def enabled(cfg: dict | None = None) -> bool:
    if env_off():
        return False
    return setting_on(cfg)


# ---------------------------------------------------------------- remembered state


def _state_path() -> Path:
    return Path(cfgmod.STATE_DIR) / _STATE_NAME


def read_state() -> dict:
    try:
        raw = _state_path().read_text(encoding='utf-8')
        return json.loads(raw) or {}
    except Exception:  # noqa: BLE001
        return {}


def _save_state(state: dict) -> None:
    # Best effort: an unwritable state folder only means the next check comes sooner.
    with contextlib.suppress(Exception):
        target = _state_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(state, ensure_ascii=False, indent=2)
        target.write_text(body, encoding='utf-8', newline='\n')


def due(now: float | None = None) -> bool:
    """True once a full day has passed since the last attempt or the last empty check.

    A failed attempt also resets the clock, so a machine where installing keeps failing is not
    retried every hour.
    """
    clock = time.time() if now is None else now
    state = read_state()
    last_attempt = float(state.get('ts') or 0)
    last_check = float(state.get('checked_ts') or 0)
    return clock - max(last_attempt, last_check) >= PERIOD_S


def mark_checked(now: float | None = None) -> None:
    """Record that npm had nothing newer, so the next daily look waits a full day."""
    state = read_state()
    state['checked_ts'] = time.time() if now is None else now
    _save_state(state)


# ---------------------------------------------------------------- versions and commands


def installed_version(cli: str | None = None) -> str:
    """Dotted version of the Codex Naota would run, or '' if none is found or it cannot be read."""
    binary = cli or claude_cli.find_codex_cli()
    if not binary:
        return ''
    parts = claude_cli._codex_version(binary)
    if not parts:
        return ''
    return '.'.join(map(str, parts))


def latest(fresh: bool = False) -> str:
    return npm_latest.latest(PACKAGE, fresh=fresh)


def _from_homebrew(cli: str) -> bool:
    try:
        resolved = os.path.realpath(cli).replace('\\', '/').lower()
    except Exception:  # noqa: BLE001
        resolved = str(cli).lower()
    return any(part in resolved for part in _BREW_PATH_PARTS)


def manual_command(cli: str | None = None) -> str:
    """The command an owner can type when the automatic update is not possible."""
    binary = cli or claude_cli.find_codex_cli()
    if binary and _from_homebrew(binary):
        return 'brew upgrade codex'
    return 'npm install -g ' + PACKAGE + '@latest'


def _npm_command() -> list[str] | None:
    """The argv prefix that starts npm, or None without npm.

    On Windows npm-cli.js is run through node directly, so no cmd.exe sits in between. Binaries are
    found with `claude_cli.tim_binary`, which also searches Node's usual folders: a Naota started
    by the setup wizard before Node existed keeps a PATH without it.
    """
    npm_path = claude_cli.tim_binary('npm')
    if not npm_path:
        return None
    node_path = claude_cli.tim_binary('node') if os.name == 'nt' else ''
    if node_path:
        npm_cli = Path(node_path).parent / 'node_modules' / 'npm' / 'bin' / 'npm-cli.js'
        if npm_cli.is_file():
            return [node_path, str(npm_cli)]
    return [npm_path]


def user_prefix() -> Path:
    """Fallback npm prefix when the global folder is read-only; binaries land in ~/.local/bin."""
    return Path.home() / '.local'


def _run(cmd: list[str]) -> tuple[int, str]:
    """Run one install command and return (exit code, combined output). Never raises."""
    env = {**_QUIET_NPM_ENV, **os.environ}
    try:
        done = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=TIMEOUT_S,
            env=env,
            stdin=subprocess.DEVNULL,
            **winproc.kwargs_no_window(),
        )
    except subprocess.TimeoutExpired:
        return -1, localefmt.chu('quá 5 phút chưa xong', 'not done after 5 minutes')
    except Exception as exc:  # noqa: BLE001
        return -1, f'{type(exc).__name__}: {exc}'
    combined = (done.stdout or '') + '\n' + (done.stderr or '')
    return done.returncode, combined.strip()


def _mentions(output: str, markers: tuple) -> bool:
    lowered = (output or '').lower()
    return any(marker in lowered for marker in markers)


def _first_error_lines(output: str) -> str:
    """The npm or brew lines that name the failure (never the 'complete log' path line)."""
    lines = [line.strip() for line in (output or '').splitlines() if line.strip()]

    def names_failure(line: str) -> bool:
        lowered = line.lower()
        return ('error' in lowered or 'err!' in lowered) and 'complete log' not in lowered

    chosen = [line for line in lines if names_failure(line)][:2] or lines[-1:]
    text = ' '.join(chosen) or localefmt.chu('không rõ lỗi', 'unknown error')
    return text[:300]


def _install_plan(cli: str | None) -> tuple:
    """Return (commands to try in order, reason text when no command is possible)."""
    if cli and _from_homebrew(cli) and (brew := shutil.which('brew')):
        return [[brew, 'upgrade', 'codex']], ''
    npm_argv = _npm_command()
    if not npm_argv:
        reason = localefmt.chu(
            'Máy chưa có npm (Node.js) nên Naota không tự cập nhật Codex được.',
            'This machine has no npm (Node.js), so Naota cannot update Codex by itself.',
        )
        return [], reason
    spec = PACKAGE + '@latest'
    into_home = [*npm_argv, 'install', '-g', '--prefix', str(user_prefix()), spec]
    if deploy_info.deploy_mode() == 'docker':
        # root owns the image's npm folder; ~/.local belongs to Naota and sits on the data volume
        return [into_home], ''
    plan = [[*npm_argv, 'install', '-g', spec]]
    if os.name != 'nt':
        # only reached when the global install was refused for lack of permission
        plan.append(into_home)
    return plan, ''


def _run_plan(plan: list, reason: str) -> tuple:
    """Try the commands of `plan`; the second one runs only after a permission refusal."""
    if not plan:
        return -1, reason
    code, output = _run(plan[0])
    retry_allowed = code != 0 and len(plan) > 1 and _mentions(output, _PERMISSION_MARKERS)
    if retry_allowed:
        code, output = _run(plan[1])
    return code, output


# ---------------------------------------------------------------- the update itself


def update(reason: str = 'manual', target: str = '') -> dict:
    """Install the newest Codex now and return what happened. Never raises.

    On failure the result carries `error` plus `manual`, the command the owner can type.
    `changed` means the running version really moved, so callers should reload the model list.
    `target` is the npm version this attempt aimed at; it is stored so the page-open check does
    not keep retrying the same version.
    """
    started = time.time()
    with _install_lock:
        codex_before = claude_cli.find_codex_cli()
        before = installed_version(codex_before)
        plan, why = _install_plan(codex_before)
        code, output = _run_plan(plan, why)
        # forget the cached registry answer so the card shows the new state right away
        npm_latest.forget(PACKAGE)
        codex_now = claude_cli.find_codex_cli()
        after = installed_version(codex_now) or before

    changed = bool(after) and after != before
    result = {
        'ok': code == 0,
        'from': before,
        'to': after,
        'changed': changed,
        'ts': started,
        'reason': reason,
        'for_latest': target,
        'path': codex_now or '',
    }
    if code != 0:
        result['error'] = why or _first_error_lines(output)
        result['manual'] = manual_command(codex_before)
        if _mentions(output, _IN_USE_MARKERS):
            # Files locked by a running Codex: a passing state, so the page-open check may retry
            # this version later.
            result['error'] = localefmt.chu(
                'Codex đang chạy (một lượt chat hoặc cuộc gọi) nên chưa thay được. Naota sẽ thử '
                'lại sau, hoặc bấm Cập nhật khi Codex rảnh.',
                'Codex is running right now (a chat turn or a call), so it cannot be replaced yet. '
                'Naota tries again later, or press Update once Codex is idle.',
            )
            result['for_latest'] = ''
    elif target and not changed and claude_update.older_than(after, target):
        # The install succeeded, yet another, older copy still comes first on this machine.
        result['ok'] = False
        result['error'] = localefmt.chu(
            f'Đã cài Codex mới nhưng Naota vẫn thấy bản {after} ở {codex_now}.',
            f'The new Codex was installed, but Naota still finds version {after} at {codex_now}.',
        )
        result['manual'] = manual_command(codex_before)
    _save_state(result)
    return result
