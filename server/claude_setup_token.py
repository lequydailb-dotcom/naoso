"""Naota runs `claude setup-token` itself, so a long-lived Claude Code token costs one button
press and one pasted code.

The owner's report that day: Claude Code's sign-in "reached its time limit and cannot be
renewed", and every bot and background job stopped with it. Anthropic's own answer for unattended
use is a one-year token made by `claude setup-token` and given to the CLI as
CLAUDE_CODE_OAUTH_TOKEN (claude_auth.TOKEN). Most owners run Naota on a VPS with no terminal
nearby, so the Models card runs the command for them, the way it already runs
`claude auth login` (claude_cli.auth_login_ui_start): it shows the sign-in link, takes the code
the page displays, and keeps the token the command prints.

Unlike `claude auth login`, `setup-token` draws a full-screen terminal UI and prints nothing
without a terminal, so here it runs inside a pseudo-terminal (POSIX only). The terminal is made
very wide so the token never wraps across lines. On Windows `supported()` is False and the card
asks for the token to be pasted instead.

No app imports besides localefmt (for sentences), so it can be tested alone with a fake
`claude`."""

from __future__ import annotations

import functools
import itertools
import os
import re
import signal
import subprocess
import time
from contextlib import suppress
from threading import Lock, Thread

import localefmt

# The browser sign-in link the command prints, and the token it prints at the end.
URL_RE = re.compile(r'https://[^\s\x07\x1b]*oauth/authorize[^\s\x07\x1b]*')
TOKEN_RE = re.compile(r'sk-ant-oat01-[A-Za-z0-9_-]{20,}')
# Terminal escapes, removed in this order: OSC (hyperlinks, titles), then CSI (colours, cursor
# moves), then whatever single-character ESC sequences remain.
_OSC = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_CSI = re.compile(r'\x1b\[[0-9;?<>=]*[ -/]*[@-~]')
_ESC = re.compile(r'\x1b[@-_]')
_HYPERLINK_TARGET = re.compile(r'\x1b\]8;[^;]*;([^\x07\x1b]*)(?:\x07|\x1b\\)')
_TOKEN_CHARS = re.compile(r'[A-Za-z0-9_-]+')
_LINE_BREAKS = re.compile(r'\r*\n')
_PRESS_ENTER = re.compile(r'\bpress\s*enter', re.IGNORECASE)
# Phrases the command prints when it rejects a code.
_BAD = ('invalid code', 'invalid authorization', 'oauth error', 'failed to', 'error:', 'expired')
_LEADING_MARKS = '✘✗✔✓×·•*>- '

COLUMNS = 500
ROWS = 60
# 45 s rather than 20: on a busy VPS a cold `claude` printed nothing within 20 s right after the
# full sign-in of step 1, and the card reported the whole sign-in as failed. The request still
# stays well below a tunnel's ~100 s limit.
START_WAIT_S = 45  # seconds to wait for the sign-in link
CODE_WAIT_S = 45  # seconds to wait for the token once the code is typed
SESSION_MAX_S = 900  # a session nobody finishes is ended after 15 minutes
_MAX_BUFFER = 200_000
_READ_CHUNK = 4096
_TICK_S = 0.2
_KEY_GAP_S = 0.15  # pause between the code and the Enter key
_EXIT_SETTLE_S = 0.3  # let the last output arrive after the command exits


def _blank_session() -> dict:
    return {
        'proc': None,
        'fd': None,
        'raw': '',
        'url': '',
        'token': '',
        'error': '',
        'started': 0.0,
        'code_sent': False,
    }


_lock = Lock()
_session = _blank_session()


def _synchronized(fn):
    """Run `fn` while holding the session lock."""

    @functools.wraps(fn)
    def locked(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)

    return locked


@_synchronized
def _peek(*names: str) -> tuple:
    return tuple(_session[name] for name in names)


def supported() -> bool:
    """Whether a pseudo-terminal is available here (Linux, macOS)."""
    if os.name == 'posix':
        try:
            import pty
        except ImportError:
            pty = None
        return pty is not None and callable(pty.openpty)
    return False


