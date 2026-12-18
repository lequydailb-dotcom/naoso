"""Antigravity CLI engine: drives Google's `agy` binary on the owner's own Google plan.

Google stopped serving Gemini CLI to personal accounts on 2026-06-18 (`UNSUPPORTED_CLIENT`) and
pointed them at Antigravity, so this is the route for anyone who wants their personal Google plan.
The `gemini` route stays in the repo for enterprise licences and API keys. `agy` also exposes the
exact model list of the Antigravity IDE picker, Claude models included.

Ground rule of this module: ask the binary, never assume. Flags arrive and leave between `agy`
releases (`--model` in 1.0.5, stable slugs in 1.1.5, `--output-format` for print mode in 1.1.8 and
for `models`/`agents` in 1.1.12), so:

- `agy --help` is read once, cached, and only flags it lists are ever passed;
- the model list always comes from `agy models`, never from a table typed in here;
- stream events are mapped across several shapes, and a line nobody understands is kept as text,
  so a turn never ends as an empty bubble (the failure Gemini CLI used to show).

Where a behaviour has not been measured on a real binary, the comment says so.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import AsyncIterator, Optional

import child_env
import localefmt
import own_writes
from claude_cli import _ACTIVE_PROCS, _PROC_LOCK, _home_dir, _kill_tree, _no_window, tim_binary

# Empty means "pass no --model": the CLI keeps whatever model it has selected. This is only a
# seed for a first turn, the real list always comes from `agy models`.
DEFAULT_MODEL = ''

_INSTALL_URL = 'https://antigravity.google/cli/install'
# The official one-line installers, shown verbatim so the owner can copy them.
INSTALL_COMMANDS = {
    'linux': f'curl -fsSL {_INSTALL_URL}.sh | bash',
    'mac': f'curl -fsSL {_INSTALL_URL}.sh | bash',
    'windows': f'irm {_INSTALL_URL}.ps1 | iex',
}


def lenh_cai() -> str:
    """The install command for the OS this server runs on."""
    platform = 'windows' if os.name == 'nt' else 'linux'
    return INSTALL_COMMANDS[platform]


def _first_existing(paths) -> Optional[str]:
    for candidate in paths:
        # an unreadable location just counts as absent
        with contextlib.suppress(Exception):
            if candidate.exists():
                return str(candidate)
    return None


def _install_locations() -> list:
    """Where the installers put `agy`. systemd units and macOS apps get a very short PATH, so
    `~/.local/bin` (the official target) is looked at by hand."""
    user_home = _home_dir()
    local_app = Path(os.environ.get('LOCALAPPDATA', ''))
    roaming = Path(os.environ.get('APPDATA', ''))
    return [
        user_home / '.local' / 'bin' / 'agy',
        user_home / '.antigravity' / 'bin' / 'agy',
        Path('/usr/local/bin/agy'),
        Path('/opt/homebrew/bin/agy'),
        local_app / 'Programs' / 'antigravity' / 'agy.exe',
        local_app / 'agy' / 'bin' / 'agy.exe',
        roaming / 'npm' / 'agy.cmd',
    ]


def find_antigravity_cli() -> Optional[str]:
    """Path of the `agy` binary, or None. NAOTA_AGY_BIN points at an unusual install."""
    override = (os.environ.get('NAOTA_AGY_BIN') or '').strip()
    if override and _first_existing([Path(override)]):
        return override
    on_path = tim_binary('agy')
    if on_path:
        return on_path
    return _first_existing(_install_locations())


# ---- What the installed binary supports (read from its --help) ----

_HELP_CACHE: dict = {'path': None, 'text': '', 'ts': 0.0}
# Five minutes keeps a chat from spawning `--help` every turn, yet an upgraded CLI is picked up
# without restarting Naota.
_HELP_FRESH_S = 300.0
# An empty answer is cached too, for less time: re-running a hung `--help` (20 s) on every call
# once froze every dashboard page together.
_HELP_EMPTY_FRESH_S = 120.0


def _help_text() -> str:
    """`agy --help` output, cached in memory; '' when the binary cannot run."""
    binary = find_antigravity_cli()
    if not binary:
        return ''
    asked_at = time.time()
    cached = _HELP_CACHE
    ttl = _HELP_FRESH_S if cached['text'] else _HELP_EMPTY_FRESH_S
    if cached['path'] == binary and asked_at - cached['ts'] < ttl:
        return cached['text']
    try:
        # With no session `agy` opens an interactive menu; a closed stdin makes it exit at once.
        proc = subprocess.run(
            [binary, '--help'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=_no_window(),
        )
        help_out = '\n'.join((proc.stdout or '', proc.stderr or ''))
    except Exception:
        help_out = ''
    cached.update(path=binary, text=help_out, ts=asked_at)
    return help_out


# An unknown flag makes `agy` exit before answering, which would cost the whole turn for an
# optional feature; asking first, an older CLI simply goes without it.
def co_co(*flags: str) -> bool:
    """True when the local `--help` mentions any of these flags."""
    help_out = _help_text()
    return bool(help_out) and any(flag in help_out for flag in flags)


# ---- Reasoning effort ----
# Passed only when --help lists both the flag and the very value: a real `--effort` that accepts
# only `low|high` exits on "medium" and loses the turn. With nothing listed the prompt carries the
# depth hint instead, and this starts working on its own once a CLI documents it.
_EFFORT_FLAGS = ('--effort', '--reasoning-effort')


def co_effort(muc: Optional[str]) -> list:
    """['--effort', level] when this CLI documents both, else []."""
    level = str(muc) if muc else ''
    help_out = _help_text() if level else ''
    if not (help_out and re.search(rf'\b{re.escape(level)}\b', help_out)):
        return []
    flag = next((name for name in _EFFORT_FLAGS if name in help_out), None)
    return [flag, level] if flag else []


# ---- Models whose name already fixes the effort ----
# `agy models` lists names that end in an effort level (a "-medium" or "-high" flash model):
# picking the model IS picking the effort, and agy refuses the pair with an "invalid model
# selection ... conflicts with --effort=high" error. `co_effort` cannot catch it, since flag and
# value are both real; only the model name tells.
# The CLI dies while parsing flags, so every turn on that model would be lost.
_EFFORT_SUFFIXES = ('low', 'medium', 'high', 'xhigh', 'max', 'minimal')
# Models the CLI itself reported as conflicting, so the next turn skips the flag straight away.
_EFFORT_REFUSED: set = set()


def _model_key(model) -> str:
    return str(model or '').strip().lower()


# Memory only, on purpose: a newer agy may drop the rule, and a stale note on disk would outlive
# the bug it works around.
def remember_effort_conflict(model) -> None:
    """Note for this process that `agy` refused `--effort` with this model."""
    key = _model_key(model)
    if key:
        _EFFORT_REFUSED.add(key)


# A model really named `...-max` that does accept the flag loses it here and falls back to the
# prompt hint. That is the cheap side of the mistake; the other side loses the turn.
def model_khoa_effort(model) -> bool:
    """True when the model name already carries an effort level, so `--effort` must not be sent."""
    key = _model_key(model)
    if key in _EFFORT_REFUSED:
        # the CLI itself already said no for this one
        return True
    _, dash, tail = key.rpartition('-')
    return bool(dash) and tail in _EFFORT_SUFFIXES


# Matched broadly on purpose for wordings not measured yet: a false hit costs one rerun without
# the flag, a miss costs the owner the answer.
def _is_effort_conflict(message: str) -> bool:
    """The error says the model and `--effort` do not go together."""
    low = (message or '').lower()
    markers = (
        'conflict',
        'invalid model selection',
        'cannot be used with',
        'incompatible',
        'not supported',
        'not compatible',
    )
    return 'effort' in low and any(marker in low for marker in markers)


# ---- Provider hiccups: wait a beat and ask again instead of losing the turn ----
# When Google's side is down agy exits with code 1 after a long chain ending in "UNAVAILABLE
# (code 503): The service is currently unavailable." That is an outage, not a wrong setting and
# not an exhausted quota, so the right move is to wait and retry, the same way `engine.py`
# treats 429/503 from the APIs (`_RETRY_STATUS`).
_TRANSIENT_WORDS = (
    'unavailable',
    'temporarily',
    'try again',
    'timeout',
    'timed out',
    'deadline exceeded',
    'connection reset',
    'connection refused',
    'eof',
    'bad gateway',
    'service unavailable',
    'internal error',
    'overloaded',
    'too many requests',
)
_TRANSIENT_CODES = tuple(f'code {n}' for n in (429, 500, 502, 503, 504)) + (
    '429',
    '500 ',
    '502 ',
    '503',
    '504 ',
)
# Waiting cannot fix these: the plan's allowance is used up, or the request itself is wrong.
_PERMANENT_WORDS = (
    'quota',
    'exhausted',
    'rate limit exceeded',
    'insufficient',
    'not found',
    'invalid',
    'permission denied',
    'unauthor',
)


# Its tail reads like "[agy] print timeout after 15m0s with turn in progress; returning partial
# output". The word "timeout" once made this look like a Google outage worth two retries. It is
# neither: the turn was too long, and a rerun would repeat every step it already took.
def _la_het_gio_luot(message: str) -> bool:
    """agy ended the turn itself on reaching `--print-timeout`, the cap Naota passes."""
    low = (message or '').lower()
    if 'print timeout' in low or 'returning partial output' in low:
        return True
    return 'timeout' in low and 'turn in progress' in low


# Sent as `agy --print-timeout` when there is no cap. Left unset agy stops itself at minute 5,
# so "no cap" still needs a number; 30 days (Go duration syntax) is beyond any real turn.
NO_CAP_PRINT_TIMEOUT = '720h'
# suggest does not auto-approve tools and nobody has measured whether headless agy then waits
# for an answer forever, so with no cap configured that mode alone keeps the 15-minute net.
SUGGEST_MODE_CAP = 15 * 60.0


# Long tool work kept hitting the old 15-minute default. Claude Code and Codex have no wall clock
# either, and Stop still ends a turn whenever the owner wants.
def turn_cap_seconds() -> float:
    """Seconds one `agy` turn may run, from NAOTA_AGY_TIMEOUT; 0 (the default) means no cap."""
    raw = os.environ.get('NAOTA_AGY_TIMEOUT') or 0
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 0.0
    return seconds if seconds > 0 else 0.0


# agy gives no machine-readable code, only English text and exit 1, so this goes by wording.
# Sign-in problems, quota, missing models and flag conflicts are left out: retrying those only
# doubles the wait before the same failure.
def _la_loi_tam_thoi(message: str) -> bool:
    """The error is the kind that clears by itself (provider trouble, not ours)."""
    low = (message or '').lower()
    known_other_cause = (
        _la_loi_chua_dang_nhap(low) or _is_effort_conflict(low) or _la_het_gio_luot(low)
    )
    if not low or known_other_cause or any(word in low for word in _PERMANENT_WORDS):
        return False
    return any(word in low for word in _TRANSIENT_WORDS + _TRANSIENT_CODES)


# Pauses before each retry. The owner is watching the chat, so keep it short: two pauses ride out
# a brief 503 and the worst case stays under ten seconds plus the runs themselves.
_NHIP_THU_LAI = (2.0, 6.0)


def _raw_tail(message: str) -> str:
    return (message or '')[:400]


# `retries` counts the retries that really ran: a turn that already used a tool is never rerun,
# and the old text claimed two retries for it anyway.
def _outage_notice(message: str, retries: int = len(_NHIP_THU_LAI)) -> str:
    """What the owner reads when retries ran out. It says whose fault it is."""
    if retries:
        vi_retry = f'Naota đã tự thử lại {retries} lần, vẫn chưa được.\n\n'
        en_retry = f'Naota retried {retries} times without success.\n\n'
    else:
        vi_retry = (
            'Lượt này đã làm được một phần nên Naota không tự chạy lại, '
            'tránh làm một việc hai lần.\n\n'
        )
        en_retry = (
            'This turn had already done part of the work, so Naota did not run it again '
            '(that would repeat it).\n\n'
        )
    vi_text = ''.join(
        (
            'Google (Antigravity) đang trục trặc tạm thời nên lượt này không gửi đi được. ',
            vi_retry,
            'Chờ một lát rồi nhắn lại, hoặc đổi sang bộ não khác ở trang Models. ',
            'Đây là lỗi phía Google, không phải cấu hình của bạn.\n\n',
            '_Nguyên văn:_ ',
            _raw_tail(message),
        )
    )
    en_text = ''.join(
        (
            'Google (Antigravity) is having a temporary problem, so this turn could not be sent. ',
            en_retry,
            'Wait a moment and send again, or switch to another brain on the Models page. ',
            "This is an error on Google's side, not your configuration.\n\n",
            '_Raw message:_ ',
            _raw_tail(message),
        )
    )
    return localefmt.chu(vi_text, en_text)


def _cau_bao_het_gio(message: str, seconds: float) -> str:
    """Tell the owner plainly that the turn hit Naota's own time cap (see `_la_het_gio_luot`)."""
    if seconds and seconds > 0:
        minutes = max(1, int(round(seconds / 60)))
        vi_head = f'Lượt này chạy quá {minutes} phút'
        en_head = f'This turn ran over {minutes} minutes'
    else:
        vi_head = 'Lượt này chạy quá lâu'
        en_head = 'This turn ran too long'
    vi_body = (
        ' nên Antigravity CLI tự dừng. Đây là trần thời gian Naota đặt cho một lượt, '
        'không phải lỗi của Google hay cấu hình của bạn. '
        'Các bước đã chạy xong vẫn giữ kết quả.\n\n'
        'Nhắn "làm tiếp" để làm nốt phần còn lại, hoặc giao việc dài như vậy thành việc nền '
        'ở trang Việc. Trần này đến từ biến môi trường NAOTA_AGY_TIMEOUT (tính bằng giây): '
        'xoá biến đó hoặc đặt bằng 0 để bỏ trần.\n\n'
        '_Nguyên văn:_ '
    )
    en_body = (
        ', so Antigravity CLI stopped it. That is the time cap Naota sets for one turn, '
        'not a Google error or your configuration. '
        'Steps that finished keep their results.\n\n'
        'Send "continue" to finish the rest, or give a job this long to the background queue '
        'on the Work page. The cap comes from the environment variable NAOTA_AGY_TIMEOUT '
        '(in seconds): remove it or set it to 0 for no cap.\n\n'
        '_Raw message:_ '
    )
    tail = _raw_tail(message)
    return localefmt.chu(vi_head + vi_body + tail, en_head + en_body + tail)


