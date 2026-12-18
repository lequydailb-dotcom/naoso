"""Run NAOTA's own Zalo CLI (`naota-zalo`) on behalf of the Zalo plugins (`zalo-image`, `zalo-group`).

Why it exists: the MCP send tool only carries text, yet the CLI behind it can already send images
and files, tag people (`msg send --mention`), write group notes (`group note-create`), set reminders
(`reminder create`) and create polls (`poll create`). So NAOTA invokes that very CLI with the
matching sub-command and with `HOME` set to the session folder of the signed-in Zalo connection
(see `zalo_login.py`). No protocol is reimplemented and the owner never scans a QR code twice.

The CLI is NAOTA's own build (github.com/vuongtex/naota-zalo, replacing the third-party
zalo-agent-cli 1.6.2), installed from the tarball of a release tag; only zca-js underneath follows
the official npm release. To move to a new CLI version, tag a release there and update ALL THREE
pins: the catalog, `CLI_PACKAGE` below and `_CLI_PACKAGE` in zalo_login.py.

Pitfalls, each one met in practice or nearly:

* On Windows `npx` is `npx.cmd`. Going through `cmd.exe /c` lets cmd interpret `& | < > ^ % !`
  inside arguments, and message text is free text ("Họp & chốt", "giảm 50%"), so that is both a
  bug and a command-injection hole. NAOTA runs `node npx-cli.js` directly and falls back to cmd
  only when that file is missing, in which case dangerous arguments are refused, not escaped.
* An argument starting with "-" ("- Họp lúc 9h") is taken for a flag by Commander; `--` is put in
  front of the positional arguments to stop that.
* The CLI exits with code 0 even when Zalo refuses (see `interpret`).
* Files other than pictures (xlsx, pdf, docx, zip, mp4...) do not go through the CLI. Zalo
  confirms their upload only over the live connection (`file_done` event), which a one-shot CLI run
  never opens, so before naota-zalo 1.4.0 it waited until killed at 120 seconds (an Excel file for
  staff hung twice). Opening a connection inside the CLI is no fix either: Zalo keeps one web
  connection per account, and the MCP serving the inbox quits when pushed off. Files therefore go
  through the `zalo_send_file` tool of the MCP process that holds the connection (`send_files`).
  Pictures still use the CLI.
* Speed: each `npx -y <package>` costs about 3 seconds just to start (measured on Windows), and
  because the Zalo session HOME is its own folder, npx on Linux may even download the package again
  into that HOME's cache. NAOTA therefore installs ONE pinned copy into its own folder
  (`install_dir`) in the background and runs `node index.js` directly; until that is done, npx is
  used as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, List, Optional, Tuple

import npx_cache
import winproc

CONNECTOR_ID = 'zalo'
# Pinned to exactly the build the Zalo connector runs (see the module docstring for the 3 pins).
CLI_PACKAGE = 'https://codeload.github.com/vuongtex/naota-zalo/tar.gz/refs/tags/v1.11.0'
# Package name inside the pinned package.json, i.e. its folder under node_modules.
CLI_NAME = 'naota-zalo'
# Uploads to Zalo can be slow, but not endlessly so.
DEFAULT_TIMEOUT = 120
# Tail of the timeout message; `is_timeout` looks for it.
TIMEOUT_MARK = 'giây chưa xong'
AUTO_INSTALL = True  # tests switch this off so nothing is really installed
INSTALL_TIMEOUT = 300  # seconds allowed for one `npm install`
# After a failed install, wait this long before trying again instead of retrying on every reply.
INSTALL_RETRY = 1800
# Written only once an install has completed; a half-finished install (power cut) lacks it.
_INSTALL_MARK = '.naota-installed'
_install_state: dict = {'task': None, 'failed_at': 0.0}
# Install folders of the previous package under `tools/`, removed once the new one is in place.
_RETIRED_INSTALL_DIRS = ('zalo-agent-cli',)

# Characters cmd.exe acts on even inside double quotes (or when an argument without spaces is
# passed unquoted).
_CMD_SPECIAL = re.compile(r'[&|<>^%!"\r\n]')
_COLOR_CODES = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


def home_of(conn: Optional[dict]) -> str:
    """Session folder of one Zalo connection in its full form (with `env`, as
    `zalo_personal_channel.ket_noi_theo_id` returns it); "" when unknown."""
    variables = (conn or {}).get('env') or {}
    return str(variables.get('HOME') or variables.get('USERPROFILE') or '')


def connections() -> List[dict]:
    """The ENABLED Zalo connections as `[{id, label, home}]`, `home` being the session folder.

    Reads `mcp_store.resolved()` rather than `list_connections()`: the public listing hides
    `config`, which is where the HOME path lives, and `resolved()` already applies the fallback for
    a connection without a home_dir. Copying that rule here would let two versions drift apart.
    """
    try:
        import mcp_store
    except Exception:
        return []
    found = []
    for entry in mcp_store.resolved(enabled_only=True):
        if entry.get('connector_id') != CONNECTOR_ID:
            continue
        session_home = home_of(entry)
        if not session_home:
            continue
        found.append(
            {'id': entry['id'], 'label': entry.get('label') or 'Zalo', 'home': session_home}
        )
    return found


def pick_connection(conns: List[dict], connection_id: str = '') -> Tuple[Optional[dict], str]:
    """Settle on ONE connection to send from, as `(connection, "")` or `(None, reason)`.

    With several accounts a guess could send under someone else's name; asking back is far cheaper.
    """
    wanted = str(connection_id or '').strip()
    if wanted:
        matches = [candidate for candidate in conns if candidate['id'] == wanted]
        if matches:
            return matches[0], ''
        return None, f"không có kết nối Zalo nào id '{wanted}'."
    if len(conns) == 1:
        return conns[0], ''
    listing = '; '.join(f"{c['label']} (id={c['id']})" for c in conns)
    return (
        None,
        f'đang có {len(conns)} tài khoản Zalo, hãy nêu rõ connection_id. Danh sách: {listing}',
    )


def check() -> Optional[str]:
    """Why the feature cannot be used yet, in words the owner can act on, or None when ready."""
    if not shutil.which('npx'):
        return (
            'Máy chạy Naota chưa có Node.js 20+ (lệnh npx) nên chưa dùng được tính năng này. '
            'Cài tại nodejs.org rồi thử lại.'
        )
    if connections():
        return None
    return (
        "Chưa đấu tài khoản Zalo nào. Vào trang Kết nối, chọn 'Zalo Agent MCP', "
        'quét QR bằng app Zalo rồi gọi lại tool này.'
    )


# ---- Pinned local install -----------------------------------------------------------------------


def install_dir() -> Path:
    """Where NAOTA installs its pinned copy of the CLI. It sits in the state folder (a volume on
    Docker), so it survives restarts and image updates."""
    import config

    return Path(config.STATE_DIR) / 'tools' / CLI_NAME


def _entry_script(install_root: Path) -> Path:
    return install_root / 'node_modules' / CLI_NAME / 'src' / 'index.js'


def cli_entry() -> Optional[Path]:
    """`index.js` of the installed copy, or None while the install is unfinished or belongs to
    another pin (a new pin means installing again)."""
    install_root = install_dir()
    try:
        installed_pin = (install_root / _INSTALL_MARK).read_text(encoding='utf-8').strip()
    except OSError:
        return None
    if installed_pin != CLI_PACKAGE:
        return None
    script = _entry_script(install_root)
    return script if script.is_file() else None


def direct_command() -> Optional[List[str]]:
    """`[node, index.js]` once installed: no npx package lookup per run, and no cmd.exe on Windows."""
    script = cli_entry()
    node = shutil.which('node')
    return [node, str(script)] if script and node else None


def _node_script_command(npm_bin_script: str) -> Optional[List[str]]:
    """`[node, <node dir>/node_modules/npm/bin/<script>]` when that script exists, else None."""
    node = shutil.which('node')
    if not node:
        return None
    script = Path(node).parent / 'node_modules' / 'npm' / 'bin' / npm_bin_script
    return [node, str(script)] if script.is_file() else None


def npm_command() -> Optional[List[str]]:
    """The command prefix for npm, chosen like `npx_command`. On Windows without npm-cli.js this
    returns None and the background install is skipped (npx still works) instead of handing paths
    to cmd.exe."""
    npm_path = shutil.which('npm')
    if not npm_path:
        return None
    if os.name != 'nt':
        return [npm_path]
    return _node_script_command('npm-cli.js')


async def _reap(child) -> None:
    """Kill a child that ran out of time and collect it, so no pipe is left open (Windows prints
    a traceback at cleanup otherwise)."""
    with contextlib.suppress(Exception):
        child.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(child.wait(), 5)


def _prepare_install_dir(install_root: Path) -> bool:
    try:
        install_root.mkdir(parents=True, exist_ok=True)
        manifest = install_root / 'package.json'
        if not manifest.exists():
            manifest.write_text('{"name": "naota-zalo-cli", "private": true}\n', encoding='utf-8')
        # A stale mark must not survive a new attempt.
        (install_root / _INSTALL_MARK).unlink(missing_ok=True)
    except OSError as exc:
        print(f'[zalo-cli] không tạo được thư mục cài: {exc}', file=sys.stderr)
        return False
    return True


async def _install() -> bool:
    prefix = npm_command()
    if prefix is None:
        return False
    install_root = install_dir()
    if not _prepare_install_dir(install_root):
        return False
    npm_args = [
        'install',
        '--prefix',
        str(install_root),
        '--no-audit',
        '--no-fund',
        '--no-package-lock',
        '--loglevel=error',
        CLI_PACKAGE,
    ]
    child = await asyncio.create_subprocess_exec(
        *prefix,
        *npm_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
        **winproc.kwargs_no_window(),
    )
    try:
        _stdout, stderr = await asyncio.wait_for(child.communicate(), timeout=INSTALL_TIMEOUT)
    except asyncio.TimeoutError:
        await _reap(child)
        print(f'[zalo-cli] cài quá {INSTALL_TIMEOUT} giây, bỏ', file=sys.stderr)
        return False
    if child.returncode != 0:
        details = _COLOR_CODES.sub('', (stderr or b'').decode('utf-8', 'replace')).strip()
        print('[zalo-cli] cài lỗi: ' + details[-300:], file=sys.stderr)
        return False
    if not _entry_script(install_root).is_file():
        print('[zalo-cli] cài xong nhưng không thấy index.js', file=sys.stderr)
        return False
    (install_root / _INSTALL_MARK).write_text(CLI_PACKAGE, encoding='utf-8')
    _remove_retired_installs(install_root)
    return True


def _remove_retired_installs(install_root: Path) -> None:
    """Delete installs of the RETIRED package next to `root` (such as `tools/zalo-agent-cli`).
    Nothing runs them any more, yet their node_modules weigh a hundred MB in the state folder.
    Runs only after the new install succeeded; a failed delete (Windows file locks) waits for the
    next time."""
    for folder_name in _RETIRED_INSTALL_DIRS:
        retired = install_root.parent / folder_name
        if retired == install_root or not retired.is_dir():
            continue
        shutil.rmtree(retired, ignore_errors=True)


async def _install_guarded() -> None:
    try:
        installed = await _install()
    except Exception as exc:  # noqa: BLE001 - a background install must never break a running turn
        print(f'[zalo-cli] cài lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)
        installed = False
    if not installed:
        _install_state['failed_at'] = time.time()
        return
    print('[zalo-cli] đã cài xong bản ghim, từ nay chạy thẳng bằng Node', file=sys.stderr)


def start_install() -> None:
    """Install the pinned CLI into `install_dir` in the BACKGROUND, once, so later runs use Node
    directly. Safe to call any time: it does nothing when already installed, already installing,
    recently failed (within `INSTALL_RETRY`) or outside an event loop. The current turn does NOT
    wait for it and keeps using npx."""
    if not AUTO_INSTALL:
        return
    if cli_entry() is not None:
        return
    running = _install_state['task']
    if running is not None and not running.done():
        return
    since_failure = time.time() - float(_install_state['failed_at'])
    if since_failure < INSTALL_RETRY:
        return
    try:
        event_loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if npm_command() is not None:
        _install_state['task'] = event_loop.create_task(_install_guarded())


# ---- Building and running a command -------------------------------------------------------------


def npx_command() -> Optional[List[str]]:
    """The command prefix for npx. On Windows it runs `node npx-cli.js` DIRECTLY so cmd.exe never
    sees the arguments (see the module docstring); `cmd.exe /c npx.cmd` is the fallback only when
    that script is missing, and `run_cli` then refuses dangerous arguments."""
    npx_path = shutil.which('npx')
    if not npx_path:
        return None
    if os.name != 'nt':
        return [npx_path]
    return _node_script_command('npx-cli.js') or ['cmd.exe', '/c', npx_path]


def build_argv(
    command: List[str], positionals: Optional[List[str]] = None, options: Optional[List[str]] = None
) -> Optional[List[str]]:
    """Assemble `node index.js --json <sub-command> ...` (installed copy) or
    `npx -y --prefer-offline <package> --json <sub-command> ...`.

    `command` is the sub-command (`["msg", "send"]`), `positionals` is FREE text such as the
    message, `options` are flags NAOTA's own code writes (`["-t", "1", "--mention", "0:123:5"]`).

    The order matters to Commander, the CLI's argument parser. A variadic flag
    (`--mention <specs...>`) swallows everything after it, positionals included, so positionals
    normally come FIRST and flags after. But a positional starting with "-" ("- Họp lúc 9h") would
    be read as a flag, so in that case the flags come first, then `--`, then the positionals.
    """
    prefix = direct_command()
    if prefix:
        argv = [*prefix, '--json', *command]
    else:
        runner = npx_command()
        if runner is None:
            return None
        # --prefer-offline: a tag-pinned package never changes, so use the cached copy instead of
        # asking GitHub again (on a slow network npx sat through every retry, 77 seconds measured,
        # before falling back to the cache).
        argv = [*runner, '-y', '--prefer-offline', CLI_PACKAGE, '--json', *command]
    free_text = [str(value) for value in positionals or []]
    flags = [str(value) for value in options or []]
    if any(value.startswith('-') for value in free_text):
        return argv + flags + ['--'] + free_text
    return argv + free_text + flags


def uses_cmd(argv: List[str]) -> bool:
    if not argv:
        return False
    return os.path.basename(argv[0]).lower() == 'cmd.exe'


def unsafe_for_cmd(argv: List[str]) -> Optional[str]:
    """When the command would pass through cmd.exe and an argument holds a character cmd acts on,
    return why, so it is stopped before running."""
    if not uses_cmd(argv):
        return None
    # argv[:3] is `cmd.exe /c npx.cmd`; everything after is passed on.
    if not any(_CMD_SPECIAL.search(arg) for arg in argv[3:]):
        return None
    return (
        'máy Windows này không có sẵn npx-cli.js nên nội dung có ký tự & | < > ^ % ! " hoặc xuống '
        'dòng không gửi an toàn được. Bỏ các ký tự đó đi, hoặc cài lại Node.js 20+ bản chuẩn.'
    )


def _text_of(raw: Optional[bytes]) -> str:
    return (raw or b'').decode('utf-8', 'replace')


async def run(
    argv: List[str], home: str, timeout: int = DEFAULT_TIMEOUT
) -> Tuple[Optional[int], Optional[str], str]:
    """Run one sub-command with HOME pointing at the Zalo session. Returns
    `(exit code, stdout, stderr)`, or `(None, None, reason)` on timeout."""
    child_env = {**os.environ, 'HOME': home, 'USERPROFILE': home}
    child = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
        env=child_env,
        **winproc.kwargs_no_window(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(child.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _reap(child)
        return None, None, f'quá {timeout} {TIMEOUT_MARK}'
    return child.returncode, _text_of(stdout), _text_of(stderr)


def parse_json(text: str) -> Any:
    """The JSON in the CLI's output. Status lines may surround it, so failing a whole-text parse,
    the first `{...}` or `[...]` block that parses is taken. None when there is none (callers treat
    that as unreadable rather than guessing)."""
    body = str(text or '').strip()
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    starts = (pos for pos, char in enumerate(body) if char in '{[')
    for pos in starts:
        try:
            value, _end = decoder.raw_decode(body[pos:])
        except ValueError:
            continue
        return value
    return None


def _failure_reason(out: Optional[str], err: str) -> str:
    """Why a run that printed no JSON failed: the "✗ ..." lines, from stderr (naota-zalo) or
    stdout (the old 1.6.2, e.g. "✗ Not logged in" without a session), else the output's tail."""
    stderr_clean = _COLOR_CODES.sub('', err or '')
    stdout_clean = _COLOR_CODES.sub('', out or '')
    marked = []
    for line in (stderr_clean + '\n' + stdout_clean).splitlines():
        if '✗' not in line:
            continue
        reason = line.strip().lstrip('✗').strip()
        if reason:
            marked.append(reason)
    if marked:
        return '; '.join(marked)
    return stderr_clean.strip()[-300:] or (out or '').strip()[-300:] or 'không có phản hồi'