def plain(raw: str) -> str:
    """Terminal output with all escapes stripped. A hyperlink's target goes away with its OSC
    sequence while its visible text remains."""
    text = raw or ''
    for pattern in (_OSC, _CSI, _ESC):
        text = pattern.sub('', text)
    return text


def find_url(raw: str) -> str:
    """The sign-in link: a terminal hyperlink's target when present (screen width never cuts it),
    otherwise the visible text."""
    for target in _HYPERLINK_TARGET.findall(raw or ''):
        hit = URL_RE.search(target)
        if hit:
            return hit.group(0)
    hit = URL_RE.search(plain(raw))
    return hit.group(0) if hit else ''


def _complete_lines(raw: str, final: bool) -> list[str]:
    # A pseudo-terminal turns "\n" into "\r\n", so a program's "\r\n" arrives as "\r\r\n": that is
    # one line break, not two.
    text = _LINE_BREAKS.sub('\n', plain(raw)).replace('\r', '\n')
    lines = text.split('\n')
    # Output arrives in chunks, so the last line may still be growing unless the command exited.
    return lines if final else lines[:-1]


def _is_token_piece(piece: str) -> bool:
    return bool(piece) and bool(_TOKEN_CHARS.fullmatch(piece))


def find_token(raw: str, final: bool = False) -> str:
    """The token, as soon as its line is complete.

    Only lines followed by a line break count, since a chunk can stop mid-token (`final`: the
    command has exited, so the last line is complete as well). A screen narrower than the token
    wraps it, so a match reaching the end of its line absorbs the following lines while they
    hold nothing but token characters."""
    lines = _complete_lines(raw, final)
    for index, line in enumerate(lines):
        hit = TOKEN_RE.search(line)
        if hit and hit.end() != len(line.rstrip()):
            return hit.group(0)
        if hit:
            # It may continue on the next line: accept it only once a line that is not token
            # characters (blank, or a sentence) marks its end, or once the command has exited.
            rest = [following.strip() for following in lines[index + 1 :]]
            glued = list(itertools.takewhile(_is_token_piece, rest))
            closed = final or len(glued) < len(rest)
            return hit.group(0) + ''.join(glued) if closed else ''
    return ''


def _meaningful(line: str) -> str:
    """A screen line squeezed and stripped of bullets; '' when it says nothing worth repeating."""
    squeezed = ' '.join(line.split()).lstrip(_LEADING_MARKS)
    if len(squeezed) < 4 or URL_RE.search(squeezed) or TOKEN_RE.search(squeezed):
        return ''
    # Spinner frames and box borders have no letters at all.
    return squeezed if any(ch.isalpha() for ch in squeezed) else ''


def _last_words(count: int = 2) -> str:
    """The last lines the command printed that say something, minus the link and the token.
    The caller holds the lock."""
    screen = plain(_session['raw']).replace('\r', '\n').split('\n')
    kept = [text for text in map(_meaningful, screen) if text]
    joined = ' '.join(kept[-count:])
    # "Press Enter to retry" addresses someone at a terminal; on the card a new link is the retry.
    stop_at = _PRESS_ENTER.search(joined)
    if stop_at:
        joined = joined[: stop_at.start()]
    return joined.strip(' .')[:300]


@_synchronized
def _absorb(proc, chunk: bytes) -> bool:
    """Add one chunk of output and pick out the link, the token or a refusal. False once this
    process is no longer the session's, so its reader should stop."""
    if _session['proc'] is not proc:
        return False
    text = chunk.decode('utf-8', 'replace')
    _session['raw'] = (_session['raw'] + text)[-_MAX_BUFFER:]
    if not _session['url']:
        _session['url'] = find_url(_session['raw'])
    if not _session['token']:
        _session['token'] = find_token(_session['raw'])
    if _session['code_sent'] and not _session['token']:
        lowered = plain(text).lower()
        if any(phrase in lowered for phrase in _BAD):
            _session['error'] = _last_words() or ' '.join(lowered.split())[:300]
    return True


def _read_or_end(fd: int) -> bytes:
    """One chunk from the terminal; b'' when it is closed or fails, which ends the reader."""
    with suppress(OSError):
        return os.read(fd, _READ_CHUNK)
    return b''


def _pump(fd: int, proc) -> None:
    for chunk in iter(lambda: _read_or_end(fd), b''):
        if not _absorb(proc, chunk):
            return