# Only a hint now. It used to gate the stdin route, but no `agy --help` ever printed the word
# (two real dumps compared), so the stdin branch never ran and long prompts crashed into the
# Windows command-line limit. agy's own CHANGELOG (1.1.1, 1.1.2) says it reads stdin whenever no
# prompt arrives through a flag; `agy -p` with nothing after it fails with "flag needs an
# argument: -p", which is what made people conclude stdin was unsupported.
def nhan_prompt_qua_stdin() -> bool:
    """Whether this agy's `--help` itself says it reads the prompt from stdin."""
    return 'stdin' in (_help_text() or '').lower()


def phien_moi() -> str:
    """A fresh thread id."""
    return str(uuid.uuid4())


# ---- Long prompts: OS command-line limits, and the routes around them ----
# Measured: Naota's system prompt on an EMPTY brain is already 36,045 characters (CLAUDE.md alone
# is 27,172). Windows caps a child's whole command line at 32,767 UTF-16 units (CreateProcess),
# so on Windows the argv route never fits, not even for "hi". An earlier build read that as "the
# conversation is too long" and told owners to open a new one, which could never help because
# the part over the limit is the fixed part. Linux has no total cap but limits ONE argument to
# MAX_ARG_STRLEN (32 pages, 128 KB), which a long chat can still reach.
def _tran_argv() -> int:
    """Units past which argv is not used (see `_do_dai_argv`). `os.name` is read on each call."""
    # Windows: real cap 32767 UTF-16 units, with room left for the binary and flags.
    # Linux: MAX_ARG_STRLEN is 131072 bytes for a single argument.
    return 30000 if os.name == 'nt' else 120000


# Not `len()`: Linux applies MAX_ARG_STRLEN to UTF-8 bytes, and Vietnamese costs about 1.3 bytes a
# character, so a 120,000-character Vietnamese prompt (~156,000 bytes) passed the old check and
# Popen raised `[Errno 7] Argument list too long`. Windows counts UTF-16 code units.
def _do_dai_argv(value: str) -> int:
    """Size of one argument in the unit the OS limit counts."""
    text = str(value or '')
    if os.name == 'nt':
        return len(text.encode('utf-16-le', errors='replace')) // 2
    return len(text.encode('utf-8', errors='replace'))


_ROUTE_FILE = 'antigravity-duong-prompt.json'
# "No stdin recipe worked" is remembered for 24 hours only (see `duong_prompt_dai`).
_HAN_NHO_AM = 86400.0


def _state_dir() -> Path:
    try:
        import config

        return Path(config.STATE_DIR)
    except Exception:
        return Path(os.environ.get('NAOTA_STATE_DIR') or Path(__file__).parent)


def _route_memory_path() -> Path:
    """Where the measured prompt route is kept. On disk, because measuring costs a model call."""
    return _state_dir() / _ROUTE_FILE


def _chu_ky_cli(binary: str) -> str:
    """Fingerprint of the binary: an `agy` upgrade changes it, so the route gets measured again."""
    try:
        info = os.stat(binary)
    except Exception:
        return binary or ''
    return '|'.join((str(binary), str(int(info.st_mtime)), str(info.st_size)))


def _doc_nho_duong() -> dict:
    """The stored route record, {} when there is none or it cannot be read."""
    stored = None
    with contextlib.suppress(Exception):
        stored = json.loads(_route_memory_path().read_text(encoding='utf-8'))
    return stored or {}


def _ghi_nho_duong(record: dict):
    try:
        target = _route_memory_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception as exc:
        print(f'[antigravity duong prompt] {exc}', file=sys.stderr)


# Three ways to feed the prompt on stdin. agy's CHANGELOG 1.1.1 says it reads stdin "when no
# prompt is provided via a flag" without giving the syntax, so all three readings are tried:
#   trong - no `-p` at all; the CLI notices stdin is a pipe;
#   gach  - `-p -`, the Unix "read stdin" convention;
#   rong  - `-p ""`, the fix agy2api uses for WinError 206.
# Measured on Windows: one build rejects `rong` with
# 'Error: empty prompt. Usage: agy --print "your prompt here"' (it checks the flag value before
# looking at stdin). Docs cannot settle this, so each recipe is tried with a tiny prompt carrying
# a canary code, and whichever echoes it back wins.
_STDIN_RECIPES = (('trong', []), ('gach', ['-p', '-']), ('rong', ['-p', '']))
_CANARY = 'NAOTA-STDIN-OK-7413'


# A wrong recipe usually exits at once with a usage line (no model call), and only the right one
# costs a single tiny turn, once per CLI build, since the answer is stored on disk.
def _probe_stdin(cli: str, timeout: float = 75.0) -> str:
    """Ask the binary which stdin recipe it accepts; its name, or '' when none does."""
    question = f'Trả lời đúng một dòng, chỉ gồm mã này, không thêm chữ nào: {_CANARY}'
    for recipe, recipe_flags in _STDIN_RECIPES:
        try:
            proc = subprocess.run(
                [cli, *recipe_flags],
                input=question,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                creationflags=_no_window(),
            )
        except Exception:
            continue
        if _CANARY in (proc.stdout or '') + (proc.stderr or ''):
            print(f'[antigravity] công thức stdin dùng được: {recipe}', file=sys.stderr)
            return recipe
    return ''


# Signs in the CLI output that the prompt itself never arrived. Matched narrowly: an earlier
# version also matched "permission prompt required" (a tool waiting for approval) and pushed
# the whole machine onto the context-file route although agy 1.4.12 reads stdin fine.
_MISSING_PROMPT_SIGNS = (
    'empty prompt',
    'no prompt',
    'prompt is required',
    'missing prompt',
    'as its prompt',
    'flag needs an argument',
)


def _la_loi_thieu_prompt(message: str) -> bool:
    low = (message or '').lower()
    if any(sign in low for sign in _MISSING_PROMPT_SIGNS):
        return True
    if 'prompt' in low and 'usage:' in low:
        return True
    return 'prompt required' in low and 'permission' not in low


def _remembered_stdin(stored: dict) -> str:
    route = str(stored.get('duong') or '')
    if route.startswith('stdin:') and route != 'stdin:':
        return route
    # `-p ""` is refused by agy 1.4.12 ("Error: empty prompt"); no `-p` works there.
    return 'stdin:trong'


# stdin is preferred because the model receives exactly what Naota sent; the file route depends on
# the model choosing to open the file. Preferred is not assumed, though: the binary is asked
# (`_probe_stdin`) and the file route is used only when no recipe works.


# The answer is stored per binary fingerprint. A working recipe is kept for good, a failure only
# for 24 hours: it may have been a moment without sign-in, network or quota, and the fingerprint
# changes only on upgrade. Override: NAOTA_AGY_PROMPT_DAI=stdin|file|argv.
def duong_prompt_dai(cli: Optional[str] = None) -> str:
    """Route for a prompt too long for argv: "stdin:<recipe>" or "file"."""
    forced = (os.environ.get('NAOTA_AGY_PROMPT_DAI') or '').strip().lower()
    if forced in ('file', 'argv'):
        return forced
    stored = _doc_nho_duong()
    if forced == 'stdin':
        return _remembered_stdin(stored)
    binary = cli or find_antigravity_cli()
    if not binary:
        return 'file'
    if stored.get('chu_ky') == _chu_ky_cli(binary):
        route = str(stored.get('duong') or '')
        if route.startswith('stdin'):
            return route
        age = time.time() - float(stored.get('ts') or 0)
        if route == 'file' and age <= _HAN_NHO_AM:
            return 'file'
    recipe = _probe_stdin(binary)
    route = f'stdin:{recipe}' if recipe else 'file'
    _ghi_nho_duong(
        {
            'chu_ky': _chu_ky_cli(binary),
            'duong': route,
            'vi_sao': 'đo bằng mã canary',
            'ts': time.time(),
        }
    )
    return route


def nho_duong(cli: Optional[str], duong: str, vi_sao: str = ''):
    """Store the route that worked for this exact binary."""
    binary = cli or find_antigravity_cli()
    if binary:
        record = {'chu_ky': _chu_ky_cli(binary), 'duong': duong, 'vi_sao': vi_sao}
        record['ts'] = time.time()
        _ghi_nho_duong(record)


_CONTEXT_DIR = '.naota-agy'
# Orphaned context files older than an hour get removed.
_CONTEXT_MAX_AGE_S = 3600.0


# Each turn deletes its own file in `finally`, but `kill -9`, a power cut or a container restart
# skips that, and what stays behind is a copy of the owner's memory, not a harmless temp file.
def _don_ngu_canh_cu(folder: Path):
    """Remove orphaned context files."""
    cutoff = time.time() - _CONTEXT_MAX_AGE_S
    with contextlib.suppress(Exception):
        for leftover in folder.glob('ngu-canh-*.md'):
            with contextlib.suppress(Exception):
                if leftover.stat().st_mtime < cutoff:
                    leftover.unlink()


# The file goes to Naota's STATE_DIR, never into the brain: the brain's git backup only skips a
# fixed list and lets every .md through, so a sync during an `agy` run would push the system
# prompt, MEMORY.md and the whole chat to the owner's remote, where git keeps it for good, right
# past the rule that keeps `Memory/conversations/` out of backups. STATE_DIR also covers the fast
# path whose cwd is `/app` in Docker, owned by root while Naota runs as `naota`. The caller must
# grant `agy` read access to that folder with `--add-dir`.
def _viet_file_ngu_canh(cwd: str, content: str) -> tuple[str, str]:
    """Write the whole bundle (system prompt, history, question) to a file; returns (path, path)."""
    folder = _state_dir() / _CONTEXT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    _don_ngu_canh_cu(folder)
    target = folder / f'ngu-canh-{uuid.uuid4().hex[:12]}.md'
    target.write_text(content, encoding='utf-8')
    with contextlib.suppress(Exception):
        os.chmod(target, 0o600)  # may hold the owner's private memory
    # Absolute in both slots: the file no longer sits inside cwd.
    return str(target), str(target)


# `agy` does not resume threads here, so every turn carries the history packed by
# `compaction.bootstrap_prompt`: old turns first, then a marker line, then the current request
# LAST. Whatever needs "the real question" takes the part after that marker. An older build
# took the first 1500 characters instead, i.e. an old question, and a model that did not read
# the whole context file answered that one. Without a marker the whole prompt is the question.
def cau_hoi_moi_nhat(prompt: str) -> str:
    """The owner's newest message, cut out of the bundle Naota sends to `agy`."""
    bundle = str(prompt or '')
    try:
        import compaction

        marker = compaction.CURRENT_REQUEST_MARKER
    except Exception:
        marker = '[YÊU CẦU HIỆN TẠI]'
    head, found, tail = bundle.rpartition(marker)
    return tail.strip() if found else bundle.strip()


# How much of the request is repeated on the command line on the file route. The real ceiling
# is the Windows line (~30,000 units, `_tran_argv`) minus the instruction and flags, so 6,000 is
# far below it; the old 1,500 lost the closing sentence of a pasted article. Longer requests keep
# their head and tail and drop the middle.
_KEEP_HEAD = 4000
_KEEP_TAIL = 2000
_TRAN_NHAC_CAU_HOI = _KEEP_HEAD + _KEEP_TAIL


def _head_and_tail(text: str, gap_note: str) -> str:
    """Keep the opening and closing of a long text: instructions live in its first or last lines."""
    if len(text) <= _TRAN_NHAC_CAU_HOI:
        return text
    head = text[:_KEEP_HEAD].rstrip()
    tail = text[-_KEEP_TAIL:].lstrip()
    return f'{head}\n{gap_note}\n{tail}'


# A new agy thread's first message carries all of Naota's context (there is no system-prompt
# flag): instructions in front, the user's message LAST. agy cuts the END of an over-long message
# and leaves "<truncated N bytes>" there; one owner with a 52.8 KB memory file asked "can you make
# images?" and was told their request was cut off. Past this size the newest message is also
# copied to the TOP, so it survives whatever agy cuts. NAOTA_AGY_FIRST_MESSAGE_GUARD (bytes) moves
# the line; 0 copies it on every first message.
FIRST_MESSAGE_GUARD_BYTES = 32_000


def _guard_bytes() -> int:
    raw = os.environ.get('NAOTA_AGY_FIRST_MESSAGE_GUARD') or FIRST_MESSAGE_GUARD_BYTES
    try:
        limit = int(raw)
    except ValueError:
        limit = FIRST_MESSAGE_GUARD_BYTES
    return max(0, limit)


_TOP_COPY_HEADER = (
    '[LATEST USER MESSAGE, copied to the top because this message is long and its end may be '
    'cut off. The same message is at the very end. Read the instructions below, then answer it '
    "once. If you see a '<truncated' marker further down, part of the context is missing: still "
    'answer this message as well as you can, never ask the user to send it again.]'
)


