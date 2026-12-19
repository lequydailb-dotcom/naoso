"""`naota_run_command`: run ONE program inside the session's working folder, behind fences.

Why the owner's PTY (`terminal.py`) is not reused
-------------------------------------------------
That terminal is for a person. Its shell inherits the server environment, API keys from .env included
(terminal.py says so itself), and it lives on: exported variables, the folder it cd'ed into, jobs left
in the background. Handing it to a model would give away the keys plus a session nobody can audit.

This tool is the opposite: one program, one run, no state carried over, a whitelisted environment, a
time limit, an output limit.

Permission levels
-----------------
They come from the Coding session chip (`coding_store`); no new scale is invented here:

  suggest  never runs anything, the command comes back as text
  auto     only programs on the written allowlist, only inside the working folder
  full     runs anything except the hard-blocked programs

The `auto` allowlist is an explicit list on purpose. Codex only fences at its sandbox layer
(`aux_engine.py:18-21`), and Claude Code's allowlist belongs to that CLI alone, so this is the first
real command allowlist Naota owns.

No shell, ever
--------------
The command is split with `shlex.split` and handed to `subprocess` with the shell flag off. `&&`,
`||`, `;`, `|`, `>`, backticks and `$(...)` therefore mean nothing: they reach the program as plain
arguments. This is the most important fence in the file: through a shell, one semicolon would make
the allowlist worthless.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import winproc  # CREATE_NO_WINDOW, so a child does not flash a console window on Windows
from coding_ctx import AUTO, FULL, SUGGEST, CodingToolContext

# Seconds a command may take: the default fits one test run, the ceiling stops a model from asking
# for two hours and hanging the whole chat turn.
DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 900

# Characters of output handed back to the model. A verbose test run of a big repo can print hundreds
# of thousands; the head and the TAIL are kept, since the real error nearly always sits at the end.
OUTPUT_TOI_DA = 12_000
OUTPUT_HEAD = 3_000

# Shell operators, checked AFTER splitting and only as a token of their own. Checking the raw string
# would reject the most common commands: `python -c "import sys; sys.exit(3)"` has a ';' inside quotes
# and `grep "a|b"` a '|'. Once split, a quoted ';' stays inside its token while a real `&&` stands
# alone. This fence is about clarity, not safety (shell=False already makes metacharacters inert): it
# stops a model from writing `cd x && pytest` and believing the `cd` happened.
_SHELL_OPERATORS = frozenset({'&&', '||', ';', '|', '>', '>>', '<', '&'})

# Programs `auto` may start, matched on the program NAME (first token), never as a prefix, so
# `gitfoo` does not slip through as `git`. Reading and checking are in; touching anything outside the
# working folder, the network, or git history is not.
ALLOWLIST_AUTO = frozenset(
    {
        # run and check
        'pytest',
        'python',
        'python3',
        'node',
        'npm',
        'npx',
        'yarn',
        'pnpm',
        'go',
        'cargo',
        'make',
        'ruff',
        'flake8',
        'black',
        'mypy',
        'eslint',
        'tsc',
        # read the source tree
        'ls',
        'cat',
        'head',
        'tail',
        'wc',
        'find',
        'grep',
        'rg',
        'sed',
        'awk',
        'file',
        'stat',
        'du',
        'tree',
        'diff',
        # read-only git, narrowed further by _GIT_READ_ONLY
        'git',
    }
)

# git subcommands allowed at `auto`; commit, push, reset, checkout and clean rewrite history or
# throw work away, so they need `full`.
_GIT_READ_ONLY = frozenset(
    {
        'status',
        'diff',
        'log',
        'show',
        'branch',
        'remote',
        'ls-files',
        'rev-parse',
        'describe',
        'blame',
        'shortlog',
        'config',
    }
)

# Package-manager subcommands allowed at `auto`. `install` goes to the network and writes
# node_modules, so it waits for `full` (spec section 26: "package install only if policy allows").
_PACKAGE_MANAGERS = ('npm', 'yarn', 'pnpm')
_PACKAGE_READ_ONLY = frozenset({'test', 'run', 'exec', 'ls', 'list', 'why', 'audit'})

# Refused at EVERY level, `full` included. Not aimed at the owner: it keeps a model that answers in
# the wrong shape from wiping the machine. Short on purpose, a long list breeds false confidence.
CHAN_CUNG = frozenset(
    {
        'rm',
        'rmdir',
        'mkfs',
        'dd',
        'shutdown',
        'reboot',
        'halt',
        'poweroff',
        'chown',
        'chmod',
        'sudo',
        'su',
        'kill',
        'killall',
        'pkill',
        'curl',
        'wget',
    }
)

# The only environment variables passed down. The server's own environment holds the .env API keys,
# and a command a model wrote has no reason to see them.
_PASSED_ENV = (
    'PATH',
    'HOME',
    'LANG',
    'LC_ALL',
    'TMPDIR',
    'TEMP',
    'TMP',
    'SYSTEMROOT',
    'COMSPEC',
    'PATHEXT',
    'USERPROFILE',
)

_NO_SESSION_FOLDER = (
    'Phiên này chưa gắn thư mục làm việc nào. Mở trang Coding, chọn repo rồi thử lại.'
)
_OPERATOR_REFUSAL = (
    "Lệnh chứa toán tử shell '{token}'. Tool này chạy ĐÚNG MỘT chương trình, KHÔNG qua shell, "
    'nên nối lệnh hay chuyển hướng đều không có tác dụng. Tách thành nhiều lời gọi tool.'
)
_SUBSTITUTION_REFUSAL = (
    "Lệnh chứa thay thế lệnh ('{snippet}'). Tool này không qua shell nên nó KHÔNG chạy, chỉ "
    'thành chữ. Cần giá trị đó thì gọi một lời gọi tool riêng để lấy trước.'
)


@dataclass(frozen=True)
class KetQua:
    """What one call produced; `da_chay` is False when it was refused or only suggested."""

    ok: bool
    exit_code: int = 0
    output: str = ''
    error: str = ''
    elapsed: float = 0.0
    command: str = ''
    da_chay: bool = False


def _child_env() -> dict:
    """The whitelisted environment for the child; nothing else of the server's leaks through."""
    passed = {name: value for name, value in os.environ.items() if name in _PASSED_ENV}
    passed.setdefault('PATH', os.defpath)
    # Keep test runs from leaving bytecode next to the sources they read.
    passed['PYTHONDONTWRITEBYTECODE'] = '1'
    return passed


