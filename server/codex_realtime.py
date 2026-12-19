"""A long-lived `codex app-server` for ChatGPT Live (voice-call-spec section 3.2).

ChatGPT Live runs on the user's ChatGPT PLAN through the Codex CLI's realtime interface. Naota speaks
JSON-RPC with `codex app-server` over stdin/stdout, while the audio goes STRAIGHT from the browser to OpenAI
over WebRTC. Naota only relays the SDP handshake and reads the text notifications, so it never holds a
token: the app-server takes care of the login itself.

Why one process for the whole server: starting app-server costs about a second and loads all of Codex's
MCP configuration, while opening a thread costs a tenth of that. Each call (and each reconnect after a
silence cut-off) opens its OWN thread; reusing a thread for a second `realtime/start` breaks ICE.

It always runs with `-c features.realtime_conversation=true`. Codex before 0.159 (Docker pins 0.153.4)
marks that flag "under development" and leaves it off, answering "thread does not support realtime
conversation". From 0.159 the flag is stable and passing it does no harm.

Stdout is read on a daemon thread (the pattern of codex_models and antigravity_cli) and handed to asyncio
with `loop.call_soon_threadsafe`. Requests the server sends back (approve a command, approve a file...)
are REFUSED at once: a Naota realtime session never lets Codex work on the machine by itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import re
import subprocess
import sys
import threading


def _say(vi_text: str, en_text: str) -> str:
    """An on-screen error in the interface language (see `localefmt.chu`)."""
    import localefmt

    return localefmt.chu(vi_text, en_text)


REALTIME_FLAG = ['-c', 'features.realtime_conversation=true']
INIT_TIMEOUT = 20.0  # seconds allowed for the initialize handshake
_REFUSAL = {'code': -32000, 'message': 'Naota không cho phiên realtime tự làm việc trên máy.'}


class AppServerError(RuntimeError):
    """The app-server answered with an error or the process is gone. The message is readable and the
    route hands it straight to the user."""


def _no_window() -> int:
    flags = 0
    with contextlib.suppress(Exception):
        import codex_models

        flags = codex_models._no_window()
    return flags


def _codex_env(codex_home: str | None = None) -> dict | None:
    """The CODEX_HOME Naota detected (claude_cli.codex_env); None inherits the environment as before.

    `codex_home` is the folder of an extra ChatGPT account (plan_accounts): the call then runs on that
    account's login."""
    environment = None
    with contextlib.suppress(Exception):
        import claude_cli

        home_args = (codex_home,) if codex_home else ()
        environment = claude_cli.codex_env(*home_args)
    return environment


def _post(loop, callback, *args) -> None:
    """Run `fn` on the asyncio loop from the reader thread; a closed loop means the session ended."""
    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(callback, *args)


def _resolve(future, message: dict) -> None:
    if not future.done():
        future.set_result(message)


def _fail(future, error: Exception) -> None:
    if not future.done():
        future.set_exception(error)


def _error_text(error) -> str:
    return str(error.get('message') if isinstance(error, dict) else error)