def first_message(instructions: Optional[str], prompt: str) -> str:
    """Opening text of a new thread: instructions then prompt, plus a copy of the newest message
    on top when the whole is big enough for agy to cut its end (FIRST_MESSAGE_GUARD_BYTES)."""
    preamble = (instructions or '').strip()
    body = f'{preamble}\n\n{prompt}' if preamble else prompt
    if len(body.encode('utf-8', errors='replace')) <= _guard_bytes():
        return body
    latest = cau_hoi_moi_nhat(prompt)
    if not latest:
        return body
    clipped = _head_and_tail(
        latest, '[... middle left out here, the full text is at the end of this message ...]'
    )
    return f'{_TOP_COPY_HEADER}\n{clipped}\n[END OF COPY]\n\n{body}'


# The newest message is repeated in it, head and tail kept: a CLI that will not open the file still
# answers the right question, only without Naota's own rules.
def _loi_nhac_file(path: str, request: str) -> str:
    """Short prompt that stands in for the bundle and tells the model to read the context file."""
    latest = _head_and_tail(
        cau_hoi_moi_nhat(request),
        '[... đoạn giữa đã lược, bản đầy đủ nằm trong file ngữ cảnh ...]',
    )
    lines = (
        f'BẮT BUỘC LÀM TRƯỚC: mở và đọc HẾT file `{path}`.',
        'File đó chứa toàn bộ chỉ dẫn hệ thống, bộ nhớ và lịch sử hội thoại của bạn. Đọc xong '
        'thì hành xử đúng theo nó và trả lời tin nhắn mới nhất của người dùng (nằm ở cuối '
        'file, và được chép lại ở cuối lời nhắc này). Các câu hỏi cũ hơn trong file ĐÃ được '
        'trả lời rồi, không trả lời lại. Không nhắc tới file này trong câu trả lời, không tóm '
        'tắt nó.',
        'Nếu KHÔNG mở được file (không có quyền, không tìm thấy), đừng im lặng và cũng đừng '
        'đoán: trả lời câu hỏi dưới đây rồi nói thẳng ở cuối là bạn không đọc được file ngữ '
        'cảnh.',
        '(Phải đi qua file vì hệ điều hành chặn độ dài dòng lệnh, không nhét thẳng vào đây '
        'được.)',
        '',
        'Tin nhắn mới nhất của người dùng:',
        latest,
    )
    return '\n'.join(lines)


# Notes appended to an answer when the context file route went wrong (Vietnamese, English).
_NOTE_FILE_UNOPENED = (
    '\n\n_(Lưu ý của Naota: bản `agy` trên máy này không mở file ngữ cảnh, nên lượt vừa rồi '
    'trả lời mà chưa có system prompt và bộ nhớ của Naota. Muốn chuẩn thì nâng cấp `agy` lên '
    'bản mới (nhận prompt qua stdin), hoặc đổi bộ não khác ở trang Models.)_',
    '\n\n_(Note from Naota: the `agy` version on this machine does not open the context file, '
    "so the last answer was given without Naota's system prompt and memory. To fix this, "
    'upgrade `agy` to a newer version (that takes the prompt over stdin), or switch to another '
    'brain on the Models page.)_',
)
_NOTE_BROKEN_DIACRITICS = (
    '\n\n_(Lưu ý của Naota: bản `agy` trên máy này làm hỏng dấu tiếng Việt khi nhận prompt '
    'dài (chữ biến thành `\ufffd`), và đổi đường gửi cũng không cứu được. Lỗi nằm trong chính '
    'CLI, Naota không vá được - nâng cấp `agy` lên bản mới, hoặc đổi bộ não khác ở trang '
    'Models.)_',
    '\n\n_(Note from Naota: the `agy` version on this machine breaks Vietnamese diacritics in '
    'long prompts (letters turn into `\ufffd`), and switching the delivery route did not help. '
    'The bug is in the CLI itself, Naota cannot patch it - upgrade `agy`, or switch to another '
    'brain on the Models page.)_',
)
_NOTE_FILE_UNREADABLE = (
    '\n\n_(Lưu ý của Naota: `agy` có thử mở file ngữ cảnh nhưng KHÔNG đọc được (thường là do '
    'mức quyền hoặc sandbox chặn), nên lượt vừa rồi trả lời mà chưa có system prompt và bộ nhớ '
    'của Naota. `agy` từ bản 1.1.1 nhận prompt qua stdin và Naota tự đo lại đường đó mỗi '
    'ngày; muốn ép ngay thì đặt biến môi trường NAOTA_AGY_PROMPT_DAI=stdin.)_',
    '\n\n_(Note from Naota: `agy` tried to open the context file but could NOT read it '
    '(usually blocked by the permission level or sandbox), so the last answer was given '
    "without Naota's system prompt and memory. `agy` 1.1.1 and later takes the prompt over "
    'stdin, and Naota re-measures that route daily; to force it now, set the environment '
    'variable NAOTA_AGY_PROMPT_DAI=stdin.)_',
)


def _localized(pair: tuple) -> str:
    return localefmt.chu(*pair)


# Stdin is fed in 4096-byte pieces, one pipe page: small enough to arrive as separate reads,
# large enough not to need tens of thousands of write calls.
_STDIN_PIECE = 4096


def _utf8_cut(data: bytes, start: int) -> int:
    """End of the piece starting at `start`, moved back so no UTF-8 character is split."""
    # continuation bytes look like 10xxxxxx and may never open a piece
    end = min(start + _STDIN_PIECE, len(data))
    while end < len(data) and data[end] & 0xC0 == 0x80:
        end -= 1
    return end


# Seen on Windows: Vietnamese letters (3 bytes each) arrived as three U+FFFD each. That is the
# mark of a reader that decodes every pipe chunk on its own. Naota's own reader was measured
# clean (a test cuts bytes mid-character and the text comes back whole), and the broken words
# were all from the system prompt, so the damage happens on the way IN, inside agy's stdin
# reader. Naota cannot fix agy but can place the boundaries: every piece ends between whole
# characters and is flushed. Writing bytes also keeps `\\n` from turning into `\\r\\n`.
def _ghi_stdin(proc, text: str) -> None:
    """Write the prompt to the child's stdin without ever splitting a UTF-8 character."""
    data = text.encode('utf-8')
    sink = getattr(proc.stdin, 'buffer', None) or proc.stdin
    as_bytes = sink is not proc.stdin or 'b' in getattr(proc.stdin, 'mode', '')
    start = 0
    while start < len(data):
        end = _utf8_cut(data, start)
        piece = data[start:end]
        sink.write(piece if as_bytes else piece.decode('utf-8'))
        with contextlib.suppress(Exception):
            sink.flush()
        start = end


_READ_FAILURE_WORDS = (
    'error',
    'fail',
    'denied',
    'not found',
    'no such',
    'permission',
    'cannot',
    "can't",
    'unable',
)


def _sounds_failed(text: str) -> bool:
    low = text.lower()
    return any(word in low for word in _READ_FAILURE_WORDS)


# Two stream shapes exist. The first build only knew `{"type": "tool_result", ...}`, while agy 1.x
# (measured on 1.4.12) wraps everything in a `step_update` event whose payload holds
# `step_type: tool`, a `state` of DONE and a `tool_info` with the `read_file` name, its
# `parameters.Path` and an `output` such as "1 lines, 34 bytes". Without that shape every event
# naming the file counted as a failed read, and every file-route turn got the "could NOT read"
# note although the model had read it all.
def _context_read_verdict(ev: dict, file_name: str) -> str:
    """What one agy event says about reading the context file: "doc_duoc", "da_thu" or ""."""
    if not file_name or file_name not in str(ev):
        return ''
    step = ev.get('step_update')
    if isinstance(step, dict):
        return _step_read_verdict(step, file_name)
    kind = str(ev.get('type') or ev.get('event') or '').lower()
    if kind not in ('tool_result', 'tool_output'):
        return 'da_thu'
    output = str(ev.get('output') or ev.get('content') or '')[:300]
    summary = f'{ev.get("status") or ""} {output}'
    return 'da_thu' if _sounds_failed(summary) else 'doc_duoc'


def _step_read_verdict(step: dict, file_name: str) -> str:
    # A text step that names the file proves nothing; neither does a tool step that is still
    # ACTIVE, failed, or was about another path.
    if str(step.get('step_type') or '').lower() != 'tool':
        return 'da_thu'
    info = step.get('tool_info')
    if not isinstance(info, dict):
        info = {}
    if file_name not in str(info.get('parameters') or ''):
        return 'da_thu'
    if str(step.get('state') or '').upper() != 'DONE':
        return 'da_thu'
    problem = step.get('error') or info.get('error') or ''
    report = f'{info.get("output") or ""} {problem}'
    return 'da_thu' if _sounds_failed(report[:300]) else 'doc_duoc'


# ---- Permission levels ----
# Only `--dangerously-skip-permissions` (auto-approve every tool) and `--sandbox` (restrict the
# terminal) are documented. agy has no read-only switch like Gemini CLI's
# `--approval-mode plan`, so `suggest` relies on the sandbox plus the system prompt rather than
# a hard CLI lock; the docs must say so.
def co_quyen_cho_mode(mode: Optional[str]) -> list[str]:
    """Naota's three levels as `agy` flags; anything unknown gets the strictest (fail closed)."""
    level = str(mode or '').strip().lower()
    if level not in ('full', 'auto'):
        # suggest and unknown values: sandbox when the CLI has it. suggest never auto-approves,
        # so it does not hit the broken pair described below.
        return ['--sandbox'] if co_co('--sandbox') else []
    # auto may write drafts in the brain. Headless agy stopping to ask would hang until the
    # deadline, so tools are approved automatically; money/order/post guards live in the MCP hub.
    # No `--sandbox` here (measured on agy 1.2.7, four runs each way): together with
    # --dangerously-skip-permissions the shell tool runs as a background task and one-shot mode
    # kills it after 5 s ("terminating 1 background task(s) on exit") with no output, while the
    # model still answers fluently and no log shows an error. Dropping the sandbox loses no real
    # defence, since outside actions are fenced by the hub.
    skip = '--dangerously-skip-permissions'
    return [skip] if co_co(skip) else []


# ---- Models ----
_LIST_KEYS = ('models', 'data', 'items', 'result')
_NAME_KEYS = ('slug', 'id', 'model', 'name', 'label', 'display_name')


def _entry_name(entry) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for key in _NAME_KEYS:
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ''


# The real JSON keys have not been measured, so both string lists and dict lists with the usual
# keys are accepted: being picky about one wrong key would leave the model picker empty.
def _models_from_json(parsed) -> list[str]:
    """Model names from `agy models` JSON, accepting several shapes."""
    entries = parsed
    if isinstance(parsed, dict):
        entries = next(
            (parsed[key] for key in _LIST_KEYS if isinstance(parsed.get(key), list)), parsed
        )
    names: list[str] = []
    for entry in entries if isinstance(entries, list) else []:
        name = _entry_name(entry)
        if name and name not in names:
            names.append(name)
    return names


# Measured on 1.1.12 (the owner sent `cat -A`): a "Fetching available models..." notice, then one
# model per line as `<slug><TAB><display name>`. The first build split columns on `\\s{2,}`, which
# misses a single tab, so the whole line became the model id and every turn failed; it also
# listed the notice as a model. An id is a slug and never contains a space; every notice does.
def _models_from_text(output: str) -> list[str]:
    """Model ids from plain `agy models` output."""
    names: list[str] = []
    for raw in output.splitlines():
        line = raw.strip().lstrip('*->•').strip()
        if not line or line.endswith(':'):
            continue
        slug = re.split(r'\t|\s{2,}', line)[0].strip()
        if slug and ' ' not in slug and slug not in names:
            names.append(slug)
    return names


# cli path -> fingerprint (`_chu_ky_cli`) of a build that refused `models --output-format json`.
# An upgrade changes the fingerprint, so a newer agy gets asked again.
_JSON_MODELS_REFUSED: dict = {}


def _run_models(cli: str, extra: list, env) -> subprocess.CompletedProcess:
    # stdin closed for the same reason as `_help_text`: no session means an interactive menu.
    return subprocess.run(
        [cli, 'models', *extra],
        stdin=subprocess.DEVNULL,
        env=env,
        capture_output=True,
        timeout=30,
        text=True,
        encoding='utf-8',
        errors='replace',
        creationflags=_no_window(),
    )


# No typed-in table: Google renames models often, and only the account knows what it is offered.
# `agy models` prints what the Antigravity IDE picker shows.
def list_models(env: Optional[dict] = None) -> Optional[list]:
    """Models as the CLI reports them; None when the CLI is not installed (callers say why).

    `env`: the plan account's variables (`plan_accounts.run_env`) laid over the server's own;
    None or {} asks account 1 (another account may be offered other models)."""
    binary = find_antigravity_cli()
    if not binary:
        return None
    # `agy models` only lists, it runs no agent turn.
    run_env = {**child_env.for_engine(), **env} if env else None
    # >= 1.1.12 knows --output-format for `models`; 1.5.15 dropped it again ("flags provided but
    # not defined"), so a build that refused once is not asked again.
    if co_co('--output-format') and _JSON_MODELS_REFUSED.get(binary) != _chu_ky_cli(binary):
        with contextlib.suppress(Exception):
            listed = _run_models(binary, ['--output-format', 'json'], run_env)
            if listed.returncode == 0 and (listed.stdout or '').strip():
                parsed = _models_from_json(json.loads(listed.stdout))
                if parsed:
                    return parsed
            elif 'not defined' in (listed.stderr or '') + (listed.stdout or ''):
                _JSON_MODELS_REFUSED[binary] = _chu_ky_cli(binary)
    try:
        plain = _run_models(binary, [], run_env)
    except Exception:
        return []
    return _models_from_text(plain.stdout or '') if plain.returncode == 0 else []


