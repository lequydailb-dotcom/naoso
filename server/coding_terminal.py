"""A real shell for the API engines, offered only at the Full access level of a Coding session.

Why it exists
-------------
`run_command.py` launches one program per call: no shell, no memory between calls, no background
jobs, and a fixed block on `rm`, `curl`, `chmod`, `kill`. That is fine for the Auto level (run the
tests, read the repo) but too little to actually program: no `cd`, no pipes, no dev server to try
things against, no package install. The CLI engines all ship a real terminal, so an API engine
running the same model used to do visibly worse work. This module closes that gap.

The design borrows ideas from Hermes Agent (github.com/NousResearch/hermes-agent, MIT): one fresh
bash per command that still remembers cwd and exported variables through a snapshot file, a
registry for background processes, a hard stop for machine-wrecking commands, and output trimmed
to its head and tail. The code here is Naota's own.

What actually keeps this safe
-----------------------------
- Only the Full level of a Coding session gets it. Auto keeps `run_command` (allowlist, no shell),
  Plan runs nothing, and ordinary chat never sees the tool (mcp_hub decides that).
- There is deliberately NO list of banned everyday tools here. Inside a real shell such a list is
  theatre: `python -c "import shutil; shutil.rmtree('x')"` walks straight past it. The real fences:
    1. `kiem_rao_cung` refuses only what can wreck the whole machine (recursive rm of /, system
       folders or home, mkfs, dd onto a raw disk, fork bombs, kill -1, power off or reboot,
       sudo/su), including when hidden inside `bash -c '...'` or `eval`.
    2. A restore point is taken before a turn that changes things (`coding_checkpoint`), so the
       Undo button on the Coding page can roll it back.
    3. The child environment is built from an allowlist instead of inheriting the server's env
       (which holds Naota's API keys), and anything named like a secret is dropped too.
    4. Output passes through `secret_redact` before the model reads it.
    5. mcp_hub writes every command to mcp_audit.jsonl.
  On the VPS Naota runs in Docker, so "the whole machine" means the container.

On Windows without bash the shell is PowerShell: only the working folder carries over between
commands (not variables), and a background job does not announce its own end (the watcher in
tien_trinh_nen is POSIX only).
"""

from __future__ import annotations

import atexit
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import secret_redact
import winproc
from config import STATE_DIR

POSIX = os.name != 'nt'

# Per-session state (remembered cwd, env snapshot, logs) lives under here.
THU_MUC = STATE_DIR / 'coding-terminal'

# Seconds. Three minutes covers an ordinary build or test run. Past ten minutes nobody should be
# kept waiting inside one chat turn, so such a request is moved to the background instead.
DEFAULT_TIMEOUT = 180
FOREGROUND_LIMIT = 600

# What the model gets to read: at most 50k characters, split 40% head and 60% tail because the
# real error is almost always near the end.
OUTPUT_TOI_DA = 50_000
HEAD_SHARE = 0.4
# The untrimmed copy on disk is capped too, so a forgotten `yes` cannot fill the disk.
FULL_LOG_CAP = 5_000_000
LOG_KEEP_SECONDS = 7 * 86400
SCRIPT_KEEP_SECONDS = 86400
TAIL_KEEP_BYTES = 65_536

# Background processes.
NEN_MOI_PHIEN = 16
MACHINE_JOB_CAP = 64
FINISHED_JOB_TTL = 30 * 60
DEFAULT_LOG_LINES = 200
MAX_WAIT_SECONDS = 600

EMPTY_COMMAND = 'ERROR: lệnh rỗng.'
NO_ROOTS = 'ERROR: phiên này chưa gắn thư mục làm việc nào.'


# --------------------------------------------------------------------------------------------
# Child environment
# --------------------------------------------------------------------------------------------
# Built up from nothing: the server's own env carries the API keys from .env. A little wider than
# run_command's list because programming tools want the user, the time zone and the install
# folders of Go, Java, nvm and friends.
_PASSTHROUGH_VARS = frozenset(
    'PATH HOME LANG LC_ALL LC_CTYPE TZ USER LOGNAME SHELL TMPDIR TEMP TMP SYSTEMROOT COMSPEC '
    'PATHEXT USERPROFILE APPDATA LOCALAPPDATA PROGRAMFILES WINDIR JAVA_HOME GOPATH GOROOT '
    'NVM_DIR PYENV_ROOT CARGO_HOME RUSTUP_HOME'.split()
)
# Second filter by name, in case an allowed variable was somehow given a secret-looking value.
_SECRET_NAME = re.compile(r'(KEY|TOKEN|SECRET|PASSW|CREDENTIAL|COOKIE|PRIVATE)', re.I)
# Output is for a model: no colours, no pager, and never a password prompt (a git command waiting
# for a password just hangs until the timeout).
_QUIET_TERMINAL = {
    'TERM': 'dumb',
    'PAGER': 'cat',
    'GIT_PAGER': 'cat',
    'NO_COLOR': '1',
    'GIT_TERMINAL_PROMPT': '0',
    'PYTHONUNBUFFERED': '1',
    'NAOTA_TERMINAL': '1',
}


def env_sach() -> Dict[str, str]:
    """The environment every command runs with: allowlisted, secret-free, non-interactive."""
    result = {}
    for name, value in os.environ.items():
        if name in _PASSTHROUGH_VARS and _SECRET_NAME.search(name) is None:
            result[name] = value
    if 'PATH' not in result:
        result['PATH'] = os.defpath
    if POSIX and 'HOME' not in result:
        result['HOME'] = str(Path.home())
    result.update(_QUIET_TERMINAL)
    return result


