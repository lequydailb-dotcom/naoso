"""Drives NAOTA's own Zalo command line tool (`naota-zalo`) for the Zalo plugins (`zalo-image`,
`zalo-group`).

The MCP send tool carries text only. The CLI behind it already does more: images and files, tagging
people (`msg send --mention`), group notes (`group note-create`), reminders (`reminder create`) and
polls (`poll create`). So NAOTA calls that same CLI with the right sub-command, with `HOME` pointed at
the session folder of the signed-in Zalo connection (see `zalo_login.py`). Nothing of the protocol is
written again here, and the owner scans the QR code only once.

The CLI is NAOTA's own build (github.com/vuongtex/naota-zalo, which took over from the third-party
zalo-agent-cli 1.6.2), installed from the tarball of a release tag; only zca-js under it follows the
official npm release. A new CLI version means a new release tag there and the SAME pin in three
places: the catalog, `CLI_PACKAGE` below and `_CLI_PACKAGE` in zalo_login.py.

Traps met in practice (or very nearly):

* Windows has `npx.cmd`, not `npx`. Through `cmd.exe /c`, cmd reads `& | < > ^ % !` inside the
  arguments, and a message is free text ("Họp & chốt", "giảm 50%"): a broken message and a way to
  inject commands at once. NAOTA starts `node npx-cli.js` itself and uses cmd only when that file is
  missing; then risky arguments are refused, never escaped.
* Commander reads an argument that starts with "-" ("- Họp lúc 9h") as a flag, so `--` goes before
  the positional arguments in that case.
* The CLI exits 0 even when Zalo says no (see `interpret`).
* Files that are not pictures (xlsx, pdf, docx, zip, mp4...) skip the CLI. Zalo confirms their upload
  only on the live connection (the `file_done` event), which a one-shot CLI run never opens, so up to
  naota-zalo 1.4.0 the run waited until it was killed at 120 seconds (an Excel file for staff hung
  twice). A connection opened by the CLI would not help: Zalo allows one web connection per account
  and the MCP serving the inbox quits when pushed off. Files therefore use the `zalo_send_file` tool
  of the MCP process holding the connection (`send_files`); pictures stay on the CLI.
* Speed: every `npx -y <package>` spends about 3 seconds starting (measured on Windows), and since the
  Zalo session HOME is a folder of its own, npx on Linux may fetch the package again into that HOME's
  cache. NAOTA installs ONE pinned copy into its own folder (`install_dir`) in the background and runs
  `node index.js` itself; until that copy is ready, npx is used."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

import npx_cache
import winproc

CONNECTOR_ID = 'zalo'
# The exact build the Zalo connector runs; the module docstring lists the other two pins.
CLI_PACKAGE = 'https://codeload.github.com/vuongtex/naota-zalo/tar.gz/refs/tags/v1.11.0'
# The `name` of that package.json, which is also its folder under node_modules.
CLI_NAME = 'naota-zalo'
# An upload to Zalo may be slow, within reason.
DEFAULT_TIMEOUT = 120
# Ends every timeout sentence; `is_timeout` searches for it.
TIMEOUT_MARK = 'giây chưa xong'
AUTO_INSTALL = True  # the tests turn this off so they never install anything
INSTALL_TIMEOUT = 300  # seconds one `npm install` may take
# How long a failed install blocks the next attempt, so a failure is not retried on every reply.
INSTALL_RETRY = 1800
# Created as the very last step of an install, so one cut short (a power loss) has none.
_INSTALL_MARK = '.naota-installed'
_install_state: dict = {'task': None, 'failed_at': 0.0}
# Folders under `tools/` of the package used before; deleted once the new install is in place.
_RETIRED_INSTALL_DIRS = ('zalo-agent-cli',)

# What cmd.exe interprets even between double quotes (and in an unquoted argument with no spaces).
_CMD_SPECIAL = re.compile(r'[&|<>^%!"\r\n]')
_ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
_NO_SESSION = 'kết nối Zalo này chưa có thư mục phiên'
_NO_NODE = 'máy chưa có Node.js 20+ (lệnh npx)'


def _optional(module_name: str):
    """The module, or the exception that stopped its import (these imports are optional here)."""
    try:
        return importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 - the caller turns it into a sentence
        return exc


def home_of(conn: dict | None) -> str:
    """The session folder of one Zalo connection given in full (with `env`, the shape
    `zalo_personal_channel.ket_noi_theo_id` hands back), or "" if it has none."""
    env = (conn or {}).get('env') or {}
    for key in ('HOME', 'USERPROFILE'):
        if env.get(key):
            return str(env[key])
    return ''


def connections() -> list[dict]:
    """Every ENABLED Zalo connection as `{id, label, home}`, where `home` is its session folder.

    The data comes from `mcp_store.resolved()`, not `list_connections()`: the public listing leaves
    out `config`, which holds the HOME path, and `resolved()` already fills in the default for a
    connection with no home_dir. Repeating that rule here would let the two copies drift."""
    store = _optional('mcp_store')
    if isinstance(store, Exception):
        return []
    usable = []
    for item in store.resolved(enabled_only=True):
        folder = home_of(item) if item.get('connector_id') == CONNECTOR_ID else ''
        if folder:
            usable.append({'id': item['id'], 'label': item.get('label') or 'Zalo', 'home': folder})
    return usable


def pick_connection(conns: list[dict], connection_id: str = '') -> tuple[dict | None, str]:
    """Choose the ONE connection to send from: `(connection, "")`, or `(None, why)`.

    With several accounts, a guess might send under another person's name, and asking costs little."""
    asked = str(connection_id or '').strip()
    if asked:
        found = next((item for item in conns if item['id'] == asked), None)
        return (found, '') if found else (None, f"không có kết nối Zalo nào id '{asked}'.")
    if len(conns) != 1:
        names = '; '.join(f"{item['label']} (id={item['id']})" for item in conns)
        why = f'đang có {len(conns)} tài khoản Zalo, hãy nêu rõ connection_id. Danh sách: {names}'
        return None, why
    return conns[0], ''