# ---- Sign-in ----
_AUTH_CACHE: dict = {'ts': 0.0, 'val': None}
_AUTH_FRESH_S = 60.0

# Disconnect on the Models page. `agy` keeps its Google session in the OS keyring, out of
# Naota's reach, so until 2026-11-05 the card had no Disconnect at all and an owner whose plan
# ran out could not say "stop using this". Disconnect now runs the CLI's own sign-out when this
# build lists one in `--help`, and otherwise switches the card off inside Naota
# (`model.antigravity_off`). The keyring session stays; "Connect again" turns the card back on.
_OFF_KEY = 'antigravity_off'


def naota_off() -> bool:
    """The owner switched this card off in Naota. Cheap: settings are cached by mtime."""
    switched_off = False
    with contextlib.suppress(Exception):
        import config as cfgmod

        model_settings = cfgmod.read_settings().get('model') or {}
        switched_off = bool(model_settings.get(_OFF_KEY))
    return switched_off


def _status(connected: bool = False, method: str = '', error: str = '', **extra) -> dict:
    return {'connected': connected, 'method': method, 'email': '', 'error': error, **extra}


def _switched_off_status() -> dict:
    notice = localefmt.chu(
        'Đã ngắt khỏi Naota. Bấm Kết nối lại để dùng tiếp.',
        'Disconnected from Naota. Tap Connect again to use it.',
    )
    state = {'connected': False, 'method': '', 'email': '', 'naota_off': True}
    state['error'] = notice
    return state


def logout_argv() -> Optional[list]:
    """The sign-out command of this machine's `agy`, or None when its `--help` lists none."""
    # Measured, not guessed: a subcommand the binary does not list is never run.
    binary = find_antigravity_cli()
    help_out = _help_text() if binary else ''
    if not help_out:
        return None
    for command in (('auth', 'logout'), ('logout',), ('signout',), ('sign-out',)):
        pattern = r'(?m)^\s*' + r'\s+'.join(re.escape(word) for word in command) + r'\b'
        if re.search(pattern, help_out):
            return [binary, *command]
    return None


def forget_status() -> None:
    """Forget the cached sign-in state; the next check asks the CLI again."""
    _AUTH_CACHE.update(ts=0.0, val=None)


def logout() -> dict:
    """Run the CLI's own sign-out when it has one. Returns {ok, cli_logout, error}; never raises."""
    command = logout_argv()
    if not command:
        return {'ok': True, 'cli_logout': False}
    try:
        proc = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=_no_window(),
        )
    except Exception as exc:
        return {'ok': True, 'cli_logout': False, 'error': f'{type(exc).__name__}: {exc}'}
    forget_status()
    if proc.returncode == 0:
        return {'ok': True, 'cli_logout': True}
    detail = (proc.stderr or proc.stdout or '').strip()[:300]
    return {'ok': True, 'cli_logout': False, 'error': detail or f'exit {proc.returncode}'}


# The cache keeps Vietnamese (a background thread refreshes it with nobody watching); the
# viewer's language is picked when the status is handed out.
_METHOD_KEYRING = 'google (keyring của máy)'
_NOT_SIGNED_IN_VI = (
    'Đã cài Antigravity CLI nhưng phiên của Naota chưa đăng nhập. Mở trang '
    'Code (Terminal) NGAY TRONG Naota, gõ `agy` rồi làm theo hướng dẫn - '
    'phải đăng nhập bằng ĐÚNG user đang chạy Naota; SSH bằng user khác '
    '(vd root) đăng nhập xong Naota vẫn không thấy.'
)
_STATUS_ENGLISH = {
    _METHOD_KEYRING: 'google (machine keyring)',
    _NOT_SIGNED_IN_VI: "Antigravity CLI is installed but Naota's session is not signed in. Open "
    'the Terminal page RIGHT IN Naota, type `agy` and follow the steps - you must sign in as '
    'the SAME user that runs Naota; signing in over SSH as another user (e.g. root) still '
    'leaves Naota unable to see it.',
}


def _not_installed_text() -> str:
    command = lenh_cai()
    return localefmt.chu(
        f'Chưa cài Antigravity CLI. Cài một lần: {command}',
        f'Antigravity CLI is not installed. Install it once: {command}',
    )


def _for_viewer(state: dict) -> dict:
    shown = dict(state)
    for field in ('method', 'error'):
        stored = shown.get(field) or ''
        english = _STATUS_ENGLISH.get(stored)
        if english is not None:
            shown[field] = localefmt.chu(stored, english)
    return shown


def _cache_is_fresh(now: float) -> bool:
    return bool(_AUTH_CACHE['val']) and now - _AUTH_CACHE['ts'] < _AUTH_FRESH_S


# `agy` keeps its session in the OS KEYRING, so there is no credential file to look at; the
# only check is asking the CLI. `models` serves as the probe (it needs an account and is far
# cheaper than a chat turn), and the answer is cached for a minute because the Models page
# calls this on every open.
def auth_status(bo_qua_cache: bool = False) -> dict:
    """Whether agy is signed in: {connected, method, email, error}."""
    if not find_antigravity_cli():
        return _status(error=_not_installed_text())
    if naota_off():
        return _switched_off_status()
    checked_at = time.time()
    if not bo_qua_cache and _cache_is_fresh(checked_at):
        return _for_viewer(_AUTH_CACHE['val'])
    if list_models():
        state = _status(connected=True, method=_METHOD_KEYRING)
    else:
        # The usual cause is the SAME-USER problem: people sign in to agy over SSH as root while
        # Naota runs as its own user. The dashboard terminal opens a shell as Naota's user.
        state = _status(error=_NOT_SIGNED_IN_VI)
    _AUTH_CACHE.update(ts=checked_at, val=dict(state))
    return _for_viewer(state)


_AUTH_LAM_MOI = {'dang_chay': False}  # single flight: one refresh thread at a time


def _refresh_in_background() -> None:
    _AUTH_LAM_MOI['dang_chay'] = True

    def refresh():
        try:
            auth_status(bo_qua_cache=True)
        except Exception as exc:  # never let the thread die holding the single-flight flag
            print(f'[antigravity] làm mới auth_status lỗi: {exc}', file=sys.stderr)
        finally:
            _AUTH_LAM_MOI['dang_chay'] = False

    threading.Thread(target=refresh, daemon=True, name='agy-auth-refresh').start()


# `auth_status` asks `agy` itself (a 20 s `--help` plus two 30 s `models` runs when the binary
# hangs), and `_providers_view` runs inside the async GET /settings handler, so a broken `agy`
# used to freeze every dashboard page with it. The price: the first look after start-up says
# "checking" and the Models card may read "not connected" for a few seconds.
def auth_status_nen() -> dict:
    """Sign-in status for hot paths (/settings, /providers): answered from cache at once, never
    spawning a process on the calling thread. A stale cache starts one background refresh."""
    if not find_antigravity_cli():
        return _status(error=_not_installed_text())
    if naota_off():
        return _switched_off_status()
    cached = _AUTH_CACHE['val']
    if _cache_is_fresh(time.time()):
        return _for_viewer(cached)
    if not _AUTH_LAM_MOI['dang_chay']:
        _refresh_in_background()
    if cached:
        # A stale answer beats blocking the app; it is at most one refresh behind.
        return _for_viewer(cached)
    return _status(dang_kiem=True)


# `agy` keeps its token in the OS keyring, so Naota cannot bridge it the way it once did for
# Gemini CLI, and a "Sign in" button that can do nothing is worse than one honest command.


# For VPS owners: `agy` detects a remote session from `SSH_CONNECTION` and prints a link to open
# elsewhere. Naota's terminal is a local pty, so before `terminal._env` started setting that
# variable on headless servers agy waited on a loopback port the remote browser could never
# reach. The steps below describe the paste-the-address flow that now runs.
def login_huong_dan() -> dict:
    """Sign-in instructions. There is deliberately no button on the dashboard."""
    return {
        'cai': lenh_cai(),
        'dang_nhap': 'agy',
        'ghi_chu': localefmt.chu(
            'Dùng trang Terminal (nhóm Năng lực) NGAY TRONG Naota - nó mở shell bằng đúng '
            'user đang chạy Naota, đăng nhập ở đó là Naota nhận liền. (SSH bằng user khác, '
            'vd root, đăng nhập xong Naota vẫn không thấy - đây là lý do hay gặp nhất của '
            "cảnh 'cài rồi mà không nhận'.) Gõ `agy`: nó in ra một đường link. Mở link đó trên "
            'máy của bạn, đăng nhập Google xong trình duyệt nhảy sang một địa chỉ localhost '
            'báo không mở được - đó là bước ĐÚNG, copy nguyên địa chỉ trên thanh URL rồi dán '
            'ngược vào terminal và Enter. Chỉ phải làm một lần.',
            'Use the Terminal page RIGHT IN Naota - it opens a shell as the same user running '
            'Naota, so signing in there is picked up right away. (Signing in over SSH as another '
            'user, e.g. root, still leaves Naota unable to see it - the most common reason for '
            "'installed but not recognized'.) Type `agy`: it prints a link. Open that link on "
            'your own machine; after the Google sign-in the browser jumps to a localhost address '
            'that fails to load - that is the CORRECT step, copy the whole address from the URL '
            'bar, paste it back into the terminal and press Enter. You only do this once.',
        ),
        'cuu_ho': localefmt.chu(
            'Nếu terminal không hiện chỗ dán (bản `agy` cũ): mở thêm một phiên terminal rồi '
            'chạy curl "<địa chỉ localhost vừa copy>" - cổng đó đang mở ngay trên máy chạy '
            'Naota nên mã về đúng chỗ.',
            'If the terminal shows no place to paste (older `agy`): open another terminal '
            'session and run curl "<the localhost address you copied>" - that port is open '
            'right on the machine running Naota, so the code lands in the right place.',
        ),
    }


# ---- MCP: wiring Naota's hub into the CLI ----
# Sources: Antigravity's official MCP docs, Google's Gemini CLI -> Antigravity migration guide,
# and two issues on `google-antigravity/antigravity-cli` (one pastes a WORKING config). Still not
# measured on a binary: where guessing remains there is an environment override, noted below.

# Three earlier attempts (`.antigravity/mcp.json` + `.antigravity/settings.json`, then
# `.agents/mcp_config.json`) never worked, for two stacked silent reasons:
# 1. Wrong key. Naota wrote `{"httpUrl": ...}`, the Gemini CLI schema copied from
#    `_apply_gemini_hub`. agy reads `serverUrl`; the migration guide says `url` was renamed to it.
#    An entry without a key agy knows has no address, so the server never starts and nothing
#    says why.
# 2. Wrong place. agy loads MCP from the HOME level:
#       ~/.gemini/config/mcp_config.json          (current, shared with Antigravity 2.0/IDE)
#       ~/.gemini/antigravity-cli/mcp_config.json (the path before the folder cleanup)
#    The workspace file `<project>/.agents/mcp_config.json` is documented, but an issue reports
#    agy finds it and IGNORES its `mcpServers`. So both levels are written: HOME works today,
#    the workspace copy gives per-brain isolation once that bug is fixed.

# The cost of writing HOME, stated openly: that file belongs to the owner and is shared with the
# Antigravity IDE, so (a) the IDE sees Naota's tools too and (b) two brains running agy at once
# overwrite each other's `X-Naota-Vault` header. Codex avoids this with an argv override
# (`mcp_hub.codex_vault_override`); here `_build_args` passes `--mcp-config` only when
# `co_co` finds it. NAOTA_AGY_MCP_HOME=0 keeps Naota out of HOME entirely.

# Where earlier builds guessed. Nothing is written there any more, but the files hold the hub
# token inside the brain (which git backup pushes to the owner's remote), so they get cleaned.
_OLD_GUESSED_PATHS = ('.antigravity/mcp.json', '.antigravity/settings.json')


# `serverUrl` is the documented key, and the working config in the upstream issue holds only
# `serverUrl` + `headers`. `url` rides along as an alias for 1.0.x builds: a reader skips an extra
# key, but a missing one silences the server. No `httpUrl`/`trust`/`timeout` (all Gemini CLI;
# `httpUrl` is what kept this brain without Naota's tools for several releases).


# NAOTA_AGY_MCP_KEY=serverUrl|url is a latch for a strict agy that rejects unknown keys. The file
# is rewritten every chat turn, so a hand edit would not stick.
def hub_entry(url: str, headers: Optional[dict] = None) -> dict:
    """One `mcpServers` entry in agy's own schema (not Gemini CLI's)."""
    choice = (os.environ.get('NAOTA_AGY_MCP_KEY') or '').strip()
    keys = {'serverUrl': ('serverUrl',), 'url': ('url',)}.get(choice, ('serverUrl', 'url'))
    entry: dict = dict.fromkeys(keys, url)
    entry.update({'headers': dict(headers)} if headers else {})
    entry['disabled'] = False
    return entry


def _duong_mcp_home() -> list[Path]:
    """HOME-level MCP configs that `agy` really loads; empty when the owner opted out."""
    opted_out = (os.environ.get('NAOTA_AGY_MCP_HOME') or '').strip() in ('0', 'false', 'no')
    if opted_out:
        return []
    custom = (os.environ.get('NAOTA_AGY_MCP_CONFIG') or '').strip()
    if custom:
        return [Path(custom).expanduser()]
    gemini = _home_dir() / '.gemini'
    return [gemini / 'config' / 'mcp_config.json', gemini / 'antigravity-cli' / 'mcp_config.json']


