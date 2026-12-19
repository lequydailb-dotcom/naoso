"""First-run setup asks only for a NAME and a PASSWORD; the SETUP CODE is gone.

Run with `python tests/python/test_ma_thiet_lap.py`.

A public install (VPS or Docker) with no admin yet used to have /auth/setup demand a code that
was printed only in the server log. With 2FA in place the code was dropped, and the welcome
screen now asks for a name and a password only. Installs made with install.sh already have an
admin from .env and never see this screen.

The endpoint is called for real in public mode to pin down that:
  1. an admin can be created from a name and a password, with no code sent;
  2. the remaining guards hold: at least 8 characters, and an existing admin cannot be
     overwritten;
  3. an old client that still sends `setup_token` keeps working;
  4. no trace of the code is left: no input box, nothing in the log, the old code file removed.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import json
import os
import tempfile
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-setup-'))
os.environ.update(
    NAOTA_STATE_DIR=str(STATE),
    BRAINS_DIR=str(STATE / 'brains'),
    NAOTA_SESSIONS_DB=str(STATE / 'sessions.db'),
    NAOTA_REQUIRE_LOGIN='1',  # behave like a public deployment
)

import config  # noqa: E402
import main  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

DASHBOARD = _paths.ROOT / 'dashboard'
failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  [{detail}]'
    print(line)
    if not passed:
        failures.append(label)


def read(path):
    return Path(path).read_text(encoding='utf-8')


def setup(username, password, **extra):
    return client.post('/auth/setup', data={'username': username, 'password': password, **extra})


def admin_name():
    return config.read_settings()['auth']['username']


def succeeded(response):
    return response.status_code == 200 and response.json().get('ok')


app = FastAPI()
app.post('/auth/setup')(main.auth_setup)
client = TestClient(app)

check('đang giả lập server public, bắt buộc đăng nhập', config.require_login())
check('và chưa có admin', not config.auth_enabled())

# Guard 2 first, while there is still no admin: the password length rule.
response = setup('quy', 'ngan')
check(
    'mật khẩu dưới 8 ký tự vẫn bị chặn',
    response.status_code == 400 and not config.auth_enabled(),
    response.text,
)

# 1. A name and a password are enough.
response = setup('quy', 'matkhau-dai-du')
check(
    'CANARY: public + chưa admin, tạo được admin CHỈ với tên + mật khẩu',
    succeeded(response),
    response.text,
)
check('admin đã được ghi, đúng tên', config.auth_enabled() and admin_name() == 'quy')
header_names = {name.lower() for name in response.headers}
check(
    'tạo xong là có phiên đăng nhập luôn (cookie)',
    bool(response.cookies) or 'set-cookie' in header_names,
)

# 2b. Once there is an admin nobody can replace it.
response = setup('ke-la', 'matkhau-ke-la')
check(
    'CANARY: đã có admin thì /auth/setup từ chối, không tạo đè',
    response.status_code == 400 and admin_name() == 'quy',
    response.text,
)

# 3. An old client that still sends setup_token.
# Start over as a brand new machine with no account and no owner (since 2026-11-22 the form is
# locked to other machines once the owner's password is lost).
settings = config.read_settings()
settings.pop('auth', None)
config.write_settings(settings, clear_account=True)
config.release_owner()
response = setup('cu', 'matkhau-client-cu', setup_token='gi-cung-duoc')
check(
    'client cũ gửi kèm setup_token vẫn tạo được, không lỗi',
    succeeded(response),
    response.text,
)

# 4. Nothing of the code is left behind.
leftover = STATE / '.setup_token'
leftover.write_text('ma-cu-con-sot\n', encoding='utf-8')
config.clear_setup_token()
check('file .setup_token cũ bị dọn', not leftover.exists())

config_py = read(_paths.SERVER / 'config.py')
main_py = read(_paths.SERVER / 'main.py')
check(
    'máy chủ không còn hàm kiểm/sinh mã',
    'def check_setup_token' not in config_py and 'def get_or_create_setup_token' not in config_py,
)
check('lúc khởi động không còn in SETUP TOKEN ra log', 'SETUP TOKEN:' not in main_py)
check('lúc khởi động dọn file mã cũ', 'cfgmod.clear_setup_token()' in main_py)

index_html = read(DASHBOARD / 'index.html')
app_js = read(DASHBOARD / 'app.js')
check(
    'màn chào mừng không còn ô nhập mã',
    'id="wzToken"' not in index_html and 'wzTokenWrap' not in index_html,
)
check(
    'màn chào mừng vẫn có ô tên và mật khẩu',
    'id="wzUser"' in index_html and 'id="wzPass"' in index_html,
)
check('app.js không còn gửi hay kiểm mã', 'setup_token' not in app_js and 'wzToken' not in app_js)
for lang in ('vi', 'en'):
    strings = json.loads(read(DASHBOARD / 'i18n' / f'{lang}.json'))
    stale_keys = [
        key for key in strings if key.startswith('wz.tok') or key == 'app.wz_token_missing'
    ]
    check(f'i18n {lang}: không còn khoá dịch của mã thiết lập', not stale_keys, stale_keys)
    welcome_hint = strings.get('app.wz_mandatory', '')
    check(
        f'i18n {lang}: câu nhắc ở màn chào mừng không còn nhắc tới mã',
        'MÃ THIẾT LẬP' not in welcome_hint and 'SETUP' not in welcome_hint,
    )

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures))
    raise SystemExit(1)
print('Tất cả xanh.')