# --------------------------------------------------------------------------------------------
# Hard stop for machine-wrecking commands
# --------------------------------------------------------------------------------------------
_ALWAYS_REFUSED = frozenset({'sudo', 'su', 'doas', 'shutdown', 'reboot', 'halt', 'poweroff'})
# Programs that only run another program; looked through to find the real one.
_WRAPPERS = frozenset(
    {
        'env',
        'exec',
        'nohup',
        'time',
        'command',
        'builtin',
        'nice',
        'ionice',
        'timeout',
        'xargs',
        'setsid',
        'stdbuf',
        'watch',
        'strace',
    }
)
_SHELLS = frozenset({'sh', 'bash', 'zsh', 'dash', 'ksh', 'fish'})
_PROTECTED_DIRS = frozenset(
    [
        '/',
        '/*',
        '~',
        '~/',
        '~/*',
        '$HOME',
        '${HOME}',
        '$HOME/*',
        '${HOME}/*',
        '/bin',
        '/boot',
        '/dev',
        '/etc',
        '/home',
        '/lib',
        '/lib64',
        '/opt',
        '/proc',
        '/root',
        '/sbin',
        '/srv',
        '/sys',
        '/usr',
        '/var',
        '/usr/local',
        '/usr/bin',
        '/usr/lib',
        '/var/lib',
        '/mnt',
        '/media',
        '/System',
        '/Users',
        '/Library',
        '/Applications',
        'C:\\',
        'C:/',
        'C:\\Windows',
        'C:/Windows',
    ]
)
_FORK_BOMB_RE = re.compile(r':\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;?\s*:')
_RAW_DISK = '/dev/(sd[a-z]|hd[a-z]|nvme\\d|vd[a-z]|xvd[a-z]|mmcblk\\d|disk\\d|rdisk\\d)'
_DD_TO_DISK_RE = re.compile('\\bdd\\b[^\\n]*\\bof=' + _RAW_DISK)
_REDIRECT_TO_DISK_RE = re.compile('>\\s*' + _RAW_DISK)
_ASSIGNMENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
_DURATION_RE = re.compile(r'^\d+[smhd]?$')
_SEGMENT_BREAKS = ';&|\n()`'
_MAX_NESTING = 4


def _split_segments(cmd: str) -> List[str]:
    """Cut a command line into simple commands at ; & | newline ( ) ` and $( outside quotes.

    A plain regex split would read `echo "a; sudo b"` as two commands and refuse it for nothing.
    Command substitution still runs inside double quotes, so ` and $( count as breaks there too.
    """
    pieces: List[str] = []
    current: List[str] = []
    quote = ''
    pos = 0
    size = len(cmd)

    def close_piece() -> None:
        pieces.append(''.join(current))
        current.clear()

    while pos < size:
        ch = cmd[pos]
        step = 1
        if ch == '\\' and quote != "'" and pos + 1 < size:
            current.append(cmd[pos : pos + 2])
            step = 2
        elif quote:
            opens_subst = quote == '"' and (ch == '`' or cmd.startswith('$(', pos))
            if ch == quote:
                quote = ''
                current.append(ch)
            elif opens_subst:
                close_piece()
                step = 2 if ch == '$' else 1
            else:
                current.append(ch)
        elif ch == "'" or ch == '"':
            quote = ch
            current.append(ch)
        elif cmd.startswith('$(', pos):
            close_piece()
            step = 2
        elif ch in _SEGMENT_BREAKS:
            close_piece()
        else:
            current.append(ch)
        pos += step
    close_piece()
    return [piece.strip() for piece in pieces if piece.strip()]


