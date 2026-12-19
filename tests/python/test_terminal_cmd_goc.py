"""The Code tab terminal opens in HOME (like the machine's own command prompt) with a PATH good
enough for `agy` to run.

Run with `python tests/run.py terminal_cmd_goc` (no network needed).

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
import contextlib
import os
import sys
import tempfile
from pathlib import Path

# Console output may not be UTF-8 on Windows; the check names carry Vietnamese text.
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def server_source(file_name):
    return (SERVER / file_name).read_text(encoding='utf-8')


@contextlib.contextmanager
def without_cwd_override():
    """Run with NAOTA_TERMINAL_CWD unset, then put back whatever the caller had."""
    kept = os.environ.pop('NAOTA_TERMINAL_CWD', None)
    try:
        yield
    finally:
        os.environ.pop('NAOTA_TERMINAL_CWD', None)
        if kept is not None:
            os.environ['NAOTA_TERMINAL_CWD'] = kept


import main  # noqa: E402
import terminal  # noqa: E402


def starting_folder_cases():
    """Part 1: the shell starts in HOME now, not at the brain root."""
    with without_cwd_override():
        check(
            "CANARY: the terminal starts in the HOME of Naota's user (the machine's own prompt)",
            main._terminal_cwd('brain') == str(Path.home()),
        )
        with tempfile.TemporaryDirectory() as chosen:
            os.environ['NAOTA_TERMINAL_CWD'] = chosen
            check(
                'NAOTA_TERMINAL_CWD still overrides it (whoever wants the brain sets it)',
                main._terminal_cwd('brain') == chosen,
            )


def path_cases():
    """Part 2: ~/.local/bin joins the shell PATH, once."""
    local_bin = str(Path.home() / '.local' / 'bin')
    # Only an existing folder is added, so create it first.
    Path(local_bin).mkdir(parents=True, exist_ok=True)

    def shell_path():
        return terminal._env().get('PATH', '').split(os.pathsep)

    entries = shell_path()
    check(
        'CANARY: ~/.local/bin is on the terminal PATH (typing `agy` finds it)',
        local_bin in entries,
    )
    check('an entry already there is not added twice', entries.count(local_bin) == 1)
    check('calling it again does not grow PATH', shell_path().count(local_bin) == 1)


def brain_variable_cases():
    """Part 3: NAOTA_BRAIN is passed into the shell environment."""
    extra = terminal._env({'NAOTA_BRAIN': '/duong/brain'})
    check(
        '_env accepts extra variables (NAOTA_BRAIN and the like)',
        extra.get('NAOTA_BRAIN') == '/duong/brain',
    )
    check(
        'the terminal socket hands NAOTA_BRAIN to the shell (cd "$NAOTA_BRAIN" goes to the brain)',
        '"NAOTA_BRAIN": str(_brain_root(brain))' in server_source('main.py'),
    )
    session_code = server_source('terminal.py')
    check(
        'Phien takes extra_env and merges it when the shell starts',
        'extra_env' in session_code and '_env(self.extra_env)' in session_code,
    )


def right_user_cases():
    """Part 4: the agy sign-in text says plainly it has to be the RIGHT user."""
    import antigravity_cli

    note = antigravity_cli.login_huong_dan()['ghi_chu']
    check('the instructions point to the Code page INSIDE Naota', 'NGAY TRONG Naota' in note)
    check('they warn that signing in as another user (root) is invisible to Naota', 'root' in note)
    check(
        'auth_status before sign-in names the same right-user problem',
        'ĐÚNG user đang chạy Naota' in server_source('antigravity_cli.py'),
    )


starting_folder_cases()
path_cases()
brain_variable_cases()
right_user_cases()

if failures:
    print(f'\nFAIL {len(failures)} muc: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_terminal_cmd_goc: tat ca pass')