def _token_problem(token: str) -> str:
    """Why this single token cannot run without a shell, or '' when it is fine."""
    # A lone operator (`ls && pytest`) or one glued to the end of a word (`ls; whoami` gives 'ls;').
    if token in _SHELL_OPERATORS or (len(token) > 1 and token.endswith(';')):
        return _OPERATOR_REFUSAL.format(token=token)
    # Command substitution is harmless here (it stays text), but a model that writes it believes it
    # runs, so say so. Narrow on purpose: `python -c "print(1)"` has '(' but no '$('.
    if '$(' in token or token.count('`') >= 2:
        return _SUBSTITUTION_REFUSAL.format(snippet=token[:40])
    return ''


def tach(command: str) -> tuple[list[str], str]:
    """Split a command into argv. Gives ([], reason) when it cannot be split or needs a shell."""
    text = str(command or '').strip()
    if not text:
        return [], 'Lệnh rỗng.'
    if '\n' in text:
        return [], (
            'Lệnh có nhiều dòng. Tool này chạy ĐÚNG MỘT chương trình; tách thành nhiều lời gọi tool.'
        )
    try:
        argv = shlex.split(text)
    except ValueError as exc:
        return [], f'Không tách được lệnh ({exc}). Kiểm tra dấu nháy.'
    if not argv:
        return [], 'Lệnh rỗng sau khi tách.'
    for token in argv:
        problem = _token_problem(token)
        if problem:
            return [], problem
    return argv, ''


def _program_name(first_token: str) -> str:
    """Bare lowercase program name; `.exe` is dropped so `git.exe` on Windows matches `git`."""
    name = Path(first_token).name.lower()
    return name[:-4] if name.endswith('.exe') else name


def kiem_quyen(argv: list[str], muc: str) -> str:
    """Whether level `muc` may run `argv`: '' when it may, otherwise the reason it may not."""
    program = _program_name(argv[0])
    if program in CHAN_CUNG:
        return (
            f"'{program}' bị chặn ở MỌI mức quyền, kể cả toàn quyền. Đây là rào cứng của Naota để "
            'một lời gọi sai khuôn không phá được máy. Cần thật thì chủ máy tự chạy trong terminal.'
        )
    if muc == FULL:
        return ''
    if muc != AUTO:
        return (
            f"Mức quyền hiện tại là '{muc}', không chạy lệnh. Nâng chip của phiên lên 'auto' "
            "hoặc 'full' trên trang Coding."
        )
    if program not in ALLOWLIST_AUTO:
        return (
            f"'{program}' không nằm trong danh sách lệnh được phép ở mức 'auto'. Mức này chỉ cho "
            "chạy thử và đọc. Nâng chip của phiên lên 'full' nếu thật sự cần."
        )

    subcommand = argv[1].lower() if len(argv) > 1 else ''
    if program == 'git' and subcommand not in _GIT_READ_ONLY:
        allowed = ', '.join(sorted(_GIT_READ_ONLY))
        return (
            f"'git {subcommand}' đổi lịch sử hoặc cây làm việc nên không chạy ở mức 'auto'. "
            f'Mức này chỉ cho git chỉ đọc: {allowed}.'
        )
    if program in _PACKAGE_MANAGERS and subcommand not in _PACKAGE_READ_ONLY:
        allowed = ', '.join(sorted(_PACKAGE_READ_ONLY))
        return (
            f"'{program} {subcommand}' không chạy ở mức 'auto' (cài gói thì đụng mạng và ghi "
            f'ngoài thư mục làm việc). Mức này cho: {allowed}.'
        )
    return ''


