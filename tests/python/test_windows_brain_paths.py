"""The agy and grok finders look in the folders the official Windows installers really use.

    python tests/run.py windows_brain_paths

Found by the desktop installer smoke run on a fresh windows-latest machine. Antigravity installs
to %LOCALAPPDATA%\\agy\\bin\\agy.exe and Grok to %USERPROFILE%\\.grok\\bin\\grok.exe; both only
append their folder to the USER PATH in the registry. A Naota started right after setup (the
"Open now" button, or an Explorer window opened earlier) still has the stale PATH, and since the
finders never checked those folders, the Models page showed both brains as missing.

Here both files are placed under a throwaway home, PATH points nowhere, and the server's own
finders are asked to locate them.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

failed_labels = []


def expect(label, passed, shown=''):
    suffix = f'  [{shown}]' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


def stage_installed_brains(root: Path):
    """Create the two installed executables under `root` and aim the environment at them."""
    profile = root / 'home'
    local_data = profile / 'AppData' / 'Local'
    antigravity = local_data / 'agy' / 'bin' / 'agy.exe'
    grok = profile / '.grok' / 'bin' / 'grok.exe'
    for exe in (antigravity, grok):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b'MZ')

    state = root / 'state'
    state.mkdir()
    os.environ['USERPROFILE'] = str(profile)
    os.environ['HOME'] = str(profile)
    os.environ['LOCALAPPDATA'] = str(local_data)
    os.environ['PATH'] = str(root / 'empty')  # this folder is never created
    os.environ['NAOTA_STATE_DIR'] = str(state)
    # Pinned binaries or APPDATA would let the finders skip the folder search under test.
    for name in ('NAOTA_AGY_BIN', 'NAOTA_GROK_BIN', 'APPDATA'):
        os.environ.pop(name, None)
    return antigravity, grok


expected_agy, expected_grok = stage_installed_brains(Path(tempfile.mkdtemp()))

import claude_cli  # noqa: E402
from antigravity_cli import find_antigravity_cli  # noqa: E402
from grok_cli import find_grok_cli  # noqa: E402

located = find_antigravity_cli()
expect(
    'agy.exe is located under %LOCALAPPDATA%\\agy\\bin although PATH lacks it',
    located == str(expected_agy),
    located,
)
located = find_grok_cli()
expect(
    'grok.exe is located under %USERPROFILE%\\.grok\\bin although PATH lacks it',
    located == str(expected_grok),
    located,
)
windows_dirs = claude_cli._THU_MUC_BIN_WINDOWS
expect(
    'the common Windows folder list, used by every finder, holds both folders',
    r'%LOCALAPPDATA%\agy\bin' in windows_dirs and r'%USERPROFILE%\.grok\bin' in windows_dirs,
)
installer = (ROOT / 'install.ps1').read_text(encoding='utf-8')
expect(
    'the install.ps1 summary checks those same two folders',
    '"agy\\bin"' in installer and '".grok\\bin"' in installer,
)

print()
if failed_labels:
    print(f'{len(failed_labels)} FAILED: ' + ', '.join(failed_labels))
    sys.exit(1)
print('All windows_brain_paths checks passed.')
