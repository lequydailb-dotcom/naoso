"""Windows Setup must build Naota on a 64-bit x86 Python, never a 32-bit or ARM64 one.

    python tests/run.py windows_python_x64      (offline, runs on any OS)

The bug: Naota-Setup.exe stopped at "Step 4 of 5: installing Python libraries" with "Failed
building wheel for cryptography". cryptography ships Windows wheels for x64 only now (the last
32-bit wheel was 48.0.1, the last ARM64 one 46.0.3). install.ps1 used to take any Python 3.10+, so
a 32-bit Python, or an ARM64 build on Windows on ARM, made pip pull the newest cryptography as
source. That needs Rust and OpenSSL, and since Setup reused the broken .venv, every retry failed
at the same step.

This file pins down four things:
  1. the install.ps1 probe only passes win-amd64 with the GIL on, Python 3.10 or newer
  2. a wrongly built Python is named in a warning, and winget fetches Python 3.12 x64
  3. a .venv built by an unusable Python is thrown away and rebuilt
  4. each Windows install of requirements.txt (install.ps1, setup.bat, updater) prefers wheels
"""

import io
import re
import sysconfig
from contextlib import redirect_stdout
from unittest import mock

from _paths import ROOT, SERVER  # noqa: E402,F401

failed_labels = []
BANNED_DASHES = ('\u2014', '\u2013')  # em dash, en dash


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


installer = (ROOT / 'install.ps1').read_text(encoding='utf-8')
setup_batch = (ROOT / 'setup.bat').read_text(encoding='utf-8')
updater_source = (SERVER / 'updater.py').read_text(encoding='utf-8')

# Part 1: execute the real probe line against pretend interpreters.
probe_line = re.search(r'^\$PyProbe = "(.+)"\s*$', installer, re.M)
expect('install.ps1 has a single $PyProbe line', bool(probe_line))
probe_code = probe_line.group(1) if probe_line else 'raise SystemExit(1)'
expect('Test-Py executes that probe', '& $exe @pre -c $PyProbe' in installer)


def probe_passes(platform, version=(3, 12), gil_disabled=0):
    """Run the probe pretending to be `platform` at `version`; True when it exits with 0."""
    original_lookup = sysconfig.get_config_var

    def lookup(name):
        return gil_disabled if name == 'Py_GIL_DISABLED' else original_lookup(name)

    pretend_version = (*version, 0, 'final', 0)
    with (
        mock.patch('sysconfig.get_platform', return_value=platform),
        mock.patch('sysconfig.get_config_var', side_effect=lookup),
        mock.patch('sys.version_info', pretend_version),
    ):
        try:
            with redirect_stdout(io.StringIO()):
                exec(probe_code, {})
        except SystemExit as stop:
            return stop.code == 0
    return False


# label, whether the probe should pass, platform tag, extra probe_passes arguments
interpreters = (
    ('Python 3.12 on 64-bit x86 passes', True, 'win-amd64', {}),
    ('Python 3.15 on 64-bit x86 passes', True, 'win-amd64', {'version': (3, 15)}),
    ('a 32-bit Python is turned away (cryptography has no wheel)', False, 'win32', {}),
    ('an ARM64 Python is turned away (cryptography has no wheel)', False, 'win-arm64', {}),
    ('a free-threaded build is turned away', False, 'win-amd64', {'gil_disabled': 1}),
    ('Python 3.9 is turned away', False, 'win-amd64', {'version': (3, 9)}),
)
for label, should_pass, platform, extra in interpreters:
    expect(label, probe_passes(platform, **extra) == should_pass)

# Part 2: a wrongly built Python gets a warning and the right build is installed.
expect(
    'the wrongly built Python is kept for the warning text',
    '$script:PyWrongArch' in installer
    and 'Warn "Python dang co tren may la ban $($script:PyWrongArch)' in installer,
)
expect(
    'winget is asked for Python 3.12, x64',
    'Winget-Install "Python.Python.3.12" "--scope user --architecture x64"' in installer,
)
expect(
    'the python.org fallback downloads the amd64 installer', 'python-3.12.10-amd64.exe' in installer
)

# Part 3: an existing .venv from an unusable Python is rebuilt.
venv_section = installer[installer.index('Step 2 "Cai thu vien Python (venv)"') :]
expect('the old .venv goes through the same Test-Py probe', '(Test-Py $oldVpy @())' in venv_section)
expect(
    'the broken .venv is deleted BEFORE the new one is made',
    venv_section.index('Remove-Item -Recurse -Force ".venv"') < venv_section.index('-m venv .venv'),
)

# Part 4: every Windows install of requirements.txt asks for wheels first.
expect(
    'install.ps1 passes --prefer-binary for requirements',
    '-m pip install -r requirements.txt --prefer-binary' in installer,
)
expect(
    'setup.bat passes --prefer-binary for requirements',
    'pip install -r requirements.txt -q --prefer-binary' in setup_batch,
)
expect(
    'the updater passes --prefer-binary for requirements',
    "'requirements.txt', '-q', '--prefer-binary')" in updater_source,
)

for name, text in (('install.ps1', installer), ('setup.bat', setup_batch)):
    expect(f'{name} is free of em and en dashes', not any(dash in text for dash in BANNED_DASHES))

if failed_labels:
    raise SystemExit(f'\nFAIL - test_windows_python_x64: {len(failed_labels)}: {failed_labels}')
print('\nOK - test_windows_python_x64: all pass')