def interpret(rc: Optional[int], out: Optional[str], err: str) -> Tuple[bool, Any, str]:
    """Turn the result of one `--json` CLI command into `(ok, data, error)`.

    IMPORTANT: this CLI does NOT exit non-zero when a command fails. Every command is wrapped in
    `try { ... } catch (e) { error(e.message) }`, and `error()` merely prints a "✗ ..." line to
    stderr and exits 0 (see `src/utils/output.js`; the old 1.6.2 printed to stdout). Trusting
    `rc == 0` alone would report "sent" for refused messages too. In `--json` mode a SUCCESSFUL
    command always prints JSON to stdout and a failed one prints nothing there, so success means
    exit code 0 AND JSON. The error text comes from the "✗" lines.
    """
    if rc is None:
        # `run` timed out; `err` already says so and carries TIMEOUT_MARK.
        return False, None, f'Zalo {err}'
    if rc == 0:
        parsed = parse_json(out)
        if parsed is not None:
            return True, parsed, ''
        return False, None, _failure_reason(out, err)
    tail = _COLOR_CODES.sub('', err or out or '').strip()[-400:]
    return False, None, f'CLI Zalo thoát mã {rc}. {tail}'


def is_timeout(err: str) -> bool:
    """Did this fail by running out of time? Then the message may ALREADY be out (the CLI sent it
    and was killed afterwards), so the caller must NOT resend it another way."""
    return TIMEOUT_MARK in str(err or '')