def check() -> str | None:
    """What still blocks the feature, said so the owner knows what to do; None when it is ready."""
    if not shutil.which('npx'):
        return (
            'Máy chạy Naota chưa có Node.js 20+ (lệnh npx) nên chưa dùng được tính năng này. '
            'Cài tại nodejs.org rồi thử lại.'
        )
    ready = bool(connections())
    return (
        None
        if ready
        else (
            "Chưa đấu tài khoản Zalo nào. Vào trang Kết nối, chọn 'Zalo Agent MCP', "
            'quét QR bằng app Zalo rồi gọi lại tool này.'
        )
    )


# ---- The pinned copy installed by NAOTA ---------------------------------------------------------


def install_dir() -> Path:
    """The folder of NAOTA's pinned CLI copy. It lives in the state folder (a volume under Docker),
    so restarts and image updates keep it."""
    import config

    return Path(config.STATE_DIR, 'tools', CLI_NAME)


def _entry_script(base: Path) -> Path:
    return base.joinpath('node_modules', CLI_NAME, 'src', 'index.js')


def cli_entry() -> Path | None:
    """`index.js` of the installed copy; None while the install is unfinished or was made for a
    different pin (a new pin is installed again)."""
    base = install_dir()
    pin = ''
    with contextlib.suppress(OSError):
        pin = (base / _INSTALL_MARK).read_text(encoding='utf-8').strip()
    script = _entry_script(base)
    return script if pin == CLI_PACKAGE and script.is_file() else None


def direct_command() -> list[str] | None:
    """`[node, index.js]` once the copy is installed: npx resolves no package per run, and Windows
    needs no cmd.exe."""
    script, node = cli_entry(), shutil.which('node')
    return [node, str(script)] if script and node else None


def _npm_bin(name: str) -> list[str] | None:
    """`[node, <node folder>/node_modules/npm/bin/<name>]` if that file exists."""
    node = shutil.which('node')
    script = Path(node).parent.joinpath('node_modules', 'npm', 'bin', name) if node else None
    found = script is not None and script.is_file()
    return [node, str(script)] if found else None


