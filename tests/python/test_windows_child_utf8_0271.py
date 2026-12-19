"""On Windows, the processes Naota starts write UTF-8.

    python tests/python/test_windows_child_utf8_0271.py

Reported by a Team member on Windows: a Python one-liner printing Vietnamese sheet names crashed
with UnicodeEncodeError (cp1252). Every engine CLI inherits the server's environment, so on Windows
config puts PYTHONUTF8 and PYTHONIOENCODING into it when imported, without overriding values the
user already chose.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import subprocess
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-utf8-'))

import config  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


windows_env = config.child_utf8_env({}, os_name='nt')
check(
    'on Windows children get UTF-8 mode and a UTF-8 IO encoding',
    windows_env.get('PYTHONUTF8') == '1' and windows_env.get('PYTHONIOENCODING') == 'utf-8',
    windows_env,
)
user_choice = {'PYTHONUTF8': '0', 'PYTHONIOENCODING': 'cp1258'}
kept_env = config.child_utf8_env(dict(user_choice), os_name='nt')
check('on Windows a value the user set stays as it was', kept_env == user_choice, kept_env)
check('on other systems nothing is added', config.child_utf8_env({}, os_name='posix') == {})
config_source = (SERVER / 'config.py').read_text(encoding='utf-8')
check(
    'it runs at import time and again from apply_tool_env',
    '\nchild_utf8_env()\n' in config_source and '    child_utf8_env()\n' in config_source,
)

# The effect itself: a child Python printing Vietnamese into a pipe under a cp1252 encoding.
VIETNAMESE = 'Tổng hợp - Chi tiết - Đánh giá'
printer = [sys.executable, '-c', f"print('{VIETNAMESE}')"]
clean_env = {name: value for name, value in os.environ.items() if not name.startswith('PYTHON')}
as_cp1252 = subprocess.run(
    printer, capture_output=True, env=dict(clean_env, PYTHONIOENCODING='cp1252')
)
with_fix = subprocess.run(
    printer,
    capture_output=True,
    env=config.child_utf8_env(dict(clean_env, PYTHONIOENCODING=''), os_name='nt'),
)
check(
    'printing Vietnamese under cp1252 really fails (the reported crash)',
    as_cp1252.returncode != 0 and b'UnicodeEncodeError' in as_cp1252.stderr,
    as_cp1252.stderr[-200:],
)
check(
    'with the child environment the same print works in UTF-8',
    with_fix.returncode == 0 and with_fix.stdout.decode('utf-8').strip() == VIETNAMESE,
    with_fix.stderr[-200:],
)

print()
if failures:
    print(f'FAIL - {len(failures)} check(s)')
    raise SystemExit(1)
print('OK - test_windows_child_utf8_0271: all pass')