def _shorten(text: str) -> str:
    """Keep the head and the tail of a long output; the middle goes."""
    text = text or ''
    overflow = len(text) - OUTPUT_TOI_DA
    if overflow <= 0:
        return text
    tail = text[-(OUTPUT_TOI_DA - OUTPUT_HEAD) :]
    marker = f'\n\n… [cắt {overflow:,} ký tự ở giữa] …\n\n'
    return text[:OUTPUT_HEAD] + marker + tail


def _resolve_folder(ctx: CodingToolContext, cwd: str) -> tuple[str, str]:
    """The folder to run in, held inside the workspace. Gives (path, '') or ('', reason)."""
    workspace = Path(ctx.workspace_root).resolve()
    asked = str(cwd or '').strip() or '.'
    try:
        folder = (workspace / asked).resolve()
    except (OSError, ValueError):
        return '', f"Đường dẫn '{asked}' không hợp lệ."
    inside = folder == workspace or workspace in folder.parents
    if not inside:
        return '', (
            f"'{asked}' nằm ngoài thư mục làm việc ({workspace}). Lệnh chỉ chạy được bên trong "
            'thư mục đó.'
        )
    if not folder.is_dir():
        return '', f"Không có thư mục '{asked}' trong thư mục làm việc."
    return str(folder), ''


def _time_limit(timeout_s) -> float:
    """The caller's timeout as seconds between 1 and MAX_TIMEOUT_S; anything unreadable is the default."""
    try:
        seconds = float(timeout_s) if timeout_s else DEFAULT_TIMEOUT_S
    except (TypeError, ValueError):
        seconds = DEFAULT_TIMEOUT_S
    return max(1.0, min(seconds, MAX_TIMEOUT_S))


def _refusal(ctx: CodingToolContext, command: str, cwd: str) -> tuple[list[str], str, str]:
    """Run every fence in order. Gives (argv, folder, '') when the command may run, else a reason."""
    if not ctx.active:
        return [], '', _NO_SESSION_FOLDER
    argv, reason = tach(command)
    if reason:
        return [], '', reason
    reason = kiem_quyen(argv, ctx.permission_mode)
    if reason:
        return [], '', reason
    if ctx.permission_mode == SUGGEST:
        # kiem_quyen has refused `suggest` already; the branch stays so the intent reads in the code.
        return [], '', "Mức 'suggest' chỉ đề xuất, không chạy."
    folder, reason = _resolve_folder(ctx, cwd)
    if reason:
        return [], '', reason
    return argv, folder, ''


def chay(
    command: str, ctx: CodingToolContext, cwd: str = '.', timeout_s: float | None = None
) -> KetQua:
    """Run one command. Never raises: every failure comes back as a KetQua the model can read.

    An exception in the middle of a batch of tool calls would end the whole turn of a text-driven
    engine, whereas an error sentence lets the model correct itself on the next round.
    """
    text = str(command or '').strip()
    argv, folder, reason = _refusal(ctx, text, cwd)
    if reason:
        return KetQua(False, command=text, error=reason)

    limit = _time_limit(timeout_s)
    started = time.monotonic()
    try:
        done = subprocess.run(
            argv,
            cwd=folder,
            env=_child_env(),
            timeout=limit,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            # Must stay shell=False: see the module docstring.
            shell=False,
            # Naota on Windows runs without a console (start-naota.vbs), so every console child would
            # get its own black window flashing up; pytest, git and npm are exactly that kind.
            creationflags=winproc.no_window(),
        )
    except FileNotFoundError:
        return KetQua(
            False,
            command=text,
            elapsed=time.monotonic() - started,
            error=f"Không tìm thấy chương trình '{argv[0]}' trên máy này.",
        )
    except subprocess.TimeoutExpired:
        return KetQua(
            False,
            command=text,
            elapsed=time.monotonic() - started,
            da_chay=True,
            error=f'Lệnh chạy quá {int(limit)} giây nên đã bị dừng.',
        )
    except OSError as exc:
        return KetQua(
            False,
            command=text,
            elapsed=time.monotonic() - started,
            error=f'Không chạy được: {type(exc).__name__}: {exc}',
        )

    combined = done.stdout or ''
    if done.stderr:
        combined = combined + '\n[stderr]\n' + done.stderr if combined else done.stderr
    return KetQua(
        ok=done.returncode == 0,
        exit_code=done.returncode,
        output=_shorten(combined),
        elapsed=time.monotonic() - started,
        command=text,
        da_chay=True,
    )


def ket_qua_cho_model(kq: KetQua) -> str:
    """The result as the model reads it (spec section 18): exit code first, then the text."""
    if kq.da_chay:
        header = f'exit={kq.exit_code} ({kq.elapsed:.1f}s)'
        body = f'ERROR: {kq.error}\n{kq.output}' if kq.error else kq.output or '(không có output)'
        return f'{header}\n{body}'.rstrip()
    # Refused or only suggested: the reason is all there is to read.
    return f'ERROR: {kq.error}'
