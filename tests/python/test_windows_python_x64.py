"""Windows Setup has to build Naota on 64-bit x86 Python, never on 32-bit or ARM64.

    python tests/run.py windows_python_x64      (no network, no Windows needed)

Naota-Setup.exe halted at "Step 4 of 5: installing Python libraries" with "Failed building wheel
for cryptography". cryptography now publishes Windows wheels for x64 only (32-bit stopped at
48.0.1, ARM64 at 46.0.3). install.ps1 took ANY Python 3.10+, so on a PC with a 32-bit Python (or
an ARM64 build on Windows on ARM) pip fetched the newest cryptography as source, which needs Rust
and OpenSSL, and Setup failed at that step every time, since it kept reusing the broken .venv.

What is locked here:
  1. install.ps1's probe accepts only win-amd64 with the GIL, on Python 3.10+
  2. a Python of the wrong build is named in a warning, and winget installs Python 3.12 x64
  3. a .venv made by an unusable Python is rebuilt instead of reused
  4. every Windows install of requirements.txt (install.ps1, setup.bat, the updater) prefers wheels
"""

import io
import re
import sysconfig
from contextlib import redirect_stdout
from unittest import mock

from _paths import ROOT, SERVER  # noqa: E402,F401

_fails = []

EM_DASH = '\u2014'
EN_DASH = '\u2013'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


INSTALL_PS1 = (ROOT / 'install.ps1').read_text(encoding='utf-8')
SETUP_BAT = (ROOT / 'setup.bat').read_text(encoding='utf-8')
UPDATER = (SERVER / 'updater.py').read_text(encoding='utf-8')

# ---- 1. Run the probe itself against simulated interpreters ----
probe_match = re.search(r'^\$PyProbe = "(.+)"\s*$', INSTALL_PS1, re.M)
check('install.ps1 defines one $PyProbe', bool(probe_match))
PROBE = probe_match.group(1) if probe_match else 'raise SystemExit(1)'
check('Test-Py runs that probe', '& $exe @pre -c $PyProbe' in INSTALL_PS1)


def probe_accepts(platform, version=(3, 12), gil_disabled=0):
    """Execute the probe as if on `platform`/`version`; True when it exits with code 0."""
    real_config_var = sysconfig.get_config_var

    def patched_config_var(name):
        if name == 'Py_GIL_DISABLED':
            return gil_disabled
        return real_config_var(name)

    fake_version = (*version, 0, 'final', 0)
    with (
        mock.patch('sysconfig.get_platform', return_value=platform),
        mock.patch('sysconfig.get_config_var', side_effect=patched_config_var),
        mock.patch('sys.version_info', fake_version),
    ):
        try:
            with redirect_stdout(io.StringIO()):
                exec(PROBE, {})
        except SystemExit as exit_signal:
            return exit_signal.code == 0
    return False


PROBE_CASES = [
    # (label, accepted?, platform, keyword overrides)
    ('64-bit x86 Python 3.12 is accepted', True, 'win-amd64', {}),
    ('64-bit x86 Python 3.15 is accepted', True, 'win-amd64', {'version': (3, 15)}),
    ('32-bit Python is refused (no cryptography wheel)', False, 'win32', {}),
    ('ARM64 Python is refused (no cryptography wheel)', False, 'win-arm64', {}),
    ('free-threaded Python is refused', False, 'win-amd64', {'gil_disabled': 1}),
    ('Python 3.9 is refused', False, 'win-amd64', {'version': (3, 9)}),
]
for label, should_accept, platform, overrides in PROBE_CASES:
    accepted = probe_accepts(platform, **overrides)
    check(label, accepted if should_accept else not accepted)

# ---- 2. Wrong build: warn about it, then install the right one ----
check(
    'a Python of the wrong build is remembered for the warning',
    '$script:PyWrongArch' in INSTALL_PS1
    and 'Warn "Python dang co tren may la ban $($script:PyWrongArch)' in INSTALL_PS1,
)
check(
    'winget installs Python 3.12 for x64',
    'Winget-Install "Python.Python.3.12" "--scope user --architecture x64"' in INSTALL_PS1,
)
check('the python.org fallback is the amd64 installer', 'python-3.12.10-amd64.exe' in INSTALL_PS1)

# ---- 3. Rebuild a .venv that came from an unusable Python ----
venv_step = INSTALL_PS1[INSTALL_PS1.index('Step 2 "Cai thu vien Python (venv)"') :]
remove_at = venv_step.index('Remove-Item -Recurse -Force ".venv"')
create_at = venv_step.index('-m venv .venv')
check('an old .venv is probed with the same Test-Py', '(Test-Py $oldVpy @())' in venv_step)
check('the broken .venv is removed BEFORE a new one is created', remove_at < create_at)

# ---- 4. Every Windows install of requirements.txt prefers wheels ----
PREFER_BINARY_LINES = [
    (
        'install.ps1 installs requirements with --prefer-binary',
        '-m pip install -r requirements.txt --prefer-binary',
        INSTALL_PS1,
    ),
    (
        'setup.bat installs requirements with --prefer-binary',
        'pip install -r requirements.txt -q --prefer-binary',
        SETUP_BAT,
    ),
    (
        'the updater installs requirements with --prefer-binary',
        '"requirements.txt", "-q", "--prefer-binary"]',
        UPDATER,
    ),
]
for label, expected_line, source in PREFER_BINARY_LINES:
    check(label, expected_line in source)

for file_name, text in (('install.ps1', INSTALL_PS1), ('setup.bat', SETUP_BAT)):
    check(f'{file_name} has no em or en dash', EM_DASH not in text and EN_DASH not in text)

if _fails:
    raise SystemExit(f'\nFAIL - test_windows_python_x64: {len(_fails)}: {_fails}')
print('\nOK - test_windows_python_x64: all pass')