def npm_command() -> list[str] | None:
    """How to start npm, picked the same way as `npx_command`. On Windows without npm-cli.js the
    answer is None, so the background install is skipped (npx keeps working) rather than handing
    paths to cmd.exe."""
    found = shutil.which('npm')
    if found and os.name != 'nt':
        return [found]
    return _npm_bin('npm-cli.js') if found else None


async def _spawn(argv: list[str], env: dict | None = None):
    extra = {} if env is None else {'env': env}
    return await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **extra,
        **winproc.kwargs_no_window(),
    )


async def _collect(child, limit: float) -> tuple[bytes, bytes] | None:
    """Both outputs of `child`, or None after killing and reaping it once `limit` seconds pass, so
    no pipe stays open (Windows prints a traceback at shutdown otherwise)."""
    with contextlib.suppress(asyncio.TimeoutError):
        return await asyncio.wait_for(child.communicate(), timeout=limit)
    with contextlib.suppress(Exception):
        child.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(child.wait(), 5)


def _say(text: str) -> None:
    print('[zalo-cli] ' + text, file=sys.stderr)


def _prepare_install_dir(base: Path) -> str:
    """Make `base` ready for npm; the problem in words, or "" when it is ready."""
    manifest = base / 'package.json'
    try:
        base.mkdir(parents=True, exist_ok=True)
        if not manifest.exists():
            manifest.write_text('{"name": "naota-zalo-cli", "private": true}\n', encoding='utf-8')
        # An old mark must not outlive a fresh attempt.
        (base / _INSTALL_MARK).unlink(missing_ok=True)
    except OSError as exc:
        return f'không tạo được thư mục cài: {exc}'
    return ''


async def _install_problem(npm: list[str], base: Path) -> str:
    """Run `npm install` of the pin into `base`; what went wrong, or "" when it worked."""
    flags = ['--no-audit', '--no-fund', '--no-package-lock', '--loglevel=error']
    child = await _spawn([*npm, 'install', '--prefix', str(base), *flags, CLI_PACKAGE])
    outputs = await _collect(child, INSTALL_TIMEOUT)
    if outputs is None:
        return f'cài quá {INSTALL_TIMEOUT} giây, bỏ'
    if child.returncode != 0:
        return 'cài lỗi: ' + _ANSI.sub('', _text_of(outputs[1])).strip()[-300:]
    found = _entry_script(base).is_file()
    return '' if found else 'cài xong nhưng không thấy index.js'


async def _install() -> bool:
    npm = npm_command()
    if npm is None:
        return False
    base = install_dir()
    problem = _prepare_install_dir(base) or await _install_problem(npm, base)
    if problem:
        _say(problem)
    else:
        (base / _INSTALL_MARK).write_text(CLI_PACKAGE, encoding='utf-8')
        _remove_retired_installs(base)
    return not problem


def _remove_retired_installs(base: Path) -> None:
    """Delete what is left of the RETIRED package beside `base` (`tools/zalo-agent-cli` and so on).
    Nothing starts it any more, and its node_modules take about a hundred MB of the state folder.
    Called only after the new install worked; a delete blocked by a Windows file lock is retried the
    next time."""
    for name in _RETIRED_INSTALL_DIRS:
        old = base.parent / name
        if old != base and old.is_dir():
            shutil.rmtree(old, ignore_errors=True)


async def _install_guarded() -> None:
    try:
        done = await _install()
    except Exception as exc:  # noqa: BLE001 - a background install must never break a running turn
        _say(f'cài lỗi: {type(exc).__name__}: {exc}')
        done = False
    if done:
        _say('đã cài xong bản ghim, từ nay chạy thẳng bằng Node')
    else:
        _install_state['failed_at'] = time.time()


