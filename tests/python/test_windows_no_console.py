"""No subprocess call may let Windows pop up a black console window.

    python tests/run.py windows_no_console      (no network, Windows not required)

What users saw: "every now and then, switching tabs flashes a black terminal that closes again".

Why it happens: on Windows Naota is launched by `start-naota.vbs`, so the server process has NO
console. When a console-less process starts a console program (git, curl, node, python, npx...),
Windows hands the child a brand new console window of its own. It flashes up and vanishes with the
child. Nothing breaks, but it steals keyboard focus and looks exactly like a crash, and it only ever
happens on a user's machine, never on Linux CI.

The fix is a single flag, `CREATE_NO_WINDOW`. The hard part is REMEMBERING it: the repo has more
than forty subprocess calls, a new one without the flag brings the flash straight back, and no
Linux test would notice. So this canary scans the source instead.

Both real-world mistakes are covered here:
- the flag left out entirely: Substack's curl, the update flow's `git rev-parse`, the reminder
  script, and every git/pip call in `updater.py` (which runs DETACHED, so it flashed for the whole
  update);
- the right shape read from the wrong place: `getattr(asyncio.subprocess, "CREATE_NO_WINDOW", 0)`
  in the `zalo-image` plugin. `asyncio.subprocess` does NOT export that flag, so the expression is
  always 0 and a call that looks protected is in fact bare.
"""

from _paths import ROOT  # noqa: E402,F401
import re
import sys

_fails = []


def check(name, cond, detail=''):
    note = '  [' + str(detail) + ']' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _fails.append(name)


# Places that open a window ON PURPOSE, each with its reason. Every new entry needs a reason too;
# this is not a place to hide a forgotten flag.
INTENTIONAL_WINDOWS = {
    # A REAL terminal the user types into: MCP sign-in for Claude Code and for Codex. The user
    # clicked for it, and the window is exactly what they need to see.
    ('claude_cli.py', 'mcp_open_auth_terminal'),
    ('claude_cli.py', 'codex_mcp_open_login_terminal'),
    # Restarting Naota after an update: the new process has to outlive the one that started it,
    # so it uses DETACHED_PROCESS rather than CREATE_NO_WINDOW. This is the call that launches
    # updater.py, now in _update_git_checkout() (the git half of _update_core(), the body of
    # POST /update shared with naota_improve). The entry used to say "_trigger" only
    # because a nested function of that name (the Watchtower call) sits just above it and the
    # enclosing-function lookup picked the nested name by mistake.
    ('main.py', '_update_git_checkout'),
    ('updater.py', 'start_server'),
    # The same nohup start, split into its own function so the launchd path can fall back to it
    # (PR 1609).
    ('updater.py', '_start_nohup'),
    # A developer bench, run by hand from a terminal that already exists.
    ('bench_hotpath.py', None),
}

SPAWN_CALL = re.compile(
    r'(?:subprocess\.(?:run|Popen|call|check_output|check_call)'
    r'|asyncio\.create_subprocess_(?:exec|shell))\s*\('
)
FUNCTION_HEADER = re.compile(r'^\s*(?:async\s+)?def\s+(\w+)', re.M)
WRONG_FLAG_SOURCE = re.compile(r"getattr\(\s*asyncio\.subprocess\s*,\s*[\"']CREATE_NO_WINDOW")
LOOKBACK_CHARS = 400


def enclosing_function(source: str, offset: int) -> str:
    """Name of the last `def` above `offset`, or '' at module level."""
    headers = FUNCTION_HEADER.findall(source[:offset])
    return headers[-1] if headers else ''


def call_text(source: str, open_paren: int) -> str:
    """The call from its opening bracket to the matching close (or 400 chars if unbalanced)."""
    depth = 0
    for position in range(open_paren, len(source)):
        char = source[position]
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth == 0:
                return source[open_paren : position + 1]
    return source[open_paren : open_paren + LOOKBACK_CHARS]


def is_allowed(file_name, function_name):
    whole_file = (file_name, None)
    return (file_name, function_name) in INTENTIONAL_WINDOWS or whole_file in INTENTIONAL_WINDOWS


def hides_console(call: str, preceding: str) -> bool:
    # The flag may be in the call itself, or built into kwargs a few lines earlier.
    if 'creationflags' in call or 'kwargs_no_window' in call:
        return True
    return 'creationflags' in preceding and '**kwargs' in call


def unprotected_spawns(source_files):
    found = []
    for path in source_files:
        source = path.read_text(encoding='utf-8')
        for match in SPAWN_CALL.finditer(source):
            call = call_text(source, match.end() - 1)
            function_name = enclosing_function(source, match.start())
            if is_allowed(path.name, function_name):
                continue
            preceding = source[max(0, match.start() - LOOKBACK_CHARS) : match.start()]
            if hides_console(call, preceding):
                continue
            line_number = source[: match.start()].count('\n') + 1
            found.append(f'{path.name}:{line_number} trong {function_name or "<module>"}()')
    return found


def files_reading_flag_from_asyncio(source_files):
    found = []
    for path in source_files:
        if path.name == 'winproc.py':
            continue  # it quotes the wrong spelling in a comment to explain the trap
        if WRONG_FLAG_SOURCE.search(path.read_text(encoding='utf-8')):
            found.append(path.name)
    return found


SOURCE_FILES = sorted(list((ROOT / 'server').glob('*.py')) + list((ROOT / 'system').rglob('*.py')))

missing_flag = unprotected_spawns(SOURCE_FILES)
check(
    'CANARY: every subprocess call suppresses the Windows console window',
    not missing_flag,
    '; '.join(missing_flag),
)

# Take the flag from the RIGHT module. `asyncio.subprocess` lacks it, so a getattr there is always
# 0, and the mistake stays completely silent on Linux and in CI.
wrong_module = files_reading_flag_from_asyncio(SOURCE_FILES)
check(
    'CANARY: CREATE_NO_WINDOW is never read from asyncio.subprocess (always 0 there)',
    not wrong_module,
    wrong_module,
)

# The shared helper must exist and give 0 off Windows, so callers can pass it unconditionally.
sys.path.insert(0, str(ROOT / 'server'))
import winproc  # noqa: E402

import os
import subprocess

on_windows = os.name == 'nt'
expected_flags = subprocess.CREATE_NO_WINDOW if on_windows else 0
expected_kwargs = {'creationflags': expected_flags} if on_windows else {}
check(
    "winproc.no_window() matches the platform's actual console flag",
    winproc.no_window() == expected_flags,
)
check(
    'winproc.kwargs_no_window() matches the platform', winproc.kwargs_no_window() == expected_kwargs
)

print()
if _fails:
    print(f'{len(_fails)} check(s) FAILED: ' + ', '.join(_fails))
    sys.exit(1)
print('All windows_no_console checks passed.')
