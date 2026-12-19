"""install.sh must create the admin account during installation.

    python tests/run.py install_admin      (no network; needs bash and python3)

Why it matters: a Naota exposed to the internet with no admin yet lets whoever opens
the link first become the admin. A SETUP CODE printed in the server log used to
cover that gap; it is gone now (first sign-in only needs a name and a password, and
2FA protects the account after that). So creating the admin from `.env` at boot is
now the MAIN path: the person running `install.sh` is already on the server, one
question is enough, and the server comes up with an admin in place, leaving no
window for a stranger.

This file guards the two things a shell edit breaks most easily: whether the
self-generating block actually runs, and whether the `.env` it writes reads back
intact (a typed password may hold quotes, pipes, backslashes and other characters
that break the usual way of writing a sed command).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


@contextmanager
def scratch_dir(prefix):
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


INSTALL_SH = ROOT / 'install.sh'
SCRIPT = INSTALL_SH.read_text(encoding='utf-8')

# ---- 1. Syntax, and the promises the block makes ----
check(
    'install.sh còn chạy được (bash -n)',
    subprocess.run(['bash', '-n', str(INSTALL_SH)]).returncode == 0,
)
check('có khối đặt sẵn tài khoản quản trị', 'NAOTA_ADMIN_PASSWORD' in SCRIPT)
check(
    'KHÔNG dùng sed để ghi mật khẩu vào .env (mật khẩu chứa | & \\ " \' là vỡ)',
    not re.search(r'sed .*NAOTA_ADMIN_PASSWORD', SCRIPT),
)
check(
    'chạy không có bàn phím vẫn tự sinh, không bỏ trống',
    'ADMIN_PW="$(_gen_pw)"; ADMIN_PW_SINH="$ADMIN_PW"' in SCRIPT,
)
check(
    'mật khẩu tự sinh chỉ in ra MỘT lần, ở cuối màn hình cài',
    SCRIPT.count('$ADMIN_PW_SINH') == 1 and 'ADMIN_PW_SINH:-' in SCRIPT,
)
check('tối thiểu 8 ký tự, khớp với rào của server', '-lt 8' in SCRIPT)
check(
    'đã có sẵn trong .env thì GIỮ NGUYÊN, không ghi đè', '_env_has NAOTA_ADMIN_PASSWORD' in SCRIPT
)
check('.env bị siết quyền sau khi ghi mật khẩu vào', 'chmod 600 .env' in SCRIPT)

# With the setup code gone (account protection now rests on 2FA), creating the
# admin from .env at boot is what closes the "fresh public server, no admin yet"
# gap. Pin that the server still does it.
config_source = (SERVER / 'config.py').read_text(encoding='utf-8')
check(
    'CANARY: server vẫn tự tạo admin từ NAOTA_ADMIN_PASSWORD lúc khởi động',
    'def provision_admin_from_env' in config_source,
)

# ---- 2. Run that block for real in a temp folder ----
SHELL_HELPERS = 'log(){ echo "-> $*"; }\nok(){ echo "OK $*"; }\nwarn(){ echo "!! $*"; }\n'


def run_admin_block(initial_env, times=1):
    """Run section 7b alone with no tty (so it takes the generate branch).

    Returns the .env content afterwards and everything the runs printed."""
    block = SCRIPT[SCRIPT.index('# --- 7b.') : SCRIPT.index('# --- 8.')]
    with scratch_dir('naota-install-') as folder:
        (folder / '.env').write_text(initial_env, encoding='utf-8')
        (folder / 'blok.sh').write_text(
            SHELL_HELPERS + 'set -euo pipefail\n' + block, encoding='utf-8'
        )
        printed = []
        for _ in range(times):
            result = subprocess.run(
                ['bash', 'blok.sh'],
                cwd=folder,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
            printed.append(result.stdout + result.stderr)
        return (folder / '.env').read_text(encoding='utf-8'), ''.join(printed)


def env_value(env_text, key):
    """Read one key the way the server does, through python-dotenv."""
    from dotenv import dotenv_values

    with scratch_dir('naota-dotenv-') as folder:
        env_file = folder / '.env'
        env_file.write_text(env_text, encoding='utf-8')
        return dotenv_values(str(env_file)).get(key)


example_env = (ROOT / 'env.example').read_text(encoding='utf-8')
first_env, _first_output = run_admin_block(example_env)
generated = env_value(first_env, 'NAOTA_ADMIN_PASSWORD')
check('chạy không tty -> có sinh mật khẩu', bool(generated))
check('mật khẩu sinh ra đủ dài', len(generated or '') >= 16)
check(
    'mật khẩu sinh ra chỉ gồm chữ và số (an toàn cho .env của Docker Compose)',
    bool(generated) and generated.isalnum(),
)
check('tên đăng nhập mặc định là admin', env_value(first_env, 'NAOTA_ADMIN_USER') == 'admin')

# An existing `.env` that already has these two variables commented out (an old
# user file, or one copied from docs) must not make the script think they are set.
# Writing the value onto that commented line is wrong too: it would still sit after
# a #, the server would see nothing, and the user would be back reading logs. The
# input is built here rather than taken from env.example, because the example no
# longer has comment lines (see test_env_example_may_doc_duoc) and relying on it
# would pass for the wrong reason.
PLACEHOLDER = 'doi-mat-khau-manh-o-day'
commented_env = f'# NAOTA_ADMIN_USER=admin\n# NAOTA_ADMIN_PASSWORD={PLACEHOLDER}\n'
env_after_comments, _ = run_admin_block(commented_env)
password_after_comments = env_value(env_after_comments, 'NAOTA_ADMIN_PASSWORD')
check(
    '.env có dòng comment sẵn -> vẫn sinh mật khẩu THẬT (không tưởng là đã đặt)',
    bool(password_after_comments) and password_after_comments != PLACEHOLDER,
)
check(
    'và KHÔNG ghi đè lên chính dòng comment đó',
    f'# NAOTA_ADMIN_PASSWORD={PLACEHOLDER}' in env_after_comments,
)

# Re-running the installer is common and must leave the current password alone.
second_env, second_output = run_admin_block(first_env)
check(
    'chạy lần hai KHÔNG đổi mật khẩu đang dùng',
    env_value(second_env, 'NAOTA_ADMIN_PASSWORD') == generated,
)
check('và nói rõ là giữ nguyên', 'keeping it' in second_output)

# An empty .env (the user deleted its content) still has to work.
empty_start_env, _ = run_admin_block('')
check(
    'file .env rỗng vẫn đặt được tài khoản',
    bool(env_value(empty_start_env, 'NAOTA_ADMIN_PASSWORD')),
)

# ---- 3. Writing a hostile password into .env ----
# Exactly the characters that kill a sed command: double quote, backslash, pipe, & and #.
HOSTILE_PASSWORD = 'a"b\\c|d&e$f\'g #h i'
env_set_function = SCRIPT[SCRIPT.index('_env_set() {') : SCRIPT.index('_env_has()')]
with scratch_dir('naota-hiem-') as folder:
    (folder / '.env').write_text('X=1\n', encoding='utf-8')
    (folder / 'f.sh').write_text(
        'set -euo pipefail\n' + env_set_function + '\n_env_set NAOTA_ADMIN_PASSWORD "$1"\n',
        encoding='utf-8',
    )
    subprocess.run(['bash', 'f.sh', HOSTILE_PASSWORD], cwd=folder, check=True, capture_output=True)
    written_env = (folder / '.env').read_text(encoding='utf-8')
    check(
        'mật khẩu hiểm ghi rồi đọc lại NGUYÊN VẸN',
        env_value(written_env, 'NAOTA_ADMIN_PASSWORD') == HOSTILE_PASSWORD,
    )
    check('và không nuốt mất dòng cũ trong .env', 'X=1' in written_env)

print()
if failed_checks:
    print(f'{len(failed_checks)} test HỎNG: ' + ', '.join(failed_checks))
    sys.exit(1)
print('Tất cả test install_admin đã qua.')