def duong_mcp(vault_root=None) -> list[Path]:
    """Every MCP config Naota writes for `agy`: HOME first, then the workspace."""
    found = _duong_mcp_home()
    if not vault_root:
        return found
    with contextlib.suppress(Exception):
        found.append(Path(vault_root).expanduser() / '.agents' / 'mcp_config.json')
    return found


def _load_json_object(path: Path) -> dict:
    """The file's JSON object; {} when it is missing, unreadable or not an object."""
    loaded = None
    if path.exists():
        with contextlib.suppress(Exception):
            loaded = json.loads(path.read_text(encoding='utf-8'))
    return loaded if isinstance(loaded, dict) else {}


def _set_hub_in_file(path: Path, hub: Optional[dict], remove_if_empty: bool = False) -> bool:
    """Put or remove the `naota` entry in ONE mcp_config file, leaving the owner's own servers."""
    # Recorded as the server's own write, so a gated team step running meanwhile is not blamed.
    with own_writes.server_write(path):
        return _rewrite_mcp_file(path, hub, remove_if_empty)


def _rewrite_mcp_file(path: Path, hub: Optional[dict], remove_if_empty: bool) -> bool:
    config = _load_json_object(path)
    current = config.get('mcpServers')
    servers = current if isinstance(current, dict) else {}
    if hub:
        servers['naota'] = hub
    elif 'naota' in servers:
        del servers['naota']
    if not servers:
        config.pop('mcpServers', None)
    else:
        config['mcpServers'] = servers
    # Only Naota's own old guessed files are ever deleted, and only when empty. The HOME file is
    # the owner's: at worst it is left as `{}`, still valid JSON.
    if remove_if_empty and not config:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            return False
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
    with contextlib.suppress(Exception):
        os.chmod(path, 0o600)  # holds the hub token
    return True


def _anchor_project(vault_root) -> None:
    # agy walks up from cwd and stops at a folder holding `.antigravitycli/`. Without that anchor
    # it picks an ancestor as the project root and the brain's `.agents/mcp_config.json` is out
    # of reach. Only the empty folder is created: a file inside it is the ignored project-local
    # path, and an empty mcp_config crashes the 1.x reader.
    try:
        (Path(vault_root).expanduser() / '.antigravitycli').mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        print(f'[antigravity mcp settings] neo project: {exc}', file=sys.stderr)


def _clean_old_guesses(vault_root) -> None:
    for relative in _OLD_GUESSED_PATHS:
        try:
            stale = Path(vault_root).expanduser() / relative
            if stale.exists():
                _set_hub_in_file(stale, None, remove_if_empty=True)
        except Exception as exc:
            print(f'[antigravity mcp settings] dọn {relative}: {exc}', file=sys.stderr)


# `hub=None` (hub off) removes `naota` everywhere and keeps servers the owner added. The answer is
# the FIRST file written (the HOME one, which agy really loads), or None when none was.
def ghi_mcp_settings(vault_root, hub: Optional[dict]) -> Optional[str]:
    """Wire Naota's hub into `agy`: the `naota` entry goes into the HOME and workspace configs."""
    has_brain = bool(vault_root)
    if has_brain:
        _anchor_project(vault_root)
    written_paths = []
    for path in duong_mcp(vault_root):
        try:
            if _set_hub_in_file(path, hub):
                written_paths.append(str(path))
        except Exception as exc:
            print(f'[antigravity mcp settings] {path}: {exc}', file=sys.stderr)
    if has_brain:
        _clean_old_guesses(vault_root)
    return written_paths[0] if written_paths else None


# It reads back the files instead of trusting the write: three times in a row the write succeeded
# with a wrong path or key, agy ran fine without a single tool, and nobody noticed.
def trang_thai_mcp(vault_root=None) -> dict:
    """Whether the hub really sits in agy's configs, so the Models page tells the truth."""
    files, missing = [], []
    for path in duong_mcp(vault_root):
        config_doc = {}
        if path.exists():
            with contextlib.suppress(Exception):
                config_doc = json.loads(path.read_text(encoding='utf-8'))
        entry = ((config_doc or {}).get('mcpServers') or {}).get('naota') or {}
        # Both key names count: with NAOTA_AGY_MCP_KEY=url the entry only has `url`.
        address = str(entry.get('serverUrl') or entry.get('url') or '')
        files.append({'path': str(path), 'co_naota': bool(address), 'url': address})
        if not address:
            missing.append(str(path))
    return {'ok': any(item['co_naota'] for item in files), 'files': files, 'thieu': missing}


# ---- One turn ----
# Seconds agy gets to quit by itself after its `result` line. Shutting down its language server,
# SQLite and file watchers takes it 2-3 s (agy 1.5.15); killing it halfway through that risks a
# half-written conversation database.
EXIT_GRACE_S = 20.0


# Work agy started in the background (a render, a build) lives in its process group, belongs to
# the owner and is adopted after the turn (tien_trinh_nen); `_kill_tree` would take it down too.
def end_engine_only(held: dict) -> None:
    """After the exit grace: stop agy itself, never its process group."""
    agy_proc = held.get('proc') if isinstance(held, dict) else None
    if agy_proc is None or agy_proc.poll() is not None:
        return
    try:
        agy_proc.terminate()
        agy_proc.wait(timeout=3)
    except Exception:  # noqa: BLE001 - a polite stop failed, force it
        with contextlib.suppress(Exception):
            agy_proc.kill()


def _event_kind(ev: dict) -> str:
    return str(ev.get('type') or ev.get('event') or '').lower()


# An error result does not count: its details may still arrive on stderr and in the exit code,
# which the retry logic in `query()` reads, so such a turn waits for the process.
def is_success_result(ev) -> bool:
    """A raw agy line that closes the turn cleanly (a `result` event whose status is SUCCESS)."""
    if not (isinstance(ev, dict) and _event_kind(ev) == 'result'):
        return False
    inner = ev.get('result')
    payload = inner if isinstance(inner, dict) else ev
    return str(payload.get('status') or 'SUCCESS').upper() == 'SUCCESS'


def _with_dirs(args: list, folders) -> list:
    if co_co('--add-dir'):
        for folder in folders:
            args += ['--add-dir', str(folder)]
    return args


def _bot_session_failed(reason: str) -> str:
    return localefmt.chu(
        f'Antigravity CLI không mở được phiên riêng cho bot ({reason}).',
        f"Antigravity CLI could not open the bot's own session ({reason}).",
    )