async def run_cli(
    conn: dict,
    command: List[str],
    positionals: Optional[List[str]] = None,
    options: Optional[List[str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Tuple[bool, Any, str]:
    """Run one Zalo command inside the session of `conn` (`{"home": ...}`) and return
    `(ok, JSON data, error)`. The error is always a sentence a person can read, never a traceback."""
    session_home = str((conn or {}).get('home') or '')
    if not session_home:
        return False, None, 'kết nối Zalo này chưa có thư mục phiên'
    if direct_command() is None:
        start_install()
    command_line = build_argv(command, positionals, options)
    if command_line is None:
        return False, None, 'máy chưa có Node.js 20+ (lệnh npx)'
    refusal = unsafe_for_cmd(command_line)
    if refusal:
        return False, None, refusal
    exit_code, stdout_text, stderr_text = await run(command_line, session_home, timeout)
    failed = exit_code is not None and exit_code != 0
    if failed and '--prefer-offline' in command_line and npx_cache.stale_metadata(stderr_text):
        # The npm metadata cached in this Zalo home is older than a dependency release the CLI
        # needs (ETARGET). One online run refreshes that cache, and later runs are fine offline.
        online = npx_cache.online_args(command_line)
        exit_code, stdout_text, stderr_text = await run(online, session_home, timeout)
    return interpret(exit_code, stdout_text, stderr_text)


# ---- Sending FILES through the MCP (naota-zalo >= 1.4.0), see the module docstring -------------

SEND_FILE_TOOL = 'zalo_send_file'
# Same as OUTBOX_DIR in naota-zalo: the tool only accepts files inside this folder.
OUTBOX_PARTS = ('.zalo-agent-cli', 'outbox')
# Suffixes zca-js uploads as pictures/GIFs: the link comes back in the HTTP answer itself, no live
# connection needed.
_PICTURE_SUFFIXES = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}


def needs_live_confirm(path) -> bool:
    """Must Zalo confirm this file over the live connection (everything but jpg/png/webp/gif)?"""
    suffix = Path(str(path)).suffix.lower()
    return suffix not in _PICTURE_SUFFIXES


def outbox_dir(home: str) -> Path:
    """The Zalo session's outbox. `zalo_send_file` only sends files from here, which keeps the
    model from sending arbitrary files off the server."""
    return Path(home, *OUTBOX_PARTS)


def _mcp_lacks_file_tool(reason: str) -> bool:
    lowered = reason.lower()
    if SEND_FILE_TOOL not in lowered:
        return False
    return 'not found' in lowered or 'unknown' in lowered


def _stage_files(staging_dir: Path, files: List[Path]) -> List[str]:
    """Copy the files into `box` and return their new paths. Two files with the same name both
    reach Zalo: the later one gets its position added instead of overwriting the first."""
    staging_dir.mkdir(parents=True)
    staged, taken = [], set()
    for position, source in enumerate(files, start=1):
        name = Path(source).name
        if name.lower() in taken:
            name = f'{Path(name).stem} ({position}){Path(name).suffix}'
        taken.add(name.lower())
        target = staging_dir / name
        shutil.copyfile(source, target)
        staged.append(str(target))
    return staged


async def send_files(
    conn_id: str,
    home: str,
    thread_id: str,
    files: List[Path],
    thread_type: int = 0,
    caption: str = '',
) -> Tuple[bool, Any, str]:
    """Send non-picture files with the `zalo_send_file` MCP tool of connection `conn_id`,
    returning `(ok, data, error)` like `run_cli`.

    The files are copied into a private sub-folder of the outbox, the tool is called, and the
    sub-folder is removed afterwards whatever happened. The MCP gives up after 60 seconds without
    Zalo's confirmation and then sends NOTHING, so a reported failure means certainly not sent; only
    a timeout of the MCP call itself (120 seconds) carries `TIMEOUT_MARK`.
    """
    try:
        import zalo_personal_channel
    except Exception as exc:  # noqa: BLE001
        return False, None, f'không nạp được kênh Zalo ({type(exc).__name__})'
    connection = zalo_personal_channel.ket_noi_theo_id(conn_id)
    if not connection:
        return False, None, f"kết nối Zalo '{conn_id}' không còn bật"
    staging_dir = outbox_dir(home) / uuid.uuid4().hex
    try:
        try:
            staged = _stage_files(staging_dir, files)
        except OSError as exc:
            return False, None, f'không chép được file vào hộp gửi Zalo ({exc})'
        tool_args = {
            'threadId': str(thread_id),
            'threadType': int(thread_type),
            'paths': staged,
            'caption': caption or '',
        }
        try:
            result = await zalo_personal_channel._goi(connection, SEND_FILE_TOOL, tool_args)
        except TimeoutError as exc:
            return False, None, f'quá 120 {TIMEOUT_MARK} ({exc})'
        except Exception as exc:  # noqa: BLE001 - every failure must become a readable sentence
            reason = re.sub(r'^\s*Error:\s*', '', str(exc)).strip() or type(exc).__name__
            if not _mcp_lacks_file_tool(reason):
                return False, None, reason
            return (
                False,
                None,
                'kết nối Zalo đang chạy bản naota-zalo cũ chưa có tool gửi file. Cập nhật Naota '
                'rồi tắt-bật lại kết nối Zalo ở trang Kết nối (không phải quét QR lại).',
            )
        if isinstance(result, dict) and result.get('success'):
            return True, result, ''
        shown = json.dumps(result, ensure_ascii=False)[:200]
        return False, None, f'MCP Zalo trả kết quả lạ: {shown}'
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