def _terminate(proc) -> None:
    """SIGTERM the command's whole process group, or kill the process alone if that fails."""
    with suppress(Exception):
        os.killpg(proc.pid, signal.SIGTERM)
        return
    with suppress(Exception):
        proc.kill()


@_synchronized
def _detach() -> tuple:
    held = _session['proc'], _session['fd']
    _session.update(_blank_session())
    return held


def stop() -> None:
    """Stop the running command, if there is one, and drop everything it printed (token too)."""
    proc, fd = _detach()
    running = proc is not None and proc.poll() is None
    if running:
        _terminate(proc)
    if fd is None:
        return
    with suppress(OSError):
        os.close(fd)


def _command_env(env: dict | None) -> dict:
    merged = {**os.environ, **(env or {})}
    # The command makes a token for the plan it signs in to, never from one already in the
    # environment.
    merged.pop('CLAUDE_CODE_OAUTH_TOKEN', None)
    merged.pop('ANTHROPIC_API_KEY', None)
    merged.update(TERM='xterm-256color', COLUMNS=str(COLUMNS), LINES=str(ROWS))
    return merged


def _open_terminal() -> tuple[int, int]:
    from fcntl import ioctl
    from pty import openpty
    from struct import pack
    from termios import TIOCSWINSZ

    master, slave = openpty()
    with suppress(OSError):
        ioctl(slave, TIOCSWINSZ, pack('HHHH', ROWS, COLUMNS, 0, 0))
    return master, slave


@_synchronized
def _attach(proc, master: int) -> None:
    _session.update(_blank_session(), proc=proc, fd=master, started=time.time())


@_synchronized
def _ready(with_tail: bool = False):
    """The card's answer once a link or a token showed up, else None (or, with `with_tail`, the
    last words the command printed)."""
    if _session['url'] or _session['token']:
        return {'ok': True, 'url': _session['url'], 'done': bool(_session['token'])}
    return _last_words() if with_tail else None