def start_install() -> None:
    """Start installing the pinned CLI into `install_dir` in the BACKGROUND, once, so later runs go
    straight to Node. Harmless at any moment: nothing happens when the copy is there, an install is
    running, the last one failed less than `INSTALL_RETRY` ago, or no event loop is running. The
    current turn does NOT wait and keeps using npx."""
    pending = _install_state['task']
    blocked = (
        not AUTO_INSTALL
        or cli_entry() is not None
        or (pending is not None and not pending.done())
        or time.time() - float(_install_state['failed_at']) < INSTALL_RETRY
    )
    loop = None
    with contextlib.suppress(RuntimeError):
        loop = asyncio.get_running_loop()
    if not blocked and loop is not None and npm_command() is not None:
        _install_state['task'] = loop.create_task(_install_guarded())


# ---- Putting a command together and running it --------------------------------------------------


def npx_command() -> list[str] | None:
    """How to start npx. On Windows `node npx-cli.js` runs DIRECTLY so cmd.exe never reads the
    arguments (see the module docstring); `cmd.exe /c npx.cmd` is used only when that script is
    missing, and then `run_cli` turns down risky arguments."""
    found = shutil.which('npx')
    if found and os.name == 'nt':
        return _npm_bin('npx-cli.js') or ['cmd.exe', '/c', found]
    return [found] if found else None


def build_argv(
    command: list[str], positionals: list[str] | None = None, options: list[str] | None = None
) -> list[str] | None:
    """Put together `node index.js --json <sub-command> ...` (the installed copy) or
    `npx -y --prefer-offline <package> --json <sub-command> ...`.

    `command` is the sub-command (`["msg", "send"]`), `positionals` FREE text such as the message
    body, and `options` flags written by NAOTA's code (`["-t", "1", "--mention", "0:123:5"]`).

    Order matters to Commander, the CLI's argument parser. A variadic flag (`--mention <specs...>`)
    eats everything after it, positionals too, so positionals usually go FIRST and flags after them.
    A positional starting with "-" ("- Họp lúc 9h") would pass for a flag, though, so then the flags
    lead, followed by `--` and the positionals."""
    head = direct_command()
    if not head:
        npx = npx_command()
        if npx is None:
            return None
        # --prefer-offline: a package pinned to a tag never changes, so the cached copy is fine
        # without asking GitHub again (a slow network once sat through every retry, 77 seconds
        # measured, before npx fell back to the cache).
        head = [*npx, '-y', '--prefer-offline', CLI_PACKAGE]
    words = list(map(str, positionals or []))
    flags = list(map(str, options or []))
    tail = [*flags, '--', *words] if any(w.startswith('-') for w in words) else [*words, *flags]
    return [*head, '--json', *command, *tail]


def uses_cmd(argv: list[str]) -> bool:
    return bool(argv) and os.path.basename(argv[0]).lower() == 'cmd.exe'


def unsafe_for_cmd(argv: list[str]) -> str | None:
    """Why the command must not run, when it would go through cmd.exe and an argument holds a
    character cmd interprets; None otherwise."""
    # argv[:3] is `cmd.exe /c npx.cmd`; what follows is handed on.
    risky = uses_cmd(argv) and any(_CMD_SPECIAL.search(arg) for arg in argv[3:])
    if not risky:
        return None
    return (
        'máy Windows này không có sẵn npx-cli.js nên nội dung có ký tự & | < > ^ % ! " hoặc xuống '
        'dòng không gửi an toàn được. Bỏ các ký tự đó đi, hoặc cài lại Node.js 20+ bản chuẩn.'
    )


def _text_of(raw: bytes | None) -> str:
    return (raw or b'').decode('utf-8', 'replace')


async def run(
    argv: list[str], home: str, timeout: int = DEFAULT_TIMEOUT
) -> tuple[int | None, str | None, str]:
    """Run one sub-command with HOME set to the Zalo session. Gives `(exit code, stdout, stderr)`,
    or `(None, None, reason)` when time ran out."""
    child = await _spawn(argv, {**os.environ, 'HOME': home, 'USERPROFILE': home})
    outputs = await _collect(child, timeout)
    if outputs is None:
        return None, None, f'quá {timeout} {TIMEOUT_MARK}'
    return child.returncode, _text_of(outputs[0]), _text_of(outputs[1])