class AntigravityCLI:
    """One headless `agy` turn. Same event contract as ClaudeSDK/CodexCLI/GeminiCLI."""

    def __init__(
        self,
        cwd: Optional[str] = None,
        tag: str = 'chat',
        model: Optional[str] = None,
        instructions: Optional[str] = None,
    ):
        self.cli_path = find_antigravity_cli()
        self.cwd = cwd or os.getcwd()
        self.tag = tag
        self.model = model
        self.instructions = instructions
        self.mode = 'suggest'
        # An extra Google account's HOME (plan_accounts); None runs the machine's own login.
        self.agy_home = None
        # Set means "resume this thread".
        self.session_id = None
        # Per-turn mcp_config file, passed only if this agy accepts a config-file flag. With it
        # two brains running at once stop overwriting each other's X-Naota-Vault header in HOME.
        self.mcp_config: Optional[str] = None
        # The hub entry main wrote for this turn (`_apply_antigravity_hub`). `agy acp` ignores
        # the workspace mcp_config, so agy_acp hands this one to the session itself.
        self.hub_entry: Optional[dict] = None
        self.extra_args: list[str] = []
        self.include_dirs: list[str] = []
        # Reasoning depth set by `main._cli_do_sau_khac`; None sends no flag. It reaches the
        # command line only when `co_effort` finds both flag and value in --help.
        self.effort = None
        # Stream path (agy_warm.py), set by main for the owner's dashboard chat only:
        #   stream_turns  - run on a long-lived agy that can resume `session_id`;
        #   warm_key      - the conversation, so the process waits in warm_pool for the next turn;
        #   resume_prompt - what to send when the thread really continues (per-turn facts plus
        #                   the new message); `query(prompt)` then carries the full context.
        # Afterwards `session_id` is the thread agy ran and `resumable` says it may be stored.
        self.stream_turns = False
        self.warm_key = ''
        self.resume_prompt: Optional[str] = None
        self.resumable = False
        self.retry_one_shot = False
        # A customer bot's turn (main._antigravity_bot_stream): `agy acp` only, held to the bot's
        # own access (see agy_acp). `bot_tripped` names the native step that ended the turn.
        self.bot_turn = False
        self.bot_tripped = ''
        # Seconds per turn, 0 = none (the default since 2026-11-07, see `turn_cap_seconds`).
        # Read it through `turn_cap()`, which adds the suggest-mode net.
        self.timeout = turn_cap_seconds()

    def turn_cap(self) -> float:
        """The cap this turn really runs under, in seconds; 0 means none."""
        # full/auto pass --dangerously-skip-permissions, so agy never stops to ask and an uncapped
        # turn ends on its own, on Stop, or on a restart. suggest keeps SUGGEST_MODE_CAP unless
        # NAOTA_AGY_TIMEOUT sets one.
        configured = self.timeout or 0
        if configured > 0:
            return float(configured)
        auto_approved = str(self.mode or '').strip().lower() in ('full', 'auto')
        return 0.0 if auto_approved else SUGGEST_MODE_CAP

    def is_available(self) -> bool:
        return self.cli_path is not None

    def engine_env(self):
        """agy's environment: the server's own minus Naota's secrets (child_env, after
        Harness2#37), so `env` in agy's shell never shows the admin password or a Naota token."""
        base = child_env.for_engine()
        result_env = base
        # what agy's shell leaves running is adopted after the turn (tien_trinh_nen.ENV_MARK)
        with contextlib.suppress(Exception):
            import tien_trinh_nen

            result_env = tien_trinh_nen.mark_env(base, self.tag)
        # Extra Google account (plan_accounts, Linux only): its own HOME, token kept in a file
        # there instead of the machine's single keyring login.
        account_home = getattr(self, 'agy_home', None)
        if not account_home:
            return result_env
        return {**result_env, 'HOME': account_home, 'GEMINI_FORCE_FILE_STORAGE': 'true'}

    def _common_flags(self) -> list[str]:
        """Model, permission, effort and per-turn MCP flags shared by every way of running agy."""
        flags: list[str] = []
        if self.model and co_co('--model'):
            flags += ['--model', self.model]
        flags += co_quyen_cho_mode(self.mode)
        # Both checks matter: `co_effort` knows whether this CLI has the flag at all,
        # `model_khoa_effort` whether the chosen model already fixes the effort.
        effort_locked = model_khoa_effort(self.model)
        flags += [] if effort_locked else co_effort(self.effort)
        if self.mcp_config and co_co('--mcp-config', '--mcp-config-file'):
            flags += ['--mcp-config', self.mcp_config]
        return flags

    def stream_args(self, conversation_id: str = '') -> list[str]:
        """argv of a long-lived agy that takes one turn per stdin line (agy_warm.py)."""
        # Same flags as `_build_args` minus `-p` and `--print-timeout`: in this mode the timeout
        # would cap the whole process, so agy_warm keeps its own deadline per turn.
        argv = [self.cli_path, *self._common_flags()]
        argv += ['--input-format', 'stream-json', '--output-format', 'stream-json']
        argv += ['--conversation', conversation_id] if conversation_id else []
        _with_dirs(argv, self.include_dirs)
        return argv + list(self.extra_args)

    def acp_args(self) -> list[str]:
        """argv of `agy acp`, the Agent Client Protocol server (agy_acp.py). No --model or
        --effort: those are set on the session. Permission and folder flags as elsewhere."""
        if self.bot_turn:
            # Never auto-approve for a customer: every permission request reaches BOT_POLICY.
            return [self.cli_path, 'acp', *co_quyen_cho_mode('suggest')]
        return _with_dirs([self.cli_path, 'acp', *co_quyen_cho_mode(self.mode)], self.include_dirs)

    def _build_args(
        self,
        prompt_arg: Optional[str],
        resume: bool = True,
        extra: Optional[list] = None,
        stdin_recipe: str = '',
    ) -> list[str]:
        args = [self.cli_path, *self._common_flags()]
        if co_co('--output-format'):
            args += ['--output-format', 'stream-json']
        if resume and self.session_id and co_co('--conversation'):
            args += ['--conversation', self.session_id]
        _with_dirs(args, self.include_dirs)
        args += list(extra or [])
        # agy's own print-mode cap defaults to 5 minutes. Unset, long background work was cut at
        # minute 5 with a half answer and no error while Naota still waited.
        if co_co('--print-timeout'):
            turn_limit = self.turn_cap()
            limit_text = f'{int(turn_limit)}s' if turn_limit > 0 else NO_CAP_PRINT_TIMEOUT
            args += ['--print-timeout', limit_text]
        args.extend(self.extra_args)
        # The prompt flag goes LAST: agy ignores every flag after `-p`, so anything added below it
        # would drop `--output-format stream-json`, the CLI would print plain text and the stream
        # reader would hand the owner an empty bubble without a word of error.
        if prompt_arg is not None:
            return args + ['-p', prompt_arg]
        # stdin route: the syntax measured on this very machine (`_STDIN_RECIPES`, `_probe_stdin`).
        return args + list(dict(_STDIN_RECIPES).get(stdin_recipe or 'trong', []))

    # Synchronous and possibly slow (the first call runs `agy --help`, up to 20 s), so `query()`
    # runs it on a worker thread rather than in the event loop.
    def _chon_duong(self, full: str) -> str:
        """Route for this prompt: argv, stdin or context file."""
        forced = (os.environ.get('NAOTA_AGY_PROMPT_DAI') or '').strip().lower()
        if forced in ('file', 'argv'):
            return forced
        if forced != 'stdin':
            # Sized with _do_dai_argv, never len(): the OS counts bytes (Linux) or UTF-16 units
            # (Windows), and Vietnamese takes about 1.3 bytes a character.
            flags_size = sum(_do_dai_argv(piece) + 3 for piece in self._build_args(''))
            if _do_dai_argv(full) + flags_size <= _tran_argv():
                return 'argv'
        return duong_prompt_dai(self.cli_path)

    # There is no stream-json or one-shot way for a bot, not even with NAOTA_AGY_ACP=0: both load
    # agy's HOME MCP servers as they are.
    async def _customer_bot_turn(self, prompt: str) -> AsyncIterator[dict]:
        """A customer bot's turn: `agy acp` only, held to the bot's own access (see agy_acp)."""
        import agy_acp
        import agy_warm

        self.bot_tripped = ''
        if agy_acp.available():
            try:
                async for event in agy_acp.run(self, prompt):
                    yield event
            except agy_warm.Fallback as exc:
                yield {'type': 'error', 'content': _bot_session_failed(str(exc)[:200])}
        else:
            yield {
                'type': 'error',
                'content': localefmt.chu(
                    'Bản Antigravity CLI trên máy chưa có lệnh `agy acp`, thứ Naota cần để cho bot '
                    'trả lời khách mà không chạm vào công cụ và cấu hình MCP của máy. Cập nhật '
                    'agy (cài lại bằng lệnh trên trang Models) rồi nhắn lại.',
                    'This Antigravity CLI has no `agy acp` command, which Naota needs so a bot can '
                    "answer customers without touching the machine's own tools and MCP config. "
                    'Update agy (reinstall with the command on the Models page), then send the '
                    'message again.',
                ),
            }

    # `agy acp` goes first (it streams the model's thinking, agy_acp.py), then stream-json mode
    # (agy_warm.py). Each raises Fallback before yielding anything when it cannot start, and the
    # next way is tried. `finished['done']` is set when the turn is complete.
    async def _warm_turn(self, prompt: str, finished: dict) -> AsyncIterator[dict]:
        """Run the turn on a warm process that resumes the conversation."""
        import agy_acp
        import agy_warm

        candidates = []
        if agy_acp.enabled() and agy_acp.available():
            candidates.append(('acp', agy_acp.run))
        if co_co('--input-format'):
            candidates.append(('stream-json', agy_warm.run))
        self.retry_one_shot = False
        for label, runner in candidates:
            try:
                async for event in runner(self, prompt):
                    yield event
            except agy_warm.Fallback as exc:
                print(f'[antigravity] {label} path unavailable ({exc})', file=sys.stderr)
                continue
            if self.retry_one_shot:
                print(
                    f'[antigravity] {label} turn failed before any work, one-shot turn instead',
                    file=sys.stderr,
                )
                break
            finished['done'] = True
            return
        if candidates:
            # The one-shot turn opens a new thread with the whole context, never kept for resume.
            self.session_id = None
            self.resumable = False

    def _missing_cli_text(self) -> str:
        command = lenh_cai()
        return localefmt.chu(
            'Không tìm thấy Antigravity CLI (`agy`). Cài một lần trên máy chạy Naota:\n\n'
            f'`{command}`\n\nRồi gõ `agy` một lần để đăng nhập Google.',
            'Antigravity CLI (`agy`) not found. Install it once on the machine running Naota:\n\n'
            f'`{command}`\n\nThen type `agy` once to sign in to Google.',
        )

    async def query(self, prompt: str) -> AsyncIterator[dict]:
        """One chat turn. Picks how the prompt travels and retries when it did not arrive."""
        if self.cli_path:
            self.resumable = False
        else:
            yield {'type': 'error', 'content': self._missing_cli_text()}
            return
        if self.bot_turn:
            async for event in self._customer_bot_turn(prompt):
                yield event
            return
        import agy_warm

        warm_state: dict = {}
        warm = self.stream_turns and agy_warm.enabled()
        if warm:
            async for event in self._warm_turn(prompt, warm_state):
                yield event
        if warm_state.get('done'):
            return
        opening = first_message(self.instructions, prompt)
        # Routes, most faithful first: argv (whole, but hits the OS limit), stdin (whole, no
        # limit, the right one for long prompts), file (no limit, but the model must open it).
        route = await asyncio.to_thread(self._chon_duong, opening)
        # Every run below holds its errors instead of showing them at once: a run may still be
        # retried another way, and a red bubble followed by the real answer only confuses. One
        # build showed errors at once on the file route AND again at the end, i.e. twice.
        outcome: dict = {}
        async for event in self._mot_luot(opening, prompt, route, outcome, True):
            yield event

        # The model's name fixes the effort but `--effort` was sent: agy dies while parsing flags
        # (see `model_khoa_effort`). Drop the flag and rerun within this turn.
        conflicts = [e for e in outcome.get('cac_loi') or [] if _is_effort_conflict(e)]
        if self.effort and conflicts:
            print(
                f'[antigravity] model {self.model} không nhận --effort, chạy lại không cờ',
                file=sys.stderr,
            )
            remember_effort_conflict(self.model)
            self.effort, outcome = None, {}
            async for event in self._mot_luot(opening, prompt, route, outcome, True):
                yield event

        # Provider hiccup (503, timeout, bad gateway...): wait and ask again, but only when the
        # error is the waiting kind (`_la_loi_tam_thoi`), no text came out (it would show twice)
        # and no tool ran (a rerun would repeat sent messages or written files), the same rule
        # the API path follows in `engine.py`.
        retries = 0
        for pause in _NHIP_THU_LAI:
            produced = outcome.get('text') or outcome.get('co_tool')
            waitable = any(_la_loi_tam_thoi(e) for e in outcome.get('cac_loi') or [])
            if produced or not waitable:
                break
            retries += 1
            print(
                f'[antigravity] nhà cung cấp gãy tạm thời, chờ {pause}s rồi hỏi lại',
                file=sys.stderr,
            )
            await asyncio.sleep(pause)
            failed_run = outcome
            outcome = {}
            async for event in self._mot_luot(opening, prompt, route, outcome, True):
                yield event
            if not outcome.get('text') and not (outcome.get('cac_loi') or []):
                # A silent rerun keeps the earlier error rather than leaving nothing.
                outcome = failed_run

        # Over the command-line limit: rerun at once on a route without one, instead of handing
        # the owner "[Errno 7] Argument list too long".
        if outcome.get('qua_tran_argv'):
            measured = await asyncio.to_thread(duong_prompt_dai, self.cli_path)
            # the env override may force argv, and argv just failed
            fallback = 'file' if measured == 'argv' else measured
            print(
                f'[antigravity] prompt vượt trần dòng lệnh, chuyển sang {fallback}',
                file=sys.stderr,
            )
            outcome = {}
            async for event in self._mot_luot(opening, prompt, fallback, outcome, True):
                yield event
            route = fallback

        async for event in self._stdin_fallback(opening, prompt, route, outcome, retries):
            yield event

    async def _stdin_fallback(
        self, full: str, prompt: str, route: str, outcome: dict, retries: int
    ) -> AsyncIterator[dict]:
        """Move to the context file when stdin did not deliver, then close the turn."""
        # "The prompt did not arrive" takes three shapes: a clean run with no text (the CLI ate
        # stdin), exit 1 with an "empty prompt" usage error (the flag value is checked before
        # stdin), and an answer with broken diacritics (U+FFFD, a reader that decodes pipe chunks
        # one by one; it almost never shows up in a healthy answer).
        text = outcome.get('text') or ''
        refused = any(_la_loi_thieu_prompt(e) for e in outcome.get('cac_loi') or [])
        garbled = '\ufffd' in text
        on_stdin = route.startswith('stdin')
        lost = not text and (refused or not outcome.get('loi'))
        if on_stdin and (garbled or lost):
            reason = (
                'stdin làm hỏng dấu tiếng Việt'
                if garbled
                else 'công thức stdin bị CLI từ chối'
                if refused
                else 'stdin trả về rỗng'
            )
            print(f'[antigravity] {reason}, chuyển sang file ngữ cảnh', file=sys.stderr)
            await asyncio.to_thread(nho_duong, self.cli_path, 'file', reason)
            stdin_run = outcome
            outcome = {}
            async for event in self._mot_luot(full, prompt, 'file', outcome):
                yield event
            # The file route garbles too while stdin at least had text: keep that one and say the
            # bug is in the CLI.
            if garbled and not outcome.get('text'):
                outcome = stdin_run
        elif on_stdin and text:
            await asyncio.to_thread(nho_duong, self.cli_path, route, 'đã chạy được')
        else:
            # Not retried, so the held errors come out now, each explained.
            for message in outcome.get('cac_loi') or []:
                yield {'type': 'error', 'content': self._explain_error(message, retries)}
        for event in self._closing_events(outcome):
            yield event

    def _explain_error(self, message: str, retries: int) -> str:
        # A hiccup that outlasted the retries is Google's fault, and Naota already retried:
        # say so, instead of six lines of English that sound like a setup mistake.
        if _la_het_gio_luot(message):
            return _cau_bao_het_gio(message, self.turn_cap())
        if _la_loi_tam_thoi(message):
            return _outage_notice(message, retries)
        return message

    def _closing_events(self, outcome: dict) -> list:
        text = outcome.get('text') or ''
        if not text:
            return self._empty_turn_events(outcome)
        # An answer without the system prompt still reads fluently, so the owner could never tell
        # Naota forgot its rules and memory. Only said when it is KNOWN, though.
        if outcome.get('biet_doc_hay_khong', True) and not outcome.get('doc_duoc', True):
            print(
                f'[antigravity] model không đọc được file ngữ cảnh '
                f'{outcome.get("ten_ngu_canh")} (đã thử: {outcome.get("da_thu_doc")})',
                file=sys.stderr,
            )
            tried = outcome.get('da_thu_doc')
            text += _localized(_NOTE_FILE_UNREADABLE if tried else _NOTE_FILE_UNOPENED)
        elif '\ufffd' in text:
            # Still garbled after switching routes: nothing left within Naota's reach.
            print('[antigravity] câu trả lời vẫn còn ký tự hỏng sau khi đổi đường', file=sys.stderr)
            text += _localized(_NOTE_BROKEN_DIACRITICS)
        return [{'type': 'final', 'content': text}]

    @staticmethod
    def _empty_turn_events(outcome: dict) -> list:
        """What closes a turn that produced no answer text."""
        if outcome.get('loi'):
            # its errors were already shown, one by one
            return []
        if outcome.get('co_tool'):
            # The CLI ran its tools and then stopped without an answer. Its output did arrive,
            # so this is not the lost-stdout bug below, and "upgrade" would be the wrong advice.
            notice = localefmt.chu(
                'Antigravity CLI đã dùng công cụ nhưng kết thúc mà không viết câu trả lời nào. '
                'Hỏi lại; nếu lặp lại, báo nhà phát triển qua GitHub Issues.',
                'Antigravity CLI used its tools but ended without writing an answer. Ask again; '
                'if it happens again, tell the developer via GitHub Issues.',
            )
        else:
            # Last net: agy 1.0.0 lost stdout when run through a pipe (upstream issue). Silence
            # here would bring back the empty bubble of the Gemini CLI days.
            command = lenh_cai()
            notice = localefmt.chu(
                'Antigravity CLI chạy xong nhưng không trả về nội dung nào. Bản CLI quá cũ có lỗi '
                f'mất stdout khi chạy nền - thử nâng cấp: `{command}`',
                'Antigravity CLI finished but returned nothing. Very old CLI versions lose stdout '
                f'when run in the background - try upgrading: `{command}`',
            )
        return [{'type': 'error', 'content': notice}]

    def _context_write_error(self, exc: Exception) -> str:
        detail = f'{type(exc).__name__}: {exc}'
        return localefmt.chu(
            f'Không ghi được file ngữ cảnh cho Antigravity CLI ({detail}). Prompt của Naota dài '
            'hơn trần dòng lệnh của hệ điều hành nên phải đi qua file. Kiểm tra quyền ghi của '
            'thư mục state, hoặc đổi bộ não khác ở trang Models.',
            f'Could not write the context file for Antigravity CLI ({detail}). '
            "Naota's prompt is longer than the operating system's command-line limit, so it "
            'must go through a file. Check write permission on the state folder, or switch to '
            'another brain on the Models page.',
        )

    async def _mot_luot(
        self, full: str, prompt: str, duong: str, ket: dict, hold_errors: bool = False
    ) -> AsyncIterator[dict]:
        """Run exactly one `agy` process on the chosen route."""
        # Only in-flight events leave here (tool_call, usage, error, delta). The turn's outcome is
        # written into `ket` for `query()` to judge, because a `final` from this level would show
        # two answers as soon as a retry runs. `hold_errors` collects errors in `ket["cac_loi"]`
        # rather than showing them: this run may still be retried another way.
        context_path = context_name = ''
        prompt_arg = full
        extra_flags: list[str] = []
        if duong == 'file':
            try:
                context_path, context_name = _viet_file_ngu_canh(self.cwd, full)
            except Exception as exc:
                ket.update(text='', loi=True, doc_duoc=True, ten_ngu_canh='', cac_loi=[])
                yield {'type': 'error', 'content': self._context_write_error(exc)}
                return
            prompt_arg = _loi_nhac_file(context_name, prompt)
            # The file lives outside cwd, so its folder must be readable or the model sees the
            # path and cannot open it.
            if co_co('--add-dir'):
                extra_flags = ['--add-dir', str(Path(context_path).parent)]
        via_stdin = duong.startswith('stdin')
        # No resume on the file route: the CLI's history still says "read file X" from the last
        # turn, and that file is gone; Naota resends the full context anyway.
        args = self._build_args(
            None if via_stdin else prompt_arg,
            resume=duong != 'file',
            extra=extra_flags,
            stdin_recipe=duong.partition(':')[2],
        )
        event_loop = asyncio.get_running_loop()
        inbox: asyncio.Queue = asyncio.Queue()
        end_of_stream = object()
        stop_requested = threading.Event()
        reader_done = threading.Event()
        cap_hit = threading.Event()
        # Set once agy itself has exited (not its children); adopting left-behind work waits on it.
        agy_exited = threading.Event()
        proc_box: dict = {}

        # agy stops itself at --print-timeout and still prints a partial answer, so the watchdog
        # (whose clock starts earlier, at Popen) waits a minute longer rather than win that race.
        # No cap means no watchdog deadline at all.
        cap_s = self.turn_cap()
        own_timeout_slack = 60 if co_co('--print-timeout') else 0
        deadline = cap_s + own_timeout_slack if cap_s > 0 else None

        def publish(item):
            # A cancelled consumer may have closed its loop before the reader is done.
            with contextlib.suppress(RuntimeError):
                event_loop.call_soon_threadsafe(inbox.put_nowait, item)

        def wait_for_exit(proc):
            with contextlib.suppress(Exception):
                proc.wait()
            agy_exited.set()

        def guard(proc):
            # Cleanup must not depend on the asyncio task (which may be cancelled even before
            # Popen returns), and the deadline must fire while readline or a stdin write blocks.
            stopped_in_time = stop_requested.wait(deadline)
            if not stopped_in_time:
                cap_hit.set()
            if proc.poll() is None:
                _kill_tree(proc)

        def start_watchers(proc):
            threads = (
                (wait_for_exit, f'naota-agy-exit-{self.tag}'),
                (guard, f'naota-agy-watch-{self.tag}'),
            )
            for target, label in threads:
                threading.Thread(target=target, args=(proc,), daemon=True, name=label).start()

        def worker():
            proc = None
            try:
                child_env_vars = self.engine_env()
                proc = subprocess.Popen(
                    args,
                    cwd=self.cwd,
                    env=child_env_vars,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    bufsize=1,
                    creationflags=_no_window(),
                    start_new_session=(os.name != 'nt'),
                )
                with _PROC_LOCK:
                    _ACTIVE_PROCS[proc] = self.tag
                proc_box['proc'] = proc
                start_watchers(proc)
                # commands agy leaves running are followed after the turn (tien_trinh_nen)
                with contextlib.suppress(Exception):
                    import tien_trinh_nen

                    tien_trinh_nen.ghi_nhom(self.tag, proc.pid)
                with contextlib.suppress(Exception):
                    if via_stdin:
                        _ghi_stdin(proc, full)
                    proc.stdin.close()
                # stderr is drained on its own thread: reading it only after stdout closed let a
                # chatty agy (>64 KB of MCP logs) fill the pipe and block both sides until the cap.
                stderr_lines: list = []

                def drain_stderr():
                    with contextlib.suppress(Exception):
                        stderr_lines.extend(iter(proc.stderr.readline, ''))

                stderr_thread = threading.Thread(
                    target=drain_stderr, daemon=True, name=f'naota-agy-err-{self.tag}'
                )
                stderr_thread.start()
                for raw_line in iter(proc.stdout.readline, ''):
                    stripped = raw_line.strip()
                    if stripped:
                        publish(_parse_line(stripped))
                exit_code = proc.wait(timeout=cap_s or None)
                stderr_thread.join(timeout=5)
                stderr_text = ''.join(stderr_lines).strip()
                if cap_hit.is_set():
                    # Reported as agy's own time cap, which is never retried: the turn may
                    # already have acted outside.
                    message = f'[agy] print timeout after {cap_s:g}s with turn in progress'
                    publish({'_exit': -1, '_err': message})
                elif exit_code != 0 or stderr_text:
                    publish({'_exit': exit_code, '_err': stderr_text})
            except subprocess.TimeoutExpired:
                limit = int(cap_s)
                message = localefmt.chu(
                    f'Antigravity CLI chạy quá {limit}s nên bị cắt. Nếu việc thật sự dài thì '
                    'nâng biến môi trường NAOTA_AGY_TIMEOUT.',
                    f'Antigravity CLI ran over {limit}s and was cut off. If the job really is '
                    'long, raise the environment variable NAOTA_AGY_TIMEOUT.',
                )
                publish({'_exit': -1, '_err': message})
            except OSError as exc:
                # E2BIG: over the OS command-line limit after all (a large environment shares
                # ARG_MAX, or agy appends its own). Marked so `query()` reruns on stdin or file.
                too_long = getattr(exc, 'errno', None) in (errno.E2BIG, errno.ENAMETOOLONG)
                publish(
                    {'_exit': -1, '_err': f'{type(exc).__name__}: {exc}', '_qua_tran': too_long}
                )
            except Exception as exc:
                publish({'_exit': -1, '_err': f'{type(exc).__name__}: {exc}'})
            finally:
                stop_requested.set()
                if proc is not None:
                    with contextlib.suppress(Exception):
                        if proc.poll() is None:
                            _kill_tree(proc)
                        proc.wait(timeout=5)
                    with _PROC_LOCK:
                        _ACTIVE_PROCS.pop(proc, None)
                # The context file is removed here, not in the event loop: this thread always
                # finishes, even when the owner closed the tab and nobody drains the queue.
                if context_path and not os.environ.get('NAOTA_AGY_GIU_NGU_CANH'):
                    with contextlib.suppress(Exception):
                        os.unlink(context_path)
                if proc is None:
                    agy_exited.set()
                reader_done.set()
                publish(end_of_stream)

        threading.Thread(target=worker, name=f'naota-agy-{self.tag}', daemon=True).start()

        log = _TurnLog(duong, context_name, co_co('--output-format'))
        answered = False
        import text_breaks

        try:
            while not answered:
                event = await inbox.get()
                if event is end_of_stream:
                    break
                closes_turn = is_success_result(event)
                log.watch_raw(event)
                before = len(log.pieces)
                for out in self._doi_su_kien(event, log.pieces, log.side):
                    if out.get('type') == 'tool_call':
                        # it touched the outside world, so this run must never be repeated
                        log.used_tool = log.after_tool = True
                    if out.get('type') == 'error':
                        log.had_error = True
                        log.errors.append(str(out.get('content') or ''))
                        if hold_errors:
                            continue
                    yield out
                grew = len(log.pieces) > before and '_raw' not in event
                if grew and log.after_tool:
                    # 2026-11-16: text before and after a tool call reached the chat glued.
                    text_breaks.break_after_tool(log.pieces, before)
                    log.after_tool = False
                if grew:
                    # Live preview; the real answer is still the `final` at the end (after
                    # `_chot_van`). Raw lines are not previewed.
                    for piece in log.pieces[before:]:
                        if piece:
                            yield {'type': 'delta', 'content': piece}
                # A clean result means the answer is complete. agy still needs 2-3 s to shut its
                # language server down (1.5.15) and the chat used to wait for that; the worker now
                # lets agy exit on its own and only steps in after EXIT_GRACE_S.
                answered = closes_turn
        finally:
            if answered:
                grace = threading.Timer(EXIT_GRACE_S, end_engine_only, args=(proc_box,))
                grace.daemon = True
                grace.start()
                # adopting left-behind work waits until agy itself is gone (tien_trinh_nen)
                with contextlib.suppress(Exception):
                    import tien_trinh_nen

                    tien_trinh_nen.note_engine_exiting(self.tag, agy_exited)
            else:
                stop_requested.set()
                # This wait may be cut short by a second Stop; cleanup stays with the worker.
                await asyncio.to_thread(reader_done.wait, 5)
        ket.update(log.summary())

    # Field names are not fully measured, so every usual "text to show" shape is accepted, and a
    # line nobody recognises is kept as text: an ugly line beats a lost answer.
    def _doi_su_kien(self, ev: dict, cac_manh: list, chan: Optional[dict] = None) -> list:
        """One NDJSON line from `agy` -> zero or more events in Naota's contract."""
        if '_raw' in ev:
            # not JSON at all: shown as it came
            cac_manh.append(str(ev['_raw']))
            return []
        if '_exit' in ev:
            return _exit_events(ev)
        kind = _event_kind(ev)
        # agy nests the payload under the event's own name (measured on 1.1.12), e.g. an `init`
        # event carries `conversation_id` outside and `{"model", "cwd"}` under "init", a
        # `step_update` carries `step_type`/`text_delta` under "step_update", and `result` carries
        # `status`/`response`/`usage` under "result".
        # Reading only the outer level gave empty bubbles. One level is flattened; outer keys win
        # on a clash because `conversation_id` sits outside.
        nested = ev.get(kind)
        if isinstance(nested, dict):
            ev = {**nested, **{key: value for key, value in ev.items() if key != kind}}
        step_type = str(ev.get('step_type') or '').lower()
        if step_type == 'agent_response' and isinstance(chan, dict):
            _add_step_usage(chan, ev.get('usage'))
        # The real step kind is `step_type` (agy 1.2.8): every step arrives as `step_update`, and
        # a tool step looks like {"step_type":"tool","tool_name":"run_command","state":"ACTIVE"|
        # "DONE","step_index":2,"tool_info":{...}}. Before this branch tool calls vanished: no
        # progress in the chat, and `co_tool` stayed off so the turn looked safe to rerun.
        if step_type == 'tool':
            return _tool_step_events(ev, chan)
        if kind in ('init', 'session', 'conversation', 'start', 'system'):
            # A thread opens: keep its id so the next turn can resume it.
            self._pick_session_id(ev)
            return []
        if kind in ('tool_use', 'tool_call', 'tool'):
            return [
                {
                    'type': 'tool_call',
                    'name': str(ev.get('tool_name') or ev.get('name') or ''),
                    'id': _event_id(ev),
                    'input': ev.get('parameters') or ev.get('input') or {},
                }
            ]
        if kind in ('tool_result', 'tool_output'):
            output = str(ev.get('output') or ev.get('content') or '')
            return [
                {
                    'type': 'tool_result',
                    'id': _event_id(ev),
                    'status': str(ev.get('status') or ''),
                    'content': output[:2000],
                }
            ]
        if kind == 'error':
            return _error_line_events(ev)
        produced: list = []
        if kind in ('result', 'final', 'done', 'complete'):
            usage = _usage_event(ev, chan)
            if usage:
                produced.append(usage)
            if str(ev.get('status') or '').lower() == 'error':
                produced.append(_result_error(ev))
                return produced
            # The closing event repeats the WHOLE answer in `response` although the
            # `text_delta`s already built it, so adding it again would show it twice. It is not
            # dropped either: short answers on some builds come only as `result`. So it is
            # taken only when nothing else came, and otherwise kept for `_chot_van`.
            if cac_manh:
                keys = ('response', 'content', 'text', 'output')
                whole = _first_text(ev, keys) if chan is not None else ''
                if whole:
                    chan['toan_van'] = whole.strip()
                return produced
        # Anything else that looks like assistant text joins the answer. This is the catch-all
        # for shapes not measured yet, so it is broad on purpose.
        role = str(ev.get('role') or 'assistant').lower()
        if role in ('assistant', 'model', 'agent', ''):
            piece = _assistant_text(ev)
            if piece:
                cac_manh.append(piece)
        return produced

    def _pick_session_id(self, ev: dict) -> None:
        keys = ('conversation_id', 'session_id', 'conversationId', 'sessionId', 'id')
        ids = (ev.get(key) for key in keys)
        found = next(
            (value.strip() for value in ids if isinstance(value, str) and value.strip()), ''
        )
        if found:
            self.session_id = found