class AppServer:
    def __init__(self, cli: str, popen_factory=subprocess.Popen, codex_home: str | None = None):
        self.cli, self.codex_home, self.proc = cli, codex_home or None, None
        self._make_process = popen_factory
        self._guard = threading.Lock()
        self._last_id = 0
        self._waiting: dict[int, tuple] = {}
        self._listeners: dict[str, tuple] = {}
        self._broken = False
        self._ready = False
        self._boot_lock: asyncio.Lock | None = None

    # Lifecycle

    @property
    def alive(self) -> bool:
        running = False
        if self.proc is not None and not self._broken:
            with contextlib.suppress(Exception):
                running = self.proc.poll() is None
        return running

    async def ensure_started(self) -> None:
        # Created lazily: the lock must belong to the loop that first uses it.
        self._boot_lock = self._boot_lock or asyncio.Lock()
        async with self._boot_lock:
            if self.alive and self._ready:
                return
            self._spawn()
            hello = {
                'clientInfo': {'name': 'naota', 'title': 'NAOTA', 'version': '1.0'},
                'capabilities': {'experimentalApi': True},
            }
            await self.request('initialize', hello, timeout=INIT_TIMEOUT)
            self._write({'method': 'initialized', 'params': {}})
            self._ready = True

    def _spawn(self) -> None:
        self._broken = False
        self.proc = self._make_process(
            [self.cli, *REALTIME_FLAG, 'app-server'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
            creationflags=_no_window(),
            env=_codex_env(self.codex_home),
        )
        reader = threading.Thread(target=self._reader, name='naota-codex-realtime', daemon=True)
        reader.start()

    def close(self) -> None:
        running, self.proc = self.proc, None
        self._broken = True
        if running is not None:
            with contextlib.suppress(Exception):
                running.kill()

    # Sending and receiving

    def _write(self, message: dict):
        payload = json.dumps(message, ensure_ascii=False) + '\n'
        with self._guard:
            if self._broken or self.proc is None:
                raise AppServerError(
                    _say('Codex app-server không chạy.', 'The Codex app-server is not running.')
                )
            try:
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except Exception as exc:
                self._broken = True
                raise AppServerError(
                    _say(
                        f'Không gửi được cho Codex app-server: {exc}',
                        f'Could not send to the Codex app-server: {exc}',
                    )
                )

    def _reserve(self, loop, future) -> int:
        with self._guard:
            self._last_id += 1
            request_id = self._last_id
            self._waiting[request_id] = (loop, future)
        return request_id

    async def request(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        event_loop = asyncio.get_running_loop()
        answer = event_loop.create_future()
        request_id = self._reserve(event_loop, answer)
        try:
            self._write({'method': method, 'id': request_id, 'params': params or {}})
            reply = await asyncio.wait_for(answer, timeout)
        except asyncio.TimeoutError:
            seconds = int(timeout)
            raise AppServerError(
                _say(
                    f'Codex app-server không trả lời {method} sau {seconds} giây.',
                    f'The Codex app-server did not answer {method} within {seconds} seconds.',
                )
            )
        finally:
            with self._guard:
                self._waiting.pop(request_id, None)
        if reply.get('error'):
            raise AppServerError(_error_text(reply['error']))
        return reply.get('result') or {}

    def subscribe(self, thread_id: str) -> 'asyncio.Queue[dict]':
        """A queue that receives every notification whose `params.threadId` is `thread_id`, plus `_exit`
        when the process dies."""
        inbox: asyncio.Queue = asyncio.Queue()
        owner_loop = asyncio.get_running_loop()
        with self._guard:
            self._listeners[str(thread_id)] = (owner_loop, inbox)
        return inbox

    def unsubscribe(self, thread_id: str) -> None:
        with self._guard:
            self._listeners.pop(str(thread_id), None)

    def _on_response(self, message: dict) -> None:
        with self._guard:
            waiter = self._waiting.get(message['id'])
        if waiter:
            loop, future = waiter
            _post(loop, _resolve, future, message)

    def _on_server_request(self, message: dict) -> None:
        # Approvals of commands or files and dynamic tool calls from the server: always refused.
        with contextlib.suppress(AppServerError):
            self._write({'id': message['id'], 'error': dict(_REFUSAL)})

    def _on_notification(self, message: dict) -> None:
        thread_id = str((message.get('params') or {}).get('threadId') or '')
        with self._guard:
            listener = self._listeners.get(thread_id)
        if listener:
            loop, inbox = listener
            _post(loop, inbox.put_nowait, message)

    def _dispatch(self, line: str) -> None:
        message = None
        with contextlib.suppress(Exception):
            message = json.loads(line)
        if not isinstance(message, dict):
            return
        if 'id' not in message:
            handle = self._on_notification
        elif 'method' in message:
            handle = self._on_server_request
        else:
            handle = self._on_response
        handle(message)

    def _wind_down(self, watched) -> None:
        if watched is self.proc:
            self._broken = True
        with self._guard:
            waiters = list(self._waiting.values())
            listeners = list(self._listeners.values())
        for loop, future in waiters:
            gone = AppServerError(
                _say('Codex app-server đã thoát.', 'The Codex app-server exited.')
            )
            _post(loop, _fail, future, gone)
        for loop, inbox in listeners:
            _post(loop, inbox.put_nowait, {'method': '_exit', 'params': {}})

    def _reader(self) -> None:
        watched = self.proc
        try:
            for line in iter(watched.stdout.readline, ''):
                self._dispatch(line)
        except Exception as exc:  # pragma: no cover - the pipe broke unexpectedly
            print(f'[codex realtime] đọc stdout lỗi: {exc}', file=sys.stderr)
        finally:
            self._wind_down(watched)


# One process for the whole server, one per ChatGPT account.
_SERVER: AppServer | None = None  # account 1 (~/.codex)
# Extra ChatGPT accounts (plan_accounts): a call moves to the next account once one runs out, and an
# app-server keeps the login of the CODEX_HOME it started with, so each account has its own process.
_EXTRA: dict[str, AppServer] = {}
_popen_factory = subprocess.Popen

# Oldest Codex that runs ChatGPT Live. Measured: 0.147 sends an extra `session.model` that OpenAI rejects
# ("Field session.model is not allowed for this Codex realtime session"); 0.153.4 (the Docker pin) and
# 0.159.3 work.
MIN_VERSION = (0, 153, 0)
_VERSIONS: dict[tuple, tuple | None] = {}
_LAST_CLI_REASON = 'no_cli'
_VERSION_RE = re.compile(r'(\d+)\.(\d+)\.(\d+)')


def _ask_version(binary: str) -> tuple | None:
    printed = ''
    with contextlib.suppress(Exception):
        printed = subprocess.run(
            [binary, '--version'],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=_no_window(),
        ).stdout
    match = _VERSION_RE.search(printed or '')
    return tuple(int(part) for part in match.groups()) if match else None


def _version_of(binary: str) -> tuple | None:
    """(major, minor, patch) of a Codex binary, remembered per (path, mtime)."""
    cache_key = None
    with contextlib.suppress(OSError):
        cache_key = (binary, os.stat(binary).st_mtime)
    if cache_key is not None and cache_key not in _VERSIONS:
        _VERSIONS[cache_key] = _ask_version(binary)
    return _VERSIONS.get(cache_key)


def _known_locations() -> list:
    home = pathlib.Path.home()
    appdata = pathlib.Path(os.environ.get('APPDATA', '') or home)
    codex_dir = home / '.codex'
    return [
        codex_dir / '.sandbox-bin' / 'codex.exe',
        codex_dir / 'plugins' / '.plugin-appserver' / 'codex.exe',
        appdata / 'npm' / 'codex.cmd',
        appdata / 'npm' / 'codex.exe',
        codex_dir / '.sandbox-bin' / 'codex',
    ]


def _located_by_claude_cli() -> list:
    found: list = []
    with contextlib.suppress(Exception):
        import claude_cli

        preferred = claude_cli.find_codex_cli()
        if preferred:
            found.append(preferred)
        on_path = claude_cli.tim_binary('codex')
        # The Microsoft Store stub under WindowsApps is not a real Codex.
        if on_path and 'windowsapps' not in on_path.lower():
            found.append(on_path)
    return found


def _exists(location: pathlib.Path) -> bool:
    present = False
    with contextlib.suppress(Exception):
        present = location.exists()
    return present


def _candidate_clis() -> list[str]:
    """Every Codex on the machine. A Windows machine often has several at once (Codex Desktop keeps its
    own copy in ~/.codex, npm installs another), and the one `find_codex_cli` prefers is not always
    the newest."""
    paths = _located_by_claude_cli()
    paths += [str(location) for location in _known_locations() if _exists(location)]
    distinct: list[str] = []
    keys = set()
    for path in paths:
        normalized = os.path.normcase(os.path.abspath(path))
        if normalized not in keys:
            keys.add(normalized)
            distinct.append(path)
    return distinct


def _find_cli() -> str | None:
    """The NEWEST Codex on the machine that can run ChatGPT Live, or None (the reason is in
    _LAST_CLI_REASON)."""
    global _LAST_CLI_REASON
    candidates = _candidate_clis()
    newest_path, newest_version = None, None
    for path in candidates:
        version = _version_of(path)
        good_enough = bool(version) and version >= MIN_VERSION
        if good_enough and (newest_version is None or version > newest_version):
            newest_path, newest_version = path, version
    reason_when_none = 'old_cli' if candidates else 'no_cli'
    _LAST_CLI_REASON = '' if newest_path else reason_when_none
    return newest_path


def _missing_cli_error() -> AppServerError:
    if _LAST_CLI_REASON == 'old_cli':
        return AppServerError(
            _say(
                'Codex CLI trên máy đã cũ (cần bản 0.153 trở lên) nên chưa dùng được ChatGPT Live. Cập nhật Codex rồi thử lại.',
                'The Codex CLI on this machine is too old (0.153 or newer is needed) for ChatGPT Live. Update Codex and try again.',
            )
        )
    return AppServerError(
        _say(
            'Chưa cài Codex CLI nên chưa dùng được ChatGPT Live. Cài Codex rồi nối ChatGPT ở trang Models.',
            'Codex CLI is not installed, so ChatGPT Live is unavailable. Install Codex, then connect ChatGPT on the Models page.',
        )
    )


async def get_app_server(codex_home: str | None = None) -> AppServer:
    """The running app-server, or a new one when there is none or it died. `codex_home`: an extra
    ChatGPT account."""
    global _SERVER
    account = str(codex_home or '')
    existing = _EXTRA.get(account) if account else _SERVER
    if existing is not None and existing.alive and existing._ready:
        return existing
    binary = _find_cli()
    if not binary:
        raise _missing_cli_error()
    if existing is not None:
        existing.close()
    fresh = AppServer(binary, popen_factory=_popen_factory, codex_home=account or None)
    await fresh.ensure_started()
    if account:
        _EXTRA[account] = fresh
        return fresh
    _SERVER = fresh
    return fresh


def _codex_logged_in() -> bool:
    signed_in = False
    with contextlib.suppress(Exception):
        import openai_oauth

        auth_file = openai_oauth._codex_auth_path()
        # A file of a few bytes is an empty or broken login, not a session.
        signed_in = auth_file.exists() and auth_file.stat().st_size > 20
    return signed_in


def _has_chatgpt_login(cfg: dict) -> bool:
    saved = ((cfg or {}).get('model') or {}).get('openai_oauth') or {}
    if saved.get('access_token') or saved.get('refresh_token'):
        return True
    return _codex_logged_in()


def realtime_available(cfg: dict) -> tuple[bool, str]:
    """Whether ChatGPT Live can be used: (True, "") or (False, "no_cli" | "no_login" | "locked").

    No network call: it only checks for a Codex CLI and a ChatGPT login (the token Naota connected on
    the Models page, or a `codex login` session already on the machine). A Codex that is too old or a
    plan without realtime shows its error when the call opens, and the call falls to the next path.
    """
    cli_path = _find_cli()
    if not cli_path:
        return False, _LAST_CLI_REASON or 'no_cli'
    import plan_ban

    if plan_ban.paused('openai-oauth'):
        # The ChatGPT card is paused after a lock. No call may open on any of its accounts (Live picks the
        # card's next account), so the call takes the next path and the settings card says why.
        return False, 'locked'
    if _has_chatgpt_login(cfg):
        return True, ''
    return False, 'no_login'