def _words(segment: str) -> List[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        # Unbalanced quotes: a rough split is still good enough to spot the program name.
        return segment.split()


def _is_wrapper_option(token: str) -> bool:
    return (
        token.startswith('-')
        or _DURATION_RE.match(token) is not None
        or _ASSIGNMENT_RE.match(token) is not None
    )


def _real_command(tokens: List[str]) -> List[str]:
    """Skip leading VAR=value pairs and wrapper programs (env, nohup, timeout...)."""
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if _ASSIGNMENT_RE.match(token):
            idx += 1
        elif os.path.basename(token) in _WRAPPERS:
            idx += 1
            while idx < len(tokens) and _is_wrapper_option(tokens[idx]):
                idx += 1
        else:
            break
    return tokens[idx:]


def _segment_commands(cmd: str):
    """Yield (program basename, tokens) for every simple command found in `cmd`."""
    for segment in _split_segments(cmd):
        tokens = _real_command(_words(segment))
        if tokens:
            yield os.path.basename(tokens[0]), tokens


def _normalize_target(token: str) -> str:
    cleaned = token.strip().strip('\'"')
    if len(cleaned) > 1 and cleaned.endswith('/') and cleaned != '~/':
        cleaned = cleaned.rstrip('/') or '/'
    return cleaned


def _secret_refusal(cmd: str) -> str:
    """Refusal text when the command touches one of Naota's secret files, at every level."""
    try:
        import secret_guard

        hit = secret_guard.check_text(cmd)
        if hit:
            secret_guard.note_blocked('naota_terminal', hit, cmd)
            return 'ERROR: ' + secret_guard.refusal(hit)
    except Exception:  # noqa: BLE001 - a broken guard must not take ordinary commands down
        pass
    return ''


def _wipes_protected_dir(args: List[str]) -> bool:
    options = [arg for arg in args if arg.startswith('-') and arg != '--']
    recursive = False
    for option in options:
        if option == '--recursive':
            recursive = True
        elif not option.startswith('--') and ('r' in option or 'R' in option):
            recursive = True
    if not recursive:
        return False
    return any(_normalize_target(arg) in _PROTECTED_DIRS for arg in args if not arg.startswith('-'))


def _refusal_for(prog: str, tokens: List[str], depth: int) -> str:
    args = tokens[1:]
    if prog in _ALWAYS_REFUSED:
        return f"lệnh '{prog}'"
    if prog.startswith('mkfs'):
        return 'định dạng ổ đĩa (mkfs)'
    if prog in ('init', 'telinit') and args and args[0] in ('0', '6'):
        return f"'{prog} {args[0]}' (tắt hoặc khởi động lại máy)"
    if prog == 'systemctl' and not {'poweroff', 'reboot', 'halt', 'kexec'}.isdisjoint(args):
        return 'tắt hoặc khởi động lại máy qua systemctl'
    if prog in ('kill', 'pkill') and tokens[-1] == '-1':
        return 'kill -1 (giết mọi tiến trình)'
    if prog == 'rm' and _wipes_protected_dir(args):
        return 'xoá đệ quy thư mục gốc, thư mục hệ thống hoặc thư mục home'
    # Look inside `bash -c '...'` and `eval ...` for the same things.
    inner = ''
    if prog in _SHELLS and '-c' in args:
        flag_at = tokens.index('-c', 1)
        if flag_at + 1 < len(tokens):
            inner = tokens[flag_at + 1]
    elif prog == 'eval' and args:
        inner = ' '.join(args)
    if inner:
        return kiem_rao_cung(inner, depth + 1)
    return ''


def kiem_rao_cung(cmd: str, sau: int = 0) -> str:
    """Why `cmd` is refused as machine-wrecking, or "" when it is not. Applies at every level."""
    if sau > _MAX_NESTING:
        return ''
    text = str(cmd or '')
    if _FORK_BOMB_RE.search(text.replace(' ', '')) or _FORK_BOMB_RE.search(text):
        return 'fork bomb'
    if _DD_TO_DISK_RE.search(text) or _REDIRECT_TO_DISK_RE.search(text):
        return 'ghi thẳng vào ổ đĩa thô'
    for prog, tokens in _segment_commands(text):
        reason = _refusal_for(prog, tokens, sau)
        if reason:
            return reason
    return ''


# Destructive yet legitimate while programming. They still run at Full, but force a restore point
# first and are tagged as dangerous in the audit log.
_DANGEROUS_PATTERNS = tuple(
    re.compile(source, re.I)
    for source in (
        r'\brm\s+(-\S+\s+)*-[a-z]*r',
        r'\brm\s+.*--recursive',
        r'\bgit\s+reset\s+--hard',
        r'\bgit\s+push\b.*(\s-f\b|--force)',
        r'\bgit\s+clean\s+-\S*f',
        r'\bgit\s+(checkout|restore)\s+(--\s+)?\.(\s|$)',
        r'\bgit\s+branch\s+-D\b',
        r'\bfind\b.*\s-delete\b',
        r'\bchmod\s+(-\S+\s+)*0?777\b',
        r'\bchown\s+-R\b',
        r'\b(curl|wget)\b[^|\n]*\|\s*(ba|z|da)?sh\b',
        r'>\s*\S*\.env\b',
        r'\.ssh/',
        r'\b(drop|truncate)\s+(table|database|schema)\b',
        r'\bdelete\s+from\s+\w+\s*;?\s*(\"|\'|$)',
        r'\bdocker\s+(system|volume)\s+prune\b',
    )
)


def la_nguy_hiem(cmd: str) -> bool:
    text = str(cmd or '')
    for pattern in _DANGEROUS_PATTERNS:
        if pattern.search(text):
            return True
    return False


# Commands that only look. Anything not listed is assumed to write and gets a restore point first;
# that costs little because a turn takes at most one.
_READ_ONLY_PROGRAMS = frozenset(
    'ls cat head tail wc grep rg pwd echo which type file stat du df tree diff env printenv '
    'date whoami uname ps less more true id hostname find'.split()
)
_READ_ONLY_GIT = frozenset(
    'status log diff show branch remote ls-files rev-parse describe blame shortlog grep'.split()
)
_BRANCH_EDIT_FLAGS = ('-d', '-D', '-m', '-M')
_FIND_ACTIONS = ('-delete', '-exec', '-execdir')
_WRITES_TO_FILE_RE = re.compile(r'(^|[^>&0-9])>(?![&>]?\s*/dev/null)')


def _git_only_reads(tokens: List[str]) -> bool:
    subcommand = ''
    for token in tokens[1:]:
        if not token.startswith('-'):
            subcommand = token
            break
    if subcommand not in _READ_ONLY_GIT:
        return False
    return not (subcommand == 'branch' and any(t in _BRANCH_EDIT_FLAGS for t in tokens))


def la_chi_doc(cmd: str) -> bool:
    if _WRITES_TO_FILE_RE.search(cmd):
        return False
    for prog, tokens in _segment_commands(cmd):
        if prog == 'git':
            if not _git_only_reads(tokens):
                return False
        elif prog not in _READ_ONLY_PROGRAMS:
            return False
        elif prog == 'find' and any(t in _FIND_ACTIONS for t in tokens):
            return False
    return True


# Commands that never exit on their own, or push themselves into the background. In the
# foreground they hang until the timeout or die with the shell, so the model is sent to
# background=true instead.
_LONG_RUNNING_PATTERNS = tuple(
    re.compile(source, re.I)
    for source in (
        r'\b(npm|pnpm|yarn|bun)\s+(run\s+)?(dev|start|serve|watch)\b',
        r'\bnext\s+(dev|start)\b',
        r'\bvite(\s|$)(?!\s*build)',
        r'\buvicorn\b',
        r'\bgunicorn\b',
        r'\bflask\s+run\b',
        r'\bmanage\.py\s+runserver\b',
        r'\bpython3?\s+-m\s+http\.server\b',
        r'\brails\s+s(erver)?\b',
        r'\bphp\s+artisan\s+serve\b',
        r'\bstreamlit\s+run\b',
        r'\bdocker[ -]compose\s+up\b(?!.*\s-d\b)',
        r'\bnodemon\b',
        r'\bjupyter\s+(notebook|lab)\b',
        r'\btail\s+-f\b',
    )
)
_SELF_BACKGROUND_RE = re.compile(r'(^|\s)(nohup|setsid|disown)(\s|$)')
_TRAILING_AMP_RE = re.compile(r'[^&]&\s*$')
_SELF_BACKGROUND_HINT = (
    'Lệnh tự đẩy mình xuống nền (&, nohup, setsid). Ở đây tiến trình đó sẽ bị dọn khi lệnh kết '
    'thúc và không ai thấy log. Gọi lại với background=true (bỏ & và nohup), rồi xem log bằng '
    'naota_process.'
)
_NEVER_EXITS_HINT = (
    'Lệnh này chạy mãi không tự thoát (dev server, watch, tail -f). Chạy tiền cảnh là treo tới '
    'hết giờ. Gọi lại với background=true, rồi dùng naota_process action=log để xem nó in gì.'
)


def can_chay_nen(cmd: str) -> str:
    text = str(cmd or '').strip()
    if _SELF_BACKGROUND_RE.search(text) or _TRAILING_AMP_RE.search(text):
        return _SELF_BACKGROUND_HINT
    if any(pattern.search(text) for pattern in _LONG_RUNNING_PATTERNS):
        return _NEVER_EXITS_HINT
    return ''


# --------------------------------------------------------------------------------------------
# Output shaping
# --------------------------------------------------------------------------------------------
_ESCAPE_SEQ_RE = re.compile(
    r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]'
)