def parse_json(text: str):
    """The JSON the CLI printed. Status lines may sit around it, so when the whole text does not
    parse, the first `{...}` or `[...]` block that does is used. None when there is none (callers
    then call the output unreadable instead of guessing)."""
    body = str(text or '').strip()
    if not body:
        return None
    with contextlib.suppress(ValueError):
        return json.loads(body)
    decoder = json.JSONDecoder()
    for index, char in enumerate(body):
        if char not in '{[':
            continue
        with contextlib.suppress(ValueError):
            return decoder.raw_decode(body[index:])[0]
    return None


def _failure_reason(out: str | None, err: str) -> str:
    """Why a run without JSON failed: its "✗ ..." lines, from stderr (naota-zalo) or stdout (the old
    1.6.2, e.g. "✗ Not logged in" with no session), or else the end of the output."""
    clean_err = _ANSI.sub('', err or '')
    combined = clean_err + '\n' + _ANSI.sub('', out or '')
    reasons = [line.strip().lstrip('✗').strip() for line in combined.splitlines() if '✗' in line]
    reasons = [text for text in reasons if text]
    if reasons:
        return '; '.join(reasons)
    return clean_err.strip()[-300:] or (out or '').strip()[-300:] or 'không có phản hồi'


def interpret(rc: int | None, out: str | None, err: str) -> tuple[bool, object, str]:
    """Read the outcome of one `--json` CLI command as `(ok, data, error)`.

    MIND THIS: the CLI does NOT exit non-zero when a command fails. Each command sits inside
    `try { ... } catch (e) { error(e.message) }`, and `error()` only prints a "✗ ..." line to stderr
    and exits 0 (see `src/utils/output.js`; the old 1.6.2 printed it to stdout). Believing
    `rc == 0` alone would call refused messages "sent". With `--json`, a command that WORKED always
    prints JSON on stdout and one that failed prints nothing there, so success is exit code 0 PLUS
    JSON, and the error text comes from the "✗" lines."""
    # No exit code: `run` ran out of time, and `err` says so (it holds TIMEOUT_MARK).
    if rc != 0:
        tail = _ANSI.sub('', err or out or '').strip()[-400:]
        said = f'Zalo {err}' if rc is None else f'CLI Zalo thoát mã {rc}. {tail}'
        return False, None, said
    printed = parse_json(out)
    return (False, None, _failure_reason(out, err)) if printed is None else (True, printed, '')


def is_timeout(err: str) -> bool:
    """Did time run out? Then the message may ALREADY be delivered (the CLI sent it and was killed
    afterwards), so the caller must NOT send it again some other way."""
    return TIMEOUT_MARK in str(err or '')


