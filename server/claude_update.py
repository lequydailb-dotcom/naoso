"""Keeps the local Claude Code up to date, so new models show up in Naota by themselves.

Naota reads the Claude Code model list from the `claude` binary itself
(`claude_cli.list_models`), so a model only appears once Claude Code is on a release that knows
it. This really happened: Sonnet 5.5 was out and Naota did not offer it, because the binary had
sat on 2.1.232 for weeks. Two reasons:

- Claude Code updates itself only when someone opens it and types. Naota runs it in the
  background, which never takes that path, so a machine that uses Claude only through Naota stays
  stuck forever.
- `~/.claude.json` may carry `autoUpdates: false`, and the Claude Desktop app sets
  `DISABLE_AUTOUPDATER=1` for the processes it starts.

So Naota runs `claude update` itself once a day, and offers a button to run it right away.

The Docker build does NOT do this: the CLI is installed with `npm -g` as root in the image while
Naota runs as the `naota` user, so it cannot overwrite it. There a new Claude Code arrives with
each new Naota image (CI always pulls the latest when building, see
`.github/workflows/docker-publish.yml`)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

import claude_cli
import config
import deploy_info
import localefmt
import npm_latest

CHU_KY = 86_400  # one day, in seconds
# The package the "a new version is out" check looks up (npm_latest).
NPM_PACKAGE = '@anthropic-ai/claude-code'
# Stored under settings["model"]: the switch on the Models page.
SETTING_KEY = 'claude_auto_update'
_ENV = 'NAOTA_CLAUDE_AUTO_UPDATE'
_OFF_VALUES = ('0', 'false', 'no', 'off')
_STATUS_FILE = 'claude-update.json'
_VERSION_RE = re.compile(r'(\d+\.\d+\.\d+)')

# ---- Signing in needs a recent enough Claude Code ----
# Reported by the owner: after a Naota update many owners were stuck on "Not signed in". Connect
# Claude runs `claude auth login` (step 1, then the code from the sign-in page is pasted back) and
# the card asks `claude auth status --json`. `claude auth` exists only from 2.1.41, and pasting a
# code into `auth login` only from 2.1.126 (Claude Code's changelog). A machine with the daily
# update switched off, or whose updates kept failing, is left on an older CLI where every sign-in
# fails. The owner did not want the daily update forced for this, so the sign-in checks the
# version itself and updates an old CLI once, whatever the daily switch says.
MIN_SIGNIN = '2.1.126'
MIN_AUTH_CMD = '2.1.41'
VERSION_TTL = 3600.0
VERSION_FAIL_TTL = 300.0
# A failed update is not retried on every click within this many seconds.
RETRY_AFTER_S = 600.0
_VERSION_CACHE = {'key': None, 'ver': '', 'ts': 0.0}
_SIGNIN_LOCK = threading.Lock()
# Only one `claude update` at a time, whether from the daily loop, the button or a sign-in.
_RUN_LOCK = threading.Lock()
_SIGNIN_UPDATE = {
    'thread': None,
    'from_ver': '',
    'to_ver': '',
    'done_at': 0.0,
    'error': '',
    'told': False,
}


def env_off() -> bool:
    """True when NAOTA_CLAUDE_AUTO_UPDATE is 0 (or false/no/off), which forces the daily update off.

    The variable can only switch the updater OFF, and then it beats the Models page switch, so an
    admin who pinned it off in a service file keeps it off whatever gets clicked."""
    return (os.environ.get(_ENV) or '').strip().lower() in _OFF_VALUES


def setting_on(cfg: dict | None = None) -> bool:
    """The stored switch on the Claude Code card of the Models page. Missing or unreadable counts
    as on, the old default."""
    with suppress(Exception):
        settings = config.read_settings() if cfg is None else cfg
        model = (settings or {}).get('model') or {}
        return model.get(SETTING_KEY, True) is not False
    return True


def bat(cfg: dict | None = None) -> bool:
    """Whether the daily `claude update` is on. Checked on EVERY pass of the loop, so flipping the
    switch needs no restart."""
    if env_off():
        return False
    return setting_on(cfg)


def _status_path() -> Path:
    return Path(config.STATE_DIR) / _STATUS_FILE


def doc_trang_thai() -> dict:
    stored = None
    with suppress(Exception):
        stored = json.loads(_status_path().read_text(encoding='utf-8'))
    return stored or {}


def _save_status(status: dict) -> None:
    # The status file is a convenience: failing to write it must never break an update.
    with suppress(Exception):
        target = _status_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(status, ensure_ascii=False, indent=2)
        target.write_text(text, encoding='utf-8', newline='\n')


def den_han(now: float | None = None) -> bool:
    """Whether a full cycle has passed since the last ATTEMPT (a failed one counts too, so a
    broken update is not retried in a burst)."""
    moment = time.time() if now is None else now
    last_try = float(doc_trang_thai().get('ts') or 0)
    return moment - last_try >= CHU_KY


def _chay(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    # Claude Desktop sets this for its child processes; left in place, `claude update` refuses.
    env.pop('DISABLE_AUTOUPDATER', None)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        env=env,
        stdin=subprocess.DEVNULL,
        creationflags=claude_cli._no_window(),
    )


def phien_ban(cli: str, timeout: float = 30) -> str:
    with suppress(Exception):
        done = _chay([cli, '--version'], timeout)
        found = _VERSION_RE.search((done.stdout or '') + (done.stderr or ''))
        return found.group(1) if found else ''
    return ''


def _run_update(cli: str) -> tuple:
    """(exit code, combined output) of one `claude update`; failures become code -1."""
    try:
        done = _chay([cli, 'update'], 300)
    except subprocess.TimeoutExpired:
        return -1, localefmt.chu('quá 5 phút chưa xong', 'not done after 5 minutes')
    except Exception as exc:
        return -1, f'{type(exc).__name__}: {exc}'
    return done.returncode, ((done.stdout or '') + (done.stderr or '')).strip()


def cap_nhat(ly_do: str = 'tay', target: str = '') -> dict:
    """Run `claude update`. Never raises: every failure comes back in `error`.

    `doi` means the version really changed, so the caller should reload the model list. `target`
    is the npm version the update aimed at, stored as `for_latest` so the check made when the
    Models page opens does not retry that same version."""
    started = time.time()
    if deploy_info.deploy_mode() == 'docker':
        message = localefmt.chu(
            'Bản Docker nhận Claude Code mới theo mỗi bản cập nhật Naota, không cập nhật riêng được.',
            'The Docker build gets a new Claude Code with each Naota update; it cannot be updated on its own.',
        )
        return {'ok': False, 'docker': True, 'error': message}
    binary = claude_cli.find_claude_cli()
    if not binary:
        message = localefmt.chu(
            'Chưa thấy Claude Code trên máy.', 'Claude Code was not found on this machine.'
        )
        return {'ok': False, 'error': message}
    # A sign-in may be updating too; two `claude update` runs would fight over the binary.
    with _RUN_LOCK:
        before = phien_ban(binary)
        code, output = _run_update(binary)
        after = phien_ban(binary) or before
    # The binary may be a new one now: read its version afresh next time.
    _VERSION_CACHE.update(key=None, ver='', ts=0.0)
    npm_latest.forget(NPM_PACKAGE)
    result = {
        'ok': code == 0,
        'truoc': before,
        'sau': after,
        'doi': bool(after and after != before),
        'ts': started,
        'ly_do': ly_do,
        'for_latest': target,
    }
    if code != 0:
        # The CLI's last line explains itself (e.g. "managed by Homebrew"), which is enough to read.
        lines = [line for line in output.splitlines() if line.strip()]
        last = lines[-1] if lines else localefmt.chu('không rõ lỗi', 'unknown error')
        result['error'] = last[:300]
    _save_status(result)
    return result


def version_tuple(v: object) -> tuple[int, ...]:
    """ "2.1.126" -> (2, 1, 126); () when the text holds no version."""
    found = _VERSION_RE.search(str(v or ''))
    if not found:
        return ()
    return tuple(map(int, found.group(1).split('.')))


def older_than(v: object, floor: str) -> bool:
    """Whether a KNOWN version is below `floor`. An unknown version never counts as old: the
    sign-in then reports what is wrong by itself instead of Naota updating on a guess."""
    have = version_tuple(v)
    return have != () and have < version_tuple(floor)


def _binary_key(cli: str) -> tuple:
    with suppress(OSError):
        info = os.stat(cli)
        return cli, info.st_size, info.st_mtime_ns
    return cli, None, None


def cli_version(cli: str | None = None, fresh: bool = False, now: float | None = None) -> str:
    """Version of the installed Claude Code, or "" when unreadable.

    Kept per binary (path, size, mtime) for an hour so the Models card can show it on every draw
    without spawning a process; `fresh` reads it again. A failed read is kept for a few minutes
    as well, so a `claude` that hangs on --version cannot stall every page draw."""
    binary = cli or claude_cli.find_claude_cli()
    if not binary:
        return ''
    moment = time.time() if now is None else now
    key = _binary_key(binary)
    cached = _VERSION_CACHE
    lifetime = VERSION_TTL if cached['ver'] else VERSION_FAIL_TTL
    if not fresh and cached['key'] == key and moment - cached['ts'] < lifetime:
        return cached['ver']
    # `claude --version` answers well within a second.
    version = phien_ban(binary, timeout=15)
    cached.update(key=key, ver=version, ts=moment)
    return version


def outdated_for_signin(cli: str | None = None) -> bool:
    """Hint for the card: the installed CLI is too old to sign in (uses the remembered version, so
    no process when it is known)."""
    return older_than(cli_version(cli), floor=MIN_SIGNIN)


def _too_old(ver: str, why: str = '') -> dict:
    """Answer when the CLI is too old and Naota could not update it: the version, plus the one
    command to run."""
    reason = f' ({why})' if why else ''
    message = localefmt.chu(
        f'Claude Code trên máy là bản {ver}, quá cũ để đăng nhập (cần {MIN_SIGNIN} trở lên). '
        f'Naota chưa tự cập nhật được{reason}. Mở terminal trên máy chạy Naota (Windows: '
        'PowerShell), gõ: claude update (cài bằng npm thì gõ: npm install -g '
        '@anthropic-ai/claude-code@latest), xong bấm Kết nối Claude lại.',
        f'Claude Code on this machine is version {ver}, too old to sign in ({MIN_SIGNIN} or newer '
        f'is needed). Naota could not update it{reason}. Open a terminal on the machine running '
        'Naota (Windows: PowerShell), run: claude update (installed with npm: npm install -g '
        '@anthropic-ai/claude-code@latest), then click Connect Claude again.',
    )
    return {'ok': False, 'outdated': True, 'version': ver, 'error': message}


def _updating(version: str) -> dict:
    """Answer while `claude update` runs in the background; the card asks again every few
    seconds."""
    message = localefmt.chu(
        f'Claude Code bản {version} đã cũ, Naota đang cập nhật lên bản mới rồi mới đăng nhập. Chờ 1-2 phút.',
        f'Claude Code {version} is too old: Naota is updating it before the sign-in. This takes 1-2 minutes.',
    )
    return {'ok': False, 'updating': True, 'version': version, 'error': message}


def _update_worker(binary: str, start_version: str) -> None:
    """The sign-in's `claude update`, run away from the request because it can take minutes,
    longer than a browser or a tunnel will wait."""
    try:
        outcome = cap_nhat('dang-nhap')
    except Exception as exc:  # noqa: BLE001
        outcome = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    reached = cli_version(claude_cli.find_claude_cli() or binary, fresh=True)
    reached = reached or outcome.get('sau') or start_version
    problem = outcome.get('error') or ''
    with _SIGNIN_LOCK:
        _SIGNIN_UPDATE.update(
            thread=None,
            done_at=time.time(),
            from_ver=start_version,
            to_ver=reached,
            error=problem,
            told=False,
        )
    detail = f' ({problem})' if problem else ''
    print(f'[claude update] sign-in update: {start_version} -> {reached}{detail}', file=sys.stderr)


def _update_running() -> bool:
    worker = _SIGNIN_UPDATE['thread']
    return worker is not None and worker.is_alive()


def _blocker(installed: str, recent: bool) -> str:
    """Why Naota will not update an old CLI for the sign-in right now; "" when it may."""
    if deploy_info.deploy_mode() == 'docker':
        return localefmt.chu(
            'bản Docker nhận Claude Code mới theo bản Naota, hãy cập nhật Naota',
            'the Docker build gets Claude Code with Naota, update Naota',
        )
    if env_off():
        return localefmt.chu(f'máy đặt {_ENV}=0', f'this machine sets {_ENV}=0')
    if recent:
        return _SIGNIN_UPDATE['error'] or localefmt.chu(
            f'sau khi cập nhật vẫn là bản {installed}', f'still {installed} after the update'
        )
    return ''


def _decide(cli: str, installed: str, strict: bool, now: float) -> dict:
    """The sign-in check proper, called with _SIGNIN_LOCK held."""
    state = _SIGNIN_UPDATE
    # Another click may have started the update in the meantime.
    if _update_running():
        return _updating(state.get('from_ver') or installed)
    recent = bool(state['done_at']) and now - state['done_at'] < RETRY_AFTER_S
    if not older_than(installed, MIN_SIGNIN):
        just_updated = recent and not state['told'] and older_than(state['from_ver'], MIN_SIGNIN)
        if not just_updated:
            return {'ok': True, 'version': installed}
        state['told'] = True
        return {
            'ok': True,
            'updated': True,
            'from': state['from_ver'],
            'to': installed,
            'version': installed,
        }
    reason = _blocker(installed, recent)
    if reason:
        return _too_old(installed, reason) if strict else {'ok': True, 'version': installed}
    print(
        f'[claude update] Claude Code {installed} is older than {MIN_SIGNIN}: updating before the sign-in',
        file=sys.stderr,
    )
    worker = threading.Thread(
        target=_update_worker, args=(cli, installed), daemon=True, name='claude-signin-update'
    )
    state.update(thread=worker, from_ver=installed, done_at=0.0, error='', told=False)
    worker.start()
    return _updating(installed)


def ensure_for_signin(
    cli: str | None = None, strict: bool = True, now: float | None = None
) -> dict:
    """Runs before every Claude sign-in (the first account and extra ones). Quick, never raises,
    never waits for an update.

    `strict`: the sign-in is `claude auth login`, which needs MIN_SIGNIN. `claude setup-token`
    (strict=False) also works on older releases, so there an old CLI is updated when possible and
    the sign-in carries on when not.

    {ok: True, version}: carry on (recent enough, unreadable version, or not strict);
    {ok: True, updated: True, from, to}: carry on, an update just brought the CLI up (said once);
    {ok: False, updating: True, error}: `claude update` is running in the background, ask again
    in a few seconds;
    {ok: False, outdated: True, error}: strict and the CLI stays too old (Docker,
    NAOTA_CLAUDE_AUTO_UPDATE=0, or an update failed in the last few minutes; no retry loop)."""
    try:
        binary = cli or claude_cli.find_claude_cli()
        if not binary:
            # The sign-in itself will say Claude Code is missing.
            return {'ok': True}
        moment = time.time() if now is None else now
        with _SIGNIN_LOCK:
            if _update_running():
                return _updating(_SIGNIN_UPDATE.get('from_ver') or '?')
        installed = cli_version(binary, fresh=True)
        with _SIGNIN_LOCK:
            return _decide(binary, installed, strict, moment)
    except Exception as exc:  # noqa: BLE001 - a broken check must not block a sign-in that may work
        print(
            f'[claude update] sign-in version check: {type(exc).__name__}: {exc}', file=sys.stderr
        )
        return {'ok': True}