def _last_redraw(line: str) -> str:
    """A progress bar rewrites its line with \\r; keep only what was drawn last."""
    if '\r' not in line:
        return line
    return line.rstrip('\r').split('\r')[-1]


def lam_sach(text: str) -> str:
    """Drop terminal escape codes, collapse \\r redraws, then mask secrets."""
    plain = _ESCAPE_SEQ_RE.sub('', text or '')
    if '\r' in plain:
        plain = '\n'.join(_last_redraw(line) for line in plain.split('\n'))
    return secret_redact.redact_secrets(plain)


def cat_output(text: str, full_path: str = '') -> str:
    """Trim `text` to OUTPUT_TOI_DA characters, keeping its head and its tail."""
    total = len(text)
    if total <= OUTPUT_TOI_DA:
        return text
    head_len = int(OUTPUT_TOI_DA * HEAD_SHARE)
    tail_len = OUTPUT_TOI_DA - head_len
    hint = ''
    if full_path:
        hint = (
            f' Bản đầy đủ: {full_path} (đọc bằng naota_terminal, ví dụ '
            f"sed -n '1,200p' hoặc grep trên file đó)."
        )
    marker = f'\n\n… [đã cắt {total - OUTPUT_TOI_DA:,} trên {total:,} ký tự ở giữa.{hint}] …\n\n'
    return text[:head_len] + marker + text[-tail_len:]


_EXIT_MEANINGS = {
    126: 'file không chạy được (thiếu quyền thực thi?)',
    127: 'không tìm thấy lệnh (chưa cài, hoặc sai PATH)',
    130: 'bị ngắt (Ctrl-C)',
    137: 'bị giết (SIGKILL, có thể hết RAM)',
    143: 'bị dừng (SIGTERM)',
}


# --------------------------------------------------------------------------------------------
# Session state on disk
# --------------------------------------------------------------------------------------------
def _safe_sid(sid: str) -> str:
    fallback = 'khong-phien'
    return re.sub(r'[^A-Za-z0-9_.-]', '_', str(sid or fallback))[:80] or fallback


def thu_muc_phien(sid: str) -> Path:
    folder = THU_MUC / _safe_sid(sid)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _inside_roots(path: str, roots: List[str]) -> bool:
    try:
        target = Path(path).resolve()
    except (OSError, ValueError):
        return False
    for root in roots:
        try:
            base = Path(root).resolve()
        except (OSError, ValueError):
            continue
        if target == base or base in target.parents:
            return True
    return False