async def run_cli(
    conn: dict,
    command: list[str],
    positionals: list[str] | None = None,
    options: list[str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[bool, object, str]:
    """Run one Zalo command in the session of `conn` (`{"home": ...}`), giving `(ok, JSON data,
    error)`. The error is always a sentence for a person, never a traceback."""
    folder = str((conn or {}).get('home') or '')
    if not folder:
        return False, None, _NO_SESSION
    if not direct_command():
        start_install()
    full = build_argv(command, positionals, options)
    refusal = _NO_NODE if full is None else unsafe_for_cmd(full)
    if refusal:
        return False, None, refusal
    outcome = await run(full, folder, timeout)
    code, _out, err = outcome
    if code not in (None, 0) and '--prefer-offline' in full and npx_cache.stale_metadata(err):
        # This Zalo home caches npm metadata older than a dependency release the CLI needs
        # (ETARGET). One run online refreshes the cache; later runs work offline again.
        outcome = await run(npx_cache.online_args(full), folder, timeout)
    return interpret(*outcome)


# ---- FILES go through the MCP (naota-zalo 1.4.0 and later), as the module docstring explains ---

SEND_FILE_TOOL = 'zalo_send_file'
# Matches OUTBOX_DIR of naota-zalo: the tool takes files from this folder only.
OUTBOX_PARTS = ('.zalo-agent-cli', 'outbox')
# What zca-js uploads as a picture or GIF: the link arrives in the HTTP answer, no live connection.
_PICTURE_SUFFIXES = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.gif'})
_OLD_MCP = (
    'kết nối Zalo đang chạy bản naota-zalo cũ chưa có tool gửi file. Cập nhật Naota '
    'rồi tắt-bật lại kết nối Zalo ở trang Kết nối (không phải quét QR lại).'
)


def needs_live_confirm(path) -> bool:
    """Does Zalo confirm this file only on the live connection (anything but jpg/png/webp/gif)?"""
    return Path(str(path)).suffix.lower() not in _PICTURE_SUFFIXES


def outbox_dir(home: str) -> Path:
    """The outbox of the Zalo session. `zalo_send_file` sends only from here, so the model cannot
    ship any file it likes off the server."""
    return Path(home).joinpath(*OUTBOX_PARTS)


def _mcp_lacks_file_tool(reason: str) -> bool:
    text = reason.lower()
    return SEND_FILE_TOOL in text and ('not found' in text or 'unknown' in text)


def _stage_files(folder: Path, files: list[Path]) -> list[str]:
    """Copy `files` into `folder` and return the copies' paths. Two files with one name both reach
    Zalo: the later one gets its position in its name rather than replacing the first."""
    folder.mkdir(parents=True)
    copies: list[str] = []
    used: set = set()
    for number, source in enumerate(files, start=1):
        original = Path(Path(source).name)
        name = original.name
        if name.lower() in used:
            name = f'{original.stem} ({number}){original.suffix}'
        used.add(name.lower())
        shutil.copyfile(source, folder / name)
        copies.append(str(folder / name))
    return copies


async def _call_send_file(channel, connection, arguments: dict) -> tuple[bool, object, str]:
    try:
        answer = await channel._goi(connection, SEND_FILE_TOOL, arguments)
    except TimeoutError as exc:
        return False, None, f'quá 120 {TIMEOUT_MARK} ({exc})'
    except Exception as exc:  # noqa: BLE001 - every failure must become a readable sentence
        said = re.sub(r'^\s*Error:\s*', '', str(exc)).strip() or type(exc).__name__
        return False, None, (_OLD_MCP if _mcp_lacks_file_tool(said) else said)
    if isinstance(answer, dict) and answer.get('success'):
        return True, answer, ''
    return False, None, 'MCP Zalo trả kết quả lạ: ' + json.dumps(answer, ensure_ascii=False)[:200]


async def send_files(
    conn_id: str,
    home: str,
    thread_id: str,
    files: list[Path],
    thread_type: int = 0,
    caption: str = '',
) -> tuple[bool, object, str]:
    """Send files that are not pictures with the `zalo_send_file` MCP tool of connection `conn_id`,
    answering `(ok, data, error)` like `run_cli`.

    The files are copied into a private sub-folder of the outbox, the tool is called, and the
    sub-folder is deleted afterwards whatever the outcome. The MCP gives up after 60 seconds with no
    confirmation from Zalo and then sends NOTHING, so a reported failure surely sent nothing; only a
    timeout of the MCP call itself (120 seconds) carries `TIMEOUT_MARK`."""
    channel = _optional('zalo_personal_channel')
    if isinstance(channel, Exception):
        return False, None, f'không nạp được kênh Zalo ({type(channel).__name__})'
    connection = channel.ket_noi_theo_id(conn_id)
    if not connection:
        return False, None, f"kết nối Zalo '{conn_id}' không còn bật"
    folder = outbox_dir(home) / uuid.uuid4().hex
    try:
        try:
            copies = _stage_files(folder, files)
        except OSError as exc:
            return False, None, f'không chép được file vào hộp gửi Zalo ({exc})'
        arguments = {
            'threadId': str(thread_id),
            'threadType': int(thread_type),
            'paths': copies,
            'caption': caption or '',
        }
        return await _call_send_file(channel, connection, arguments)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
