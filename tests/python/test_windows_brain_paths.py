"""agy and grok are found where their official Windows installers actually place them.

    python tests/run.py windows_brain_paths

Caught by the desktop installer smoke test on a clean windows-latest runner. The Antigravity
installer drops %LOCALAPPDATA%\\agy\\bin\\agy.exe, the Grok installer drops
%USERPROFILE%\\.grok\\bin\\grok.exe, and each one only adds its folder to the USER PATH in the
registry. A Naota launched straight after installing (the wizard's "Open now", or from an Explorer
that was already running) still carries the old PATH, and its finders checked neither folder, so
the Models page reported two installed brains as "not installed".

This test recreates exactly those two files under a temporary home, blanks PATH, and asks the
server's own finders.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

_fails = []


def check(name, cond, extra=''):
    note = '  [' + str(extra) + ']' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _fails.append(name)


def fake_windows_home(base: Path):
    """Lay out the two installer outputs under `base` and point the environment at them."""
    home = base / 'home'
    local_appdata = home / 'AppData' / 'Local'
    agy_exe = local_appdata / 'agy' / 'bin' / 'agy.exe'
    grok_exe = home / '.grok' / 'bin' / 'grok.exe'
    for executable in (agy_exe, grok_exe):
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_bytes(b'MZ')

    state_dir = base / 'state'
    os.environ.update(
        {
            'USERPROFILE': str(home),
            'HOME': str(home),
            'LOCALAPPDATA': str(local_appdata),
            'PATH': str(base / 'empty'),  # a folder that does not even exist
            'NAOTA_STATE_DIR': str(state_dir),
        }
    )
    # Explicit overrides would short-circuit the search we want to exercise.
    for override in ('NAOTA_AGY_BIN', 'NAOTA_GROK_BIN', 'APPDATA'):
        os.environ.pop(override, None)
    state_dir.mkdir()
    return agy_exe, grok_exe


agy_exe, grok_exe = fake_windows_home(Path(tempfile.mkdtemp()))

import claude_cli  # noqa: E402
from antigravity_cli import find_antigravity_cli  # noqa: E402
from grok_cli import find_grok_cli  # noqa: E402

found_agy = find_antigravity_cli()
check(
    'finds agy.exe in %LOCALAPPDATA%\\agy\\bin with that folder off PATH',
    found_agy == str(agy_exe),
    found_agy,
)
found_grok = find_grok_cli()
check(
    'finds grok.exe in %USERPROFILE%\\.grok\\bin with that folder off PATH',
    found_grok == str(grok_exe),
    found_grok,
)
shared_search_dirs = claude_cli._THU_MUC_BIN_WINDOWS
check(
    'both folders are in the shared Windows search list (every finder uses it)',
    r'%LOCALAPPDATA%\agy\bin' in shared_search_dirs
    and r'%USERPROFILE%\.grok\bin' in shared_search_dirs,
)
install_script = (ROOT / 'install.ps1').read_text(encoding='utf-8')
check(
    'install.ps1 summary looks in the same two folders',
    '"agy\\bin"' in install_script and '".grok\\bin"' in install_script,
)

print()
if _fails:
    print(f'{len(_fails)} FAILED: ' + ', '.join(_fails))
    sys.exit(1)
print('All windows_brain_paths checks passed.')