class _TurnLog:
    """What one agy process produced, gathered while its events stream past."""

    def __init__(self, route: str, context_name: str, streaming: bool):
        self.route = route
        self.context_name = context_name
        self.short_name = context_name.replace('\\', '/').rsplit('/', 1)[-1]
        # `--output-format stream-json` was requested; only then can missing tool events prove
        # anything (an old CLI, or 1.0.0 losing stdout, yields nothing but `_raw` lines).
        self.streaming = streaming
        self.pieces: list[str] = []
        self.errors: list[str] = []
        self.side: dict = {}  # reader side state; holds "toan_van" for `_chot_van`
        self.had_error = False
        self.too_long = False
        self.used_tool = False
        # a tool call came since the last text, so the next text opens a new paragraph
        self.after_tool = False
        # On the file route: did the model READ the file? Three states, not two. A `tool_call`
        # naming the file comes before anyone knows whether the read worked, and an old CLI
        # without stream output has no structured events at all, so the read counts only when a
        # tool RESULT without errors names the file, and no events means "unknown".
        self.read_ok = route != 'file'
        self.tried_read = False
        self.saw_json = False

    def watch_raw(self, event: dict) -> None:
        if event.get('_qua_tran'):
            self.too_long = True  # query() reruns on stdin or file
        if self.route != 'file' or self.read_ok:
            return
        if '_raw' not in event and '_exit' not in event:
            self.saw_json = True
        verdict = _context_read_verdict(event, self.short_name)
        if verdict == 'doc_duoc':
            self.read_ok = True
        elif verdict == 'da_thu':
            self.tried_read = True

    def summary(self) -> dict:
        answer = _chot_van(''.join(self.pieces).strip(), self.side.get('toan_van', ''))
        knows_read = self.route != 'file' or (self.streaming and self.saw_json)
        return {
            'text': answer,
            'loi': self.had_error,
            'cac_loi': self.errors,
            'ten_ngu_canh': self.context_name,
            'qua_tran_argv': self.too_long,
            'doc_duoc': self.read_ok,
            'da_thu_doc': self.tried_read,
            'co_tool': self.used_tool,
            'biet_doc_hay_khong': knows_read,
        }