def _ticks(seconds: float):
    """Yield until `seconds` have passed."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        yield


def start(cli: str, env: dict | None = None) -> dict:
    """Launch `claude setup-token` and wait until it prints a sign-in link.

    Returns {ok, url, done} on success, {ok: False, error} otherwise."""
    if not supported():
        return {
            'ok': False,
            'unsupported': True,
            'error': localefmt.chu(
                'Máy này không chạy được bước lấy token tự động. Mở terminal, gõ claude setup-token, rồi dán token vào đây.',
                'This machine cannot get the token automatically. Open a terminal, run claude setup-token, then paste the '
                'token here.',
            ),
        }
    if not cli:
        return {
            'ok': False,
            'error': localefmt.chu(
                'Chưa cài Claude Code trên máy chạy Naota.',
                'Claude Code is not installed on the machine running Naota.',
            ),
        }
    stop()
    master, slave = _open_terminal()
    no_window = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    try:
        proc = subprocess.Popen(
            [cli, 'setup-token'],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=_command_env(env),
            start_new_session=True,
            close_fds=True,
            creationflags=no_window,
        )
    except Exception as exc:  # noqa: BLE001
        for handle in (master, slave):
            os.close(handle)
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    os.close(slave)
    _attach(proc, master)
    Thread(target=_pump, args=(master, proc), daemon=True, name='claude-setup-token').start()

    for _ in _ticks(START_WAIT_S):
        answer = _ready()
        if answer:
            return answer
        exited = proc.poll() is not None
        time.sleep(_TICK_S)
        if exited:
            break
    outcome = _ready(with_tail=True)
    if isinstance(outcome, dict):
        return outcome
    stop()
    if outcome:
        lead = localefmt.chu(
            'Claude Code không đưa ra link đăng nhập.', 'Claude Code gave no sign-in link.'
        )
        return {'ok': False, 'error': f'{lead} ({outcome})'}
    # Nothing on screen at all: a slow machine or a Claude Code mid-update, not a refused sign-in.
    # Saying so makes the owner retry instead of signing out and back in.
    return {
        'ok': False,
        'error': localefmt.chu(
            f'Claude Code chưa in ra gì sau {START_WAIT_S} giây (máy có thể đang bận hoặc Claude Code đang cập nhật). '
            'Đợi một phút rồi thử lại.',
            f'Claude Code printed nothing in {START_WAIT_S} seconds (the machine may be busy or Claude Code updating). '
            'Wait a minute and try again.',
        ),
    }


def _with_tail(message: str, tail: str) -> str:
    return f'{message} ({tail})' if tail else message


@_synchronized
def _final_token() -> tuple[str, str]:
    """(token, last words) after the command exited, reading its output a final time."""
    if not _session['token']:
        _session['token'] = find_token(_session['raw'], final=True)
    token = _session['token']
    return token, '' if token else _last_words()


def _after_exit() -> dict:
    """The command exited while waiting for the token: read its last complete output once more."""
    time.sleep(_EXIT_SETTLE_S)
    token, tail = _final_token()
    if token:
        return {'ok': True, 'token': token}
    failure = localefmt.chu(
        'Lấy token không thành công, thử lại.', 'Getting the token did not work, try again.'
    )
    return {'ok': False, 'error': _with_tail(failure, tail)}


@_synchronized
def _mark_code_sent() -> str:
    """The token if it already arrived; otherwise clear old errors and note that a code went in."""
    if not _session['token']:
        _session['error'] = ''
        _session['code_sent'] = True
    return _session['token']


def send_code(code: str) -> dict:
    """Type the code shown by the sign-in page, then wait for the token.

    Returns {ok, token} on success, {ok: False, error} otherwise."""
    typed = ''.join(str(code or '').split())
    proc, fd = _peek('proc', 'fd')
    if None in (proc, fd):
        return {
            'ok': False,
            'error': localefmt.chu(
                'Chưa bắt đầu lấy token (bấm Lấy token trước).',
                'Getting a token has not started (click Get token first).',
            ),
        }
    if not typed:
        return {'ok': False, 'error': localefmt.chu('Chưa có mã.', 'No code yet.')}
    early = _mark_code_sent()
    if early:
        return {'ok': True, 'token': early}
    try:
        os.write(fd, typed.encode('utf-8'))
        time.sleep(_KEY_GAP_S)
        os.write(fd, b'\r')
    except OSError as exc:
        return {
            'ok': False,
            'error': localefmt.chu(f'Không gửi được mã: {exc}', f'Could not send the code: {exc}'),
        }
    for _ in _ticks(CODE_WAIT_S):
        token, refusal = _peek('token', 'error')
        if token:
            return {'ok': True, 'token': token}
        if refusal:
            lead = localefmt.chu('Claude không nhận mã này.', 'Claude did not take this code.')
            return {'ok': False, 'error': f'{lead} ({refusal})'}
        still_running = proc.poll() is None
        if not still_running:
            return _after_exit()
        time.sleep(_TICK_S)
    return {
        'ok': False,
        'error': localefmt.chu(
            'Claude chưa trả token sau 45 giây. Thử lại với một link mới.',
            'Claude gave no token after 45 seconds. Try again with a new link.',
        ),
    }


@_synchronized
def _check_session():
    """(answer, ended, last words) for `poll`; answer is None while nothing is decided."""
    if _session['proc'] is None:
        return {'waiting': False}, False, ''
    proc = _session['proc']
    if not _session['token']:
        expired = time.time() - _session['started'] > SESSION_MAX_S
        ended = expired or proc.poll() is not None
        if not ended:
            return None, False, ''
        _session['token'] = find_token(_session['raw'], final=True)
        if not _session['token']:
            return None, True, _last_words()
    return {'token': _session['token']}, False, ''


def poll() -> dict:
    """The token when the command finished without a pasted code (a browser on the machine
    running Naota answers it over localhost), or whether it is still waiting."""
    answer, ended, tail = _check_session()
    if answer is not None:
        return answer
    if ended:
        stop()
        notice = localefmt.chu(
            'Phiên lấy token đã kết thúc. Bấm Lấy token để lấy link mới.',
            'This token request has ended. Click Get token for a new link.',
        )
        return {'ended': True, 'error': _with_tail(notice, tail)}
    return {'waiting': True}


def take_token() -> str:
    """The captured token, handed out once; then the command stops and its output is forgotten."""
    (token,) = _peek('token')
    stop()
    return token