def _session_cwd(sid: str, roots: List[str]) -> Tuple[str, str]:
    """The remembered cwd plus a notice when it had to be reset to the main root.

    A cwd that wandered outside the session's folders, or that no longer exists, goes back to
    roots[0]; the reset is written down so the notice appears once, not on every command.
    """
    cwd_file = thu_muc_phien(sid) / 'cwd'
    try:
        saved = cwd_file.read_text(encoding='utf-8').strip()
    except OSError:
        saved = ''
    if not saved:
        return roots[0], ''
    if Path(saved).is_dir() and _inside_roots(saved, roots):
        return saved, ''
    try:
        cwd_file.write_text(roots[0], encoding='utf-8')
    except OSError:
        pass
    notice = (
        f"(Thư mục đang đứng '{saved}' nằm ngoài thư mục làm việc hoặc không còn, đã đặt lại về "
        f'{roots[0]}.)'
    )
    return roots[0], notice


def _prune_old_files(folder: Path) -> None:
    now = time.time()
    # Background scripts cannot be removed right away (bash keeps reading the file while it runs),
    # so they are swept here once they are a day old.
    for path in [*folder.glob('*.log'), *folder.glob('cmd-*.sh')]:
        keep_for = LOG_KEEP_SECONDS if path.suffix == '.log' else SCRIPT_KEEP_SECONDS
        try:
            if path.stat().st_mtime < now - keep_for:
                path.unlink()
        except OSError:
            pass


def _drain_pipe(pipe, sink, cap: int, tail: List[bytes]) -> int:
    """Copy `pipe` into `sink` up to `cap` bytes, keep roughly the last 64 KB in `tail`.

    Returns how many bytes the pipe produced in total.
    """
    seen = 0
    while True:
        block = pipe.read(TAIL_KEEP_BYTES)
        if not block:
            return seen
        room = cap - seen
        if room > 0:
            sink.write(block[:room])
        seen += len(block)
        tail.append(block)
        while len(tail) > 1 and sum(map(len, tail)) > 2 * TAIL_KEEP_BYTES:
            del tail[0]


def _git_bash() -> Optional[str]:
    return shutil.which('bash') if POSIX else None


def _find_powershell() -> Optional[str]:
    for name in ('pwsh', 'powershell'):
        found = shutil.which(name)
        if found:
            return found
    return None


def _creation_flags() -> int:
    """Windows: no console flash and a process group of its own, so the whole tree can be stopped.

    POSIX uses start_new_session for that and needs no flag.
    """
    own_group = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    return 0 if POSIX else own_group | winproc.no_window()


def _signal_group(pid: int, sig) -> bool:
    """Send `sig` to the process group; False when the group is already gone."""
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return False
    return True


