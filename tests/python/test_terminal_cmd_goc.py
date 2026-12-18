"""The Code tab terminal opens in HOME (like the machine's own command prompt) with a PATH good
enough for `agy` to run.

    python tests/run.py terminal_cmd_goc     (NO network)

Report from 16/08: on many machines Antigravity was installed but "không đăng nhập được trên
Naota, đăng nhập trong cmd của Naota cũng rất khó". Three problems stacked up:
1. The Code tab shell started at the BRAIN ROOT. agy treats the current folder as its project,
   so signing in from there misbehaved and also dropped config files into the vault. The owner's
   decision: start in HOME, like the machine's own prompt.
2. The server PATH (systemd, Docker) is trimmed and lacks ~/.local/bin, exactly where the
   installer puts `agy`. Typing `agy` in Naota's terminal said "command not found", which looked
   like a broken install.
3. Signing in over SSH as ANOTHER user (root, say) leaves Naota, which runs as its own user,
   seeing nothing. The instructions have to say so plainly and point to Naota's own Code page.
"""

from _paths import SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def server_source(file_name):
    return (SERVER / file_name).read_text(encoding='utf-8')


import main  # noqa: E402
import terminal  # noqa: E402

# Part 1: the default working folder is HOME, no longer the brain root.
saved_cwd = os.environ.pop('NAOTA_TERMINAL_CWD', None)
try:
    check(
        "CANARY: the terminal starts in the HOME of Naota's user (the machine's own prompt)",
        main._terminal_cwd('brain') == str(Path.home()),
    )
    with tempfile.TemporaryDirectory() as override_dir:
        os.environ['NAOTA_TERMINAL_CWD'] = override_dir
        check(
            'NAOTA_TERMINAL_CWD still overrides it (whoever wants the brain sets it)',
            main._terminal_cwd('brain') == override_dir,
        )
finally:
    os.environ.pop('NAOTA_TERMINAL_CWD', None)
    if saved_cwd is not None:
        os.environ['NAOTA_TERMINAL_CWD'] = saved_cwd

# Part 2: the shell PATH gets ~/.local/bin added.
local_bin = str(Path.home() / '.local' / 'bin')
# The folder has to exist before it is added, so make sure it does.
Path(local_bin).mkdir(parents=True, exist_ok=True)


def path_entries():
    return terminal._env().get('PATH', '').split(os.pathsep)


first_entries = path_entries()
check(
    'CANARY: ~/.local/bin is on the terminal PATH (typing `agy` finds it)',
    local_bin in first_entries,
)
check('an entry already there is not added twice', first_entries.count(local_bin) == 1)
check('calling it again does not grow PATH', path_entries().count(local_bin) == 1)

# Part 3: NAOTA_BRAIN reaches the shell environment.
check(
    '_env accepts extra variables (NAOTA_BRAIN and the like)',
    terminal._env({'NAOTA_BRAIN': '/duong/brain'}).get('NAOTA_BRAIN') == '/duong/brain',
)
check(
    'the terminal socket hands NAOTA_BRAIN to the shell (cd "$NAOTA_BRAIN" goes to the brain)',
    '"NAOTA_BRAIN": str(_brain_root(brain))' in server_source('main.py'),
)
terminal_source = server_source('terminal.py')
check(
    'Phien takes extra_env and merges it when the shell starts',
    'extra_env' in terminal_source and '_env(self.extra_env)' in terminal_source,
)

# Part 4: the agy instructions say plainly that it must be the RIGHT user.
import antigravity_cli  # noqa: E402

login_note = antigravity_cli.login_huong_dan()['ghi_chu']
check('the instructions point to the Code page INSIDE Naota', 'NGAY TRONG Naota' in login_note)
check(
    'they warn that signing in as another user (root) is invisible to Naota', 'root' in login_note
)
check(
    'auth_status before sign-in names the same right-user problem',
    'ĐÚNG user đang chạy Naota' in server_source('antigravity_cli.py'),
)

if failures:
    print(f'\nFAIL {len(failures)} muc: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_terminal_cmd_goc: tat ca pass')