def _not_signed_in_event(long_form: bool) -> dict:
    if long_form:
        notice = localefmt.chu(
            'Antigravity CLI chưa đăng nhập. Mở terminal trên máy chạy Naota, gõ `agy` rồi làm '
            'theo hướng dẫn (qua SSH thì nó in ra một link để mở trên máy bạn).',
            'Antigravity CLI is not signed in. Open a terminal on the machine running Naota, '
            'type `agy` and follow the steps (over SSH it prints a link to open on your own '
            'machine).',
        )
    else:
        notice = localefmt.chu(
            'Antigravity CLI chưa đăng nhập. Gõ `agy` một lần trên máy chạy Naota.',
            'Antigravity CLI is not signed in. Type `agy` once on the machine running Naota.',
        )
    return {'type': 'error', 'content': notice}


def _exit_events(ev: dict) -> list:
    """Events for the worker's own exit record (`_exit` / `_err`)."""
    code = ev.get('_exit')
    message = str(ev.get('_err') or '').strip()
    if code == 0 and not message:
        return []
    if _la_loi_chua_dang_nhap(message):
        return [_not_signed_in_event(long_form=True)]
    if not message:
        message = localefmt.chu(
            f'Antigravity CLI thoát với mã {code}.', f'Antigravity CLI exited with code {code}.'
        )
    return [{'type': 'error', 'content': message[:1500]}]


def _parse_line(line: str):
    """One stdout line: its JSON, or `{'_raw': line}` when it is not JSON."""
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return {'_raw': line}


def _event_id(ev: dict) -> str:
    return str(ev.get('tool_id') or ev.get('id') or '')


def _error_line_events(ev: dict) -> list:
    fallback = localefmt.chu('Antigravity CLI lỗi.', 'Antigravity CLI error.')
    message = str(ev.get('message') or ev.get('error') or fallback)
    if _la_loi_chua_dang_nhap(message):
        return [_not_signed_in_event(long_form=False)]
    if str(ev.get('severity') or 'error') == 'warning':
        return []
    return [{'type': 'error', 'content': message[:1500]}]


_USAGE_FIELDS = ('input_tokens', 'output_tokens', 'cache_read_tokens')


# input_tokens leaves the cached part out, so a call's context is input + cache_read. The `result`
# total is per turn for a one-shot process but the RUNNING total of the process in stream mode,
# so the turn's own numbers are summed here and the last call gives the size.
def _add_step_usage(side: dict, usage) -> None:
    """Sum a model call's usage into the turn (agy 1.5.15 puts it on agent_response steps)."""
    if not (isinstance(usage, dict) and usage):
        return
    totals = side.setdefault('_turn_usage', dict.fromkeys(_USAGE_FIELDS, 0))
    for field in totals:
        totals[field] += int(usage.get(field) or 0)
    side['_context_tokens'] = int(usage.get('input_tokens') or 0) + int(
        usage.get('cache_read_tokens') or 0
    )


def _usage_event(ev: dict, side: Optional[dict]) -> Optional[dict]:
    stats = ev.get('stats') or ev.get('usage') or {}
    # Only a stream turn (agy_warm) sums its steps; a one-shot process reports its own turn in
    # `result` already.
    summed = side.get('_turn_usage') if isinstance(side, dict) and side.get('stream_turn') else None
    if summed:
        stats = dict(summed, total_tokens=summed['input_tokens'] + summed['output_tokens'])
    if not isinstance(stats, dict) or not stats:
        return None
    # agy calls it cache_read_tokens (1.5.15), and its input_tokens excludes the cached part.
    cached = int(stats.get('cache_read_tokens') or stats.get('cached') or 0)
    fresh_input = int(stats.get('input_tokens') or 0)
    # how big the thread was at the turn's final model call; 0 when agy did not say
    context = int((side or {}).get('_context_tokens') or 0) or fresh_input + cached
    return {
        'type': 'usage',
        'context_tokens': context,
        'input_tokens': int(stats.get('input_tokens') or stats.get('prompt_tokens') or 0),
        'output_tokens': int(stats.get('output_tokens') or stats.get('completion_tokens') or 0),
        'total_tokens': int(stats.get('total_tokens') or 0),
        'cached': cached,
    }


def _result_error(ev: dict) -> dict:
    problem = ev.get('error') or {}
    message = str(problem.get('message') if isinstance(problem, dict) else problem) or ''
    fallback = localefmt.chu(
        'Antigravity CLI kết thúc với lỗi.', 'Antigravity CLI ended with an error.'
    )
    return {'type': 'error', 'content': message[:1500] or fallback}


def _first_text(ev: dict, keys: tuple) -> str:
    candidates = (ev.get(key) for key in keys)
    return next((value for value in candidates if _nonblank(value)), '')


def _assistant_text(ev: dict) -> str:
    for key in ('text_delta', 'content', 'text', 'delta', 'message', 'response', 'output'):
        value = ev.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            inner = value.get('text') or value.get('content')
            if isinstance(inner, str) and inner:
                return inner
    return ''


def _tool_step_events(ev: dict, side: Optional[dict]) -> list:
    """Events for an agy tool step. ACTIVE then DONE arrive for the SAME `step_index`, so steps
    are counted by index, not by line, or one call would show as two."""
    store = side if isinstance(side, dict) else {}
    announced = store.setdefault('_buoc_tool', set())
    step_id = str(ev.get('step_index') or ev.get('tool_id') or ev.get('id') or '')
    raw_info = ev.get('tool_info')
    info = raw_info if isinstance(raw_info, dict) else {}
    raw_params = info.get('parameters')
    params = raw_params if isinstance(raw_params, dict) else {}
    name, params = unwrap_mcp_call(str(ev.get('tool_name') or info.get('name') or ''), params)
    events = []
    if step_id not in announced:
        announced.add(step_id)
        events.append({'type': 'tool_call', 'name': name, 'id': step_id, 'input': params})
    if str(ev.get('state') or '').upper() == 'DONE':
        # The DONE line carries the tool's output (agy 1.5.15); the chat shows its tail under
        # the step, as for Claude Code and Codex.
        output = str(info.get('output') or '')[:2000]
        events.append({'type': 'tool_result', 'id': step_id, 'status': '', 'content': output})
    return events


_MCP_CALL = 'call_mcp_tool'
_HUB_RUN_TOOL = 'naota_run_tool'


def _nonblank(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


# Measured on agy 1.5.15: every MCP tool is reached through ONE native tool whose parameters hold
# `ServerName`, `ToolName` (for Naota: `naota_run_tool`), `Arguments` (the hub's own
# `{"name": <real tool>, "args": {...}}`), `toolAction` and a one-line `toolSummary`. With the hub
# wrapping once more behind `naota_run_tool` (the lazy tool tier), the chat showed
# "call_mcp_tool" for every hub call. The model's `toolSummary` rides along so the step label
# stays readable. Anything else comes back untouched.
def unwrap_mcp_call(name: str, params: dict) -> tuple[str, dict]:
    """agy's `call_mcp_tool` step -> the tool really called, with its own arguments."""
    if not isinstance(params, dict):
        return name, {}
    by_lower = {str(key).lower(): value for key, value in params.items()}
    target = by_lower.get('toolname')
    if name != _MCP_CALL or not _nonblank(target):
        return name, params
    target = target.strip()
    arguments = by_lower.get('arguments')
    if isinstance(arguments, str) and arguments.strip()[:1] == '{':
        # a label must never break a turn
        with contextlib.suppress(Exception):
            arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        arguments = {}
    inner = arguments.get('name')
    if target == _HUB_RUN_TOOL and _nonblank(inner):
        target = inner.strip()
        nested_args = arguments.get('args')
        arguments = nested_args if isinstance(nested_args, dict) else {}
    summary = by_lower.get('toolsummary')
    if _nonblank(summary) and 'toolSummary' not in arguments:
        arguments = {**arguments, 'toolSummary': summary.strip()}
    return target, arguments


# Seen: a gold-price bulletin on Telegram opened with "The task has been started in the
# background. Waiting for results." - the model's own words while waiting, swept up by the
# deliberately broad text catch in `_doi_su_kien`. The referee is `response` on the `result`
# event, the full final answer: when the gathered text ENDS with it and is longer, the extra
# part is at the front and is cut.


# Only `endswith` on purpose: a build that shortens `response` would still match as a substring,
# and trusting that would cut the real tail. No match keeps everything: a stray line the reader
# spots beats a paragraph nobody knows is missing.
def _chot_van(gathered: str, whole: str) -> str:
    """Trim interim text that slipped in FRONT of the final answer."""
    has_prefix = bool(whole) and bool(gathered) and gathered != whole and gathered.endswith(whole)
    return whole if has_prefix else gathered


_SIGN_IN_WORDS = (
    'not signed in',
    'not logged in',
    'sign in',
    'login required',
    'unauthenticated',
    'no active session',
    'authentication',
    'select login method',
)


# "select login method" is listed because agy without a session reports no error: it opens the
# sign-in menu and waits for a key, which for a background run is the same thing.
def _la_loi_chua_dang_nhap(message: str) -> bool:
    """Whether the text is about a missing sign-in."""
    low = (message or '').lower()
    return any(word in low for word in _SIGN_IN_WORDS)


def _captured_output(exc: subprocess.TimeoutExpired) -> str:
    collected = ''
    for chunk in (
        getattr(exc, 'stdout', None),
        getattr(exc, 'stderr', None),
        getattr(exc, 'output', None),
    ):
        if isinstance(chunk, bytes):
            chunk = chunk.decode('utf-8', 'replace')
        if chunk:
            collected += chunk
    return collected


def _check_failed(vi_text: str, en_text: str) -> dict:
    return {'ok': False, 'error': localefmt.chu(vi_text, en_text)}


def _reply_from_json(doc) -> str:
    fields = doc if isinstance(doc, dict) else {}
    texts = (fields.get(key) for key in ('response', 'result', 'content', 'text', 'output'))
    return next((value for value in texts if isinstance(value, str)), '')


# `models` alone proves the account is alive, not that chat works, and chat is exactly where
# Gemini CLI used to break, so this runs a real turn.
def kiem_tra_nhanh(timeout: float = 60.0) -> dict:
    """One tiny real turn for the "Check again" button on the Models page."""
    binary = find_antigravity_cli()
    if not binary:
        command = lenh_cai()
        return _check_failed(
            f'Chưa cài Antigravity CLI. {command}', f'Antigravity CLI is not installed. {command}'
        )
    json_flags = ['--output-format', 'json'] if co_co('--output-format') else []
    argv = [binary, *json_flags, '-p', 'Trả lời đúng một chữ: ok']
    try:
        # A closed stdin makes an agy without a session exit with an error instead of sitting in
        # its "Select login method" menu until the timeout.
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            env=child_env.for_engine(),  # a real agent turn
            capture_output=True,
            timeout=timeout,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=_no_window(),
        )
    except subprocess.TimeoutExpired as exc:
        # A timeout here almost always means "not signed in": with no session agy waits at the
        # sign-in menu and nobody types. "Did not answer in time" is true but sends the owner
        # the wrong way, so whatever it printed is checked first.
        printed = _captured_output(exc)
        if _la_loi_chua_dang_nhap(printed) or 'select login method' in printed.lower():
            return _check_failed(
                'Chưa đăng nhập - CLI đang đứng ở màn chọn cách đăng nhập. Mở terminal trên máy '
                'chạy Naota, gõ `agy` rồi làm theo hướng dẫn.',
                'Not signed in - the CLI is waiting at the sign-in method menu. Open a terminal '
                'on the machine running Naota, type `agy` and follow the steps.',
            )
        return _check_failed(
            'Antigravity CLI không trả lời kịp.', 'Antigravity CLI did not answer in time.'
        )
    except Exception as exc:
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    stdout_text = (proc.stdout or '').strip()
    code = proc.returncode
    if code != 0:
        problem = (proc.stderr or stdout_text or '').strip()
        if _la_loi_chua_dang_nhap(problem):
            return _check_failed(
                'Chưa đăng nhập. Gõ `agy` một lần trên máy chạy Naota.',
                'Not signed in. Type `agy` once on the machine running Naota.',
            )
        fallback = localefmt.chu(f'Thoát mã {code}', f'Exit code {code}')
        return {'ok': False, 'error': problem[:400] or fallback}
    if not stdout_text:
        command = lenh_cai()
        return _check_failed(
            'CLI chạy xong nhưng không in ra gì. Bản cũ có lỗi mất stdout khi chạy nền - nâng '
            f'cấp bằng: {command}',
            'The CLI finished but printed nothing. Old versions lose stdout when run in the '
            f'background - upgrade with: {command}',
        )
    try:
        doc = json.loads(stdout_text)
    except json.JSONDecodeError:
        return {'ok': True, 'reply': stdout_text[:200]}
    reported = doc.get('error') if isinstance(doc, dict) else None
    if reported:
        detail = reported.get('message') if isinstance(reported, dict) else reported
        return {'ok': False, 'error': str(detail)[:400]}
    return {'ok': True, 'reply': (_reply_from_json(doc) or stdout_text)[:200]}