def _stop_group(proc: subprocess.Popen) -> None:
    """Stop the whole process group: TERM, three seconds of grace, then KILL."""
    try:
        if not POSIX:
            subprocess.run(
                ['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                capture_output=True,
                creationflags=winproc.no_window(),
            )
            return
        if not _signal_group(proc.pid, signal.SIGTERM):
            return
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            _signal_group(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _write_posix_script(command: str, sid: str, cwd: str, main_root: str, save_state: bool) -> Path:
    """Write the bash script for one command; optionally have it save cwd and exports after."""
    folder = thu_muc_phien(sid)
    snapshot = folder / 'env.sh'
    quoted = shlex.quote
    snapshot_tmp = quoted(str(folder / 'env.sh.tmp'))
    body: List[str] = []
    if snapshot.is_file():
        body.append(f'source {quoted(str(snapshot))} >/dev/null 2>&1')
    body.append(f'cd -- {quoted(cwd)} 2>/dev/null || cd -- {quoted(main_root)}')
    body.append(command)
    if save_state:
        body.extend(
            [
                '__naota_rc=$?',
                f'pwd -P > {quoted(str(folder / "cwd"))} 2>/dev/null',
                f'export -p > {snapshot_tmp} 2>/dev/null && mv -f {snapshot_tmp} '
                f'{quoted(str(snapshot))}',
                'exit $__naota_rc',
            ]
        )
    script = folder / f'cmd-{uuid.uuid4().hex[:8]}.sh'
    script.write_text('\n'.join(body) + '\n', encoding='utf-8')
    return script


def _ps_quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _build_argv(
    command: str, sid: str, cwd: str, main_root: str, save_state: bool
) -> Tuple[List[str], Optional[Path], str]:
    """(argv, script file to delete afterwards, error). Bash on POSIX, PowerShell on Windows."""
    bash = _git_bash()
    if bash:
        script = _write_posix_script(command, sid, cwd, main_root, save_state)
        return [bash, '--noprofile', '--norc', str(script)], script, ''
    powershell = _find_powershell()
    if not powershell:
        return (
            [],
            None,
            'Máy này không có bash lẫn PowerShell nên không có terminal. Dùng '
            'naota_run_command (chạy một chương trình, không qua shell).',
        )
    source = f'Set-Location -LiteralPath {_ps_quote(cwd)}\n{command}\n'
    if save_state:
        cwd_file = _ps_quote(thu_muc_phien(sid) / 'cwd')
        source += (
            '$__c = $LASTEXITCODE\n'
            f'(Get-Location).Path | Out-File -Encoding utf8 -LiteralPath {cwd_file}\n'
            'exit $__c\n'
        )
    return [powershell, '-NoProfile', '-NonInteractive', '-Command', source], None, ''


def _resolve_workdir(workdir: str, cwd: str, roots: List[str]) -> Tuple[Optional[str], str]:
    """(resolved folder or None, the cleaned text the caller gave)."""
    wanted = str(workdir).strip()
    candidate = Path(wanted)
    if not candidate.is_absolute():
        candidate = Path(cwd) / wanted
    if _inside_roots(str(candidate), roots) and candidate.is_dir():
        return str(candidate.resolve()), wanted
    return None, wanted


def _parse_float(value, fallback: float) -> float:
    try:
        return float(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


def _parse_int(value, fallback: int) -> int:
    try:
        return int(value or fallback)
    except (TypeError, ValueError):
        return fallback


def _screen(command, roots: List[str], foreground: bool) -> Tuple[str, str]:
    """Checks shared by both run modes: (cleaned command, refusal text or "")."""
    text = str(command or '').strip()
    if not text:
        return text, EMPTY_COMMAND
    if not roots:
        return text, NO_ROOTS
    blocked = _secret_refusal(text) or kiem_rao_cung(text)
    if blocked.startswith('ERROR: '):
        return text, blocked
    if blocked:
        return text, _hard_refusal_text(blocked, foreground)
    return text, ''


def _hard_refusal_text(reason: str, foreground: bool) -> str:
    text = (
        f'ERROR: chặn cứng: {reason}. Naota không cho model chạy lệnh có thể phá cả máy, ở '
        'mọi mức quyền.'
    )
    if foreground:
        text += ' Cần thật thì chủ máy tự chạy trong tab Terminal.'
    return text


def _decode_clean(raw: bytes) -> str:
    return lam_sach(raw.decode('utf-8', errors='replace'))


def _discard(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------------------------
# Foreground run
# --------------------------------------------------------------------------------------------
def _run_and_capture(argv, cwd, log_path, limit):
    """Run argv, stream its output to `log_path`. Returns (exit code, bytes seen, tail, timed out)."""
    tail: List[bytes] = []
    produced = [0]
    timed_out = False
    with open(log_path, 'wb') as sink:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env_sach(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=POSIX,
            creationflags=_creation_flags(),
        )

        def pump() -> None:
            produced[0] = _drain_pipe(proc.stdout, sink, FULL_LOG_CAP, tail)

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            timed_out = True
            _stop_group(proc)
        reader.join(timeout=5)
        code = -1 if proc.returncode is None else proc.returncode
    return code, produced[0], tail, timed_out


def _readable_output(log_path: Path, produced: int, tail: List[bytes]) -> str:
    """Output the model reads; the full copy stays on disk only when it had to be trimmed."""
    try:
        raw = log_path.read_bytes()
    except OSError:
        raw = b''
    if produced > FULL_LOG_CAP:
        note = (
            f'\n… [output dài {produced:,} byte, file chỉ giữ {FULL_LOG_CAP:,} byte đầu; '
            'đuôi bên dưới]\n'
        )
        raw += note.encode() + b''.join(tail)[-TAIL_KEEP_BYTES:]
    text = _decode_clean(raw)
    if len(text) > OUTPUT_TOI_DA:
        try:
            log_path.write_text(text, encoding='utf-8')
        except OSError:
            pass
        return cat_output(text, str(log_path))
    _discard(log_path)
    return text


def chay(
    command: str,
    sid: str,
    roots: List[str],
    timeout: Optional[float] = None,
    workdir: str = '',
    brain_root: str = '',
    chat_id: str = '',
) -> str:
    """Run one command and return the text the model reads; never raises.

    `roots` are the session's resolved working folders, the main one first.
    """
    cmd, problem = _screen(command, roots, foreground=True)
    if problem:
        return problem
    background_hint = can_chay_nen(cmd)
    if background_hint:
        return 'ERROR: ' + background_hint
    limit = max(1.0, _parse_float(timeout, DEFAULT_TIMEOUT))
    if limit > FOREGROUND_LIMIT:
        started = chay_nen(cmd, sid, roots, workdir=workdir, brain_root=brain_root, chat_id=chat_id)
        return (
            f'Xin chờ {int(limit)} giây là quá {FOREGROUND_LIMIT} giây cho một lệnh tiền cảnh, nên '
            f'đã chuyển sang chạy nền.\n{started}'
        )

    cwd, reset_notice = _session_cwd(sid, roots)
    # A workdir applies to this one command and must not overwrite the session's remembered cwd.
    one_off = bool(str(workdir or '').strip())
    if one_off:
        resolved, wanted = _resolve_workdir(workdir, cwd, roots)
        if resolved is None:
            return (
                f"ERROR: workdir '{wanted}' không phải thư mục nằm trong thư mục làm việc của "
                f'phiên ({", ".join(roots)}).'
            )
        cwd = resolved

    folder = thu_muc_phien(sid)
    _prune_old_files(folder)
    argv, script, error = _build_argv(cmd, sid, cwd, roots[0], save_state=not one_off)
    if error:
        return 'ERROR: ' + error
    stamp = time.strftime('%Y%m%d-%H%M%S')
    log_path = folder / f'out-{stamp}-{uuid.uuid4().hex[:6]}.log'
    began = time.time()
    try:
        code, produced, tail, timed_out = _run_and_capture(argv, cwd, log_path, limit)
    except FileNotFoundError as exc:
        return f'ERROR: không chạy được shell: {exc}'
    except OSError as exc:
        return f'ERROR: không chạy được: {type(exc).__name__}: {exc}'
    finally:
        _discard(script)
    elapsed = time.time() - began
    body = _readable_output(log_path, produced, tail)

    header = [f'exit={code} ({elapsed:.1f}s)']
    if timed_out:
        header.append(
            f'HẾT GIỜ: lệnh chạy quá {int(limit)} giây nên đã bị dừng. Lệnh dài thì chạy nền '
            '(background=true) rồi xem log bằng naota_process.'
        )
    if reset_notice:
        header.append(reset_notice)
    if not one_off:
        cwd_after, notice_after = _session_cwd(sid, roots)
        if notice_after:
            header.append(notice_after)
        elif cwd_after != cwd:
            header.append(f'cwd: {cwd_after}')
    meaning = _EXIT_MEANINGS.get(code)
    if meaning and not timed_out:
        header.append(f'(mã {code}: {meaning})')
    shown = body.rstrip() if body.strip() else '(không có output)'
    return '\n'.join(header) + '\n' + shown


# --------------------------------------------------------------------------------------------
# Background jobs
# --------------------------------------------------------------------------------------------
def _new_job_id() -> str:
    return f'proc_{uuid.uuid4().hex[:12]}'


@dataclass(eq=False)
class BackgroundJob:
    """One background command of one session. `p` is the Popen of its process group."""

    sid: str
    command: str
    cwd: str
    p: subprocess.Popen
    log: Path
    # Handle of the tien_trinh_nen watcher that reports the end to the chat, if any.
    job_id: str = ''
    id: str = field(init=False, default_factory=_new_job_id)
    started: float = field(init=False, default_factory=time.time)
    ended: Optional[float] = field(init=False, default=None)
    rc: Optional[int] = field(init=False, default=None)
    stopped_by_user: bool = field(init=False, default=False)

    def refresh(self) -> None:
        if self.rc is not None:
            return
        code = self.p.poll()
        if code is not None:
            self.rc = code
            self.ended = time.time()

    @property
    def running(self) -> bool:
        self.refresh()
        return self.rc is None


_NEN: Dict[str, BackgroundJob] = {}
_JOBS_LOCK = threading.Lock()


def _jobs_of(sid: Optional[str] = None) -> List[BackgroundJob]:
    with _JOBS_LOCK:
        return [job for job in _NEN.values() if sid is None or job.sid == sid]


def _forget_finished() -> None:
    cutoff = time.time() - FINISHED_JOB_TTL
    with _JOBS_LOCK:
        for key, job in list(_NEN.items()):
            job.refresh()
            if job.rc is not None and (job.ended or 0) < cutoff:
                del _NEN[key]


def _find_job(sid: str, handle: str) -> Optional[BackgroundJob]:
    """The session's job whose id (with or without "proc_") starts with `handle`, if unique."""
    handle = str(handle or '').strip()
    if not handle:
        return None
    matches = [
        job
        for job in _jobs_of(sid)
        if job.id == handle or job.id.startswith(handle) or job.id[5:].startswith(handle)
    ]
    return matches[0] if len(matches) == 1 else None


def _unwatch(job: BackgroundJob) -> None:
    if not job.job_id:
        return
    try:
        import tien_trinh_nen

        tien_trinh_nen.ngung_theo_doi(job.job_id)
    except Exception:
        pass


def _watch_for_end(pid: int, cmd: str, cwd: str, brain_root: str, chat_id: str) -> str:
    if not (POSIX and chat_id):
        return ''
    try:
        import tien_trinh_nen

        return tien_trinh_nen.theo_doi_nhom(pid, cmd[:200], cwd, brain_root, chat_id) or ''
    except Exception:
        return ''


def chay_nen(
    command: str,
    sid: str,
    roots: List[str],
    workdir: str = '',
    brain_root: str = '',
    chat_id: str = '',
) -> str:
    cmd, problem = _screen(command, roots, foreground=False)
    if problem:
        return problem
    _forget_finished()
    live = [job for job in _jobs_of() if job.running]
    live_here = [job for job in live if job.sid == sid]
    if len(live_here) >= NEN_MOI_PHIEN:
        return (
            f'ERROR: phiên này đã có {len(live_here)} tiến trình nền đang chạy (trần '
            f'{NEN_MOI_PHIEN}). Dừng bớt bằng naota_process action=kill.'
        )
    if len(live) >= MACHINE_JOB_CAP:
        return f'ERROR: cả máy đã có {len(live)} tiến trình nền của Naota (trần {MACHINE_JOB_CAP}).'
    cwd = _session_cwd(sid, roots)[0]
    if str(workdir or '').strip():
        resolved, wanted = _resolve_workdir(workdir, cwd, roots)
        if resolved is None:
            return f"ERROR: workdir '{wanted}' không nằm trong thư mục làm việc của phiên."
        cwd = resolved
    # The job is already going to the background: a leading nohup or a trailing & would only split
    # it off a second time. `&` inside the command is left alone.
    runnable = re.sub(r'\s*&\s*$', '', re.sub(r'^\s*nohup\s+', '', cmd))
    argv, _script, error = _build_argv(runnable, sid, cwd, roots[0], save_state=False)
    if error:
        return 'ERROR: ' + error
    folder = thu_muc_phien(sid)
    first_log = folder / f'proc-{uuid.uuid4().hex[:12]}.log'
    try:
        log_handle = open(first_log, 'wb')
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env_sach(),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=POSIX,
            creationflags=_creation_flags(),
        )
        log_handle.close()
    except OSError as exc:
        return f'ERROR: không bật được tiến trình nền: {type(exc).__name__}: {exc}'
    watcher = _watch_for_end(proc.pid, cmd, cwd, brain_root, chat_id)
    job = BackgroundJob(sid, cmd, cwd, proc, first_log, watcher)
    # Rename the log after the job id so the model can also open it by path.
    try:
        named_log = folder / f'{job.id}.log'
        os.replace(first_log, named_log)
        job.log = named_log
    except OSError:
        pass
    with _JOBS_LOCK:
        _NEN[job.id] = job
    time.sleep(0.3)
    job.refresh()
    state = 'đang chạy' if job.rc is None else 'đã thoát ngay'
    if watcher:
        follow_up = 'Xong là Naota tự báo vào khung chat này.'
    else:
        follow_up = (
            'Naota không tự báo khi nó xong; dùng naota_process action=wait hoặc poll để biết.'
        )
    lines = [
        f'Đã bật nền: {job.id} ({state}, pid {proc.pid}). Log: {job.log}',
        f'Xem: naota_process action=log process_id={job.id}. Dừng: action=kill. {follow_up}',
    ]
    if job.rc is not None:
        lines.append(f'exit={job.rc}\n' + _log_tail(job, 40))
    return '\n'.join(lines)


def _log_lines(job: BackgroundJob) -> List[str]:
    """The last ~200 KB of the job's log, cleaned, as lines."""
    try:
        with open(job.log, 'rb') as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - 200_000))
            raw = handle.read()
    except OSError:
        return []
    return _decode_clean(raw).split('\n')


def _log_tail(job: BackgroundJob, count: int) -> str:
    return '\n'.join(_log_lines(job)[-count:]).rstrip() or '(chưa có output)'


def _describe(job: BackgroundJob) -> str:
    job.refresh()
    age = (job.ended or time.time()) - job.started
    if job.rc is None:
        state = 'đang chạy'
    elif job.stopped_by_user:
        state = f'đã dừng (exit={job.rc})'
    else:
        state = f'đã xong (exit={job.rc})'
    return f'{job.id}  {state}  {int(age)}s  {job.command[:120]}'


def _action_log(job: BackgroundJob, offset, limit) -> str:
    lines = _log_lines(job)
    count = max(1, min(_parse_int(limit, DEFAULT_LOG_LINES), 2000))
    start = _parse_int(offset, 0)
    window = lines[start : start + count] if start > 0 else lines[-count:]
    shown = '\n'.join(window).rstrip() or '(chưa có output)'
    return _describe(job) + '\n' + cat_output(shown)


def _action_wait(job: BackgroundJob, timeout) -> str:
    try:
        budget = float(timeout or 60)
    except (TypeError, ValueError):
        budget = 60.0
    budget = min(max(budget, 1.0), MAX_WAIT_SECONDS)
    deadline = time.time() + budget
    while time.time() < deadline and job.running:
        time.sleep(0.25)
    prefix = f'(vẫn chạy sau {int(budget)} giây chờ)\n' if job.running else ''
    return prefix + _describe(job) + '\n' + _log_tail(job, 40)


def _action_kill(job: BackgroundJob) -> str:
    if not job.running:
        return _describe(job) + '\n(đã kết thúc từ trước, không cần dừng)'
    job.stopped_by_user = True
    _unwatch(job)
    _stop_group(job.p)
    try:
        job.p.wait(timeout=5)
    except Exception:
        pass
    job.refresh()
    return 'Đã dừng.\n' + _describe(job) + '\n' + _log_tail(job, 20)


def quan_ly(
    action: str,
    sid: str,
    process_id: str = '',
    offset: int = 0,
    limit: int = 0,
    timeout: float = 0,
) -> str:
    """The naota_process tool: list | poll | log | wait | kill."""
    verb = str(action or 'list').strip().lower()
    _forget_finished()
    if verb == 'list':
        mine = sorted(_jobs_of(sid), key=lambda job: job.started)
        if not mine:
            return '(phiên này chưa có tiến trình nền nào)'
        return '\n'.join(_describe(job) for job in mine)
    job = _find_job(sid, process_id)
    if job is None:
        return (
            f"ERROR: không thấy tiến trình '{process_id}' của phiên này (hoặc tiền tố khớp nhiều "
            'cái). Gọi action=list để xem mã.'
        )
    if verb == 'poll':
        return _describe(job) + '\n' + _log_tail(job, 20)
    if verb == 'log':
        return _action_log(job, offset, limit)
    if verb == 'wait':
        return _action_wait(job, timeout)
    if verb == 'kill':
        return _action_kill(job)
    return 'ERROR: action phải là list, poll, log, wait hoặc kill.'


def don_phien(sid: str) -> None:
    """A Coding session was deleted: stop its background jobs and remove its state folder."""
    for job in _jobs_of(sid):
        if job.running:
            job.stopped_by_user = True
            _unwatch(job)
            _stop_group(job.p)
        with _JOBS_LOCK:
            _NEN.pop(job.id, None)
    try:
        shutil.rmtree(THU_MUC / _safe_sid(sid), ignore_errors=True)
    except Exception:
        pass


def don_neu_ranh(sid: str) -> bool:
    """End of a background turn (aux_engine): clean the session up only if nothing still runs.

    A video render left running in the background must survive and still report its end, so a
    session with a live job is left alone. True when the cleanup happened.
    """
    if any(job.running for job in _jobs_of(sid)):
        return False
    don_phien(sid)
    return True


@atexit.register
def _stop_everything() -> None:
    """Jobs run in their own process group and would outlive Naota, so stop them on exit."""
    for job in _jobs_of():
        try:
            if job.p.poll() is None:
                _stop_group(job.p)
        except Exception:
            pass
