"""Two-step sign-in (TOTP) at the login gate.

    python tests/run.py 2fa      (no network)

Naota runs with full rights and a shell, so the login gate is the most valuable thing to guard in
the whole product. A home-made TOTP tends to get four things wrong, and none of them shows up in a
quick manual try:

1. **Code reuse.** A code lives 30 seconds, and the clock-skew window stretches that to 90. Unless
   the used step is remembered, a code read over someone's shoulder keeps working that whole time.
2. **Switching on before confirming.** Turning 2FA on and only then asking for the QR scan locks
   the owner out the moment their app produces a different code (clock drift, a bad scan).
3. **No recovery codes.** A lost phone means a lost server; the only way back is SSH and editing
   settings.json by hand, which is exactly what 2FA was meant to spare people.
4. **The code box as an oracle.** Checking the code BEFORE the password tells someone without the
   password which accounts have 2FA on.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-2fa-test-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'

from fastapi.testclient import TestClient  # noqa: E402
import config as c  # noqa: E402
import main  # noqa: E402
import totp  # noqa: E402

PASSWORD = 'matkhau123'
failures = []


def check(name, cond):
    print(f'{"ok  " if cond else "FAIL"} {name}')
    if not cond:
        failures.append(name)


client = TestClient(main.app)


def post_form(path, **fields):
    return client.post(path, data=fields)


def login(password=PASSWORD, **extra):
    return post_form('/auth/login', username='admin', password=password, **extra)


def create_admin_account():
    settings = c.read_settings()
    password_hash, salt = c.hash_password(PASSWORD)
    settings['auth'] = {'username': 'admin', 'password_hash': password_hash, 'salt': salt}
    c.write_settings(settings)


# --- 1. The math alone (totp.py), no server needed --------------------------------------------
SECRET = totp.sinh_secret()
check('secret là base32 đủ dài', len(SECRET) == 32 and SECRET.isalnum() and SECRET.isupper())
check('hai lần sinh ra hai secret khác nhau', totp.sinh_secret() != totp.sinh_secret())
STEP = totp.buoc_hien_tai()


def code_at(step, secret=SECRET):
    return totp.ma_cua_buoc(secret, step)


check('mã là 6 chữ số', len(code_at(STEP)) == 6 and code_at(STEP).isdigit())
check('mã khớp -> trả về bước', totp.kiem(SECRET, code_at(STEP)) == STEP)
check(
    'lệch 1 bước vẫn nhận (bù đồng hồ điện thoại)',
    totp.kiem(SECRET, code_at(STEP - 1)) == STEP - 1,
)
check('lệch 2 bước thì thôi', totp.kiem(SECRET, code_at(STEP - 2)) is None)
check(
    'mã rỗng / sai định dạng -> None',
    all(totp.kiem(SECRET, junk) is None for junk in ('', '12345', 'abcdef')),
)
check('secret rỗng -> None, không nổ', totp.kiem('', code_at(STEP)) is None)
check(
    'CANARY: bước <= bước đã dùng thì TỪ CHỐI (chống dùng lại mã)',
    totp.kiem(SECRET, code_at(STEP), buoc_da_dung=STEP) is None,
)
check(
    'nhưng bước SAU đó vẫn nhận',
    totp.kiem(SECRET, code_at(STEP + 1), buoc_da_dung=STEP) == STEP + 1,
)

# The otpauth label. Some authenticator apps garble accented workspace names, and a ':' breaks
# the syntax. The label KEEPS Vietnamese accents (UTF-8 percent-encoding, as the Key Uri Format
# allows) but drops ':', because that character separates the issuer from the account name.
import urllib.parse as urlparse_mod  # noqa: E402

label_uri = totp.otpauth_uri(SECRET, 'Hoàng Ngọc Vương', 'NAOTA của Vương: bản 1')
label = urlparse_mod.unquote(urlparse_mod.urlparse(label_uri).path).lstrip('/')
check(
    "otpauth đúng dạng và chỉ còn MỘT dấu ':' (của scheme)",
    label_uri.startswith('otpauth://totp/') and label_uri.count(':') == 1,
)
check('nhãn GIỮ nguyên dấu tiếng Việt', label == 'NAOTA của Vương bản 1:Hoàng Ngọc Vương')
check("dấu ':' trong tên workspace bị bỏ, không phá nhãn", label.count(':') == 1)
# `period` and `digits` are left out on purpose while they hold the default values (see 1b: they
# only make the QR denser). The required parts are checked more closely there.
check('otpauth mang secret và issuer', f'secret={SECRET}' in label_uri and 'issuer=' in label_uri)
RECOVERY = totp.sinh_ma_khoi_phuc()
check('sinh đúng 10 mã khôi phục', len(RECOVERY) == 10 and len(set(RECOVERY)) == 10)
check(
    'mã khôi phục không có ký tự dễ nhầm (0 O 1 I L)',
    not any(char in '01OIL' for code in RECOVERY for char in code),
)
check(
    'chuẩn hoá bỏ qua cách gõ',
    totp.chuan_hoa_ma_khoi_phuc(RECOVERY[0].lower().replace('-', ' ')) == RECOVERY[0],
)


# --- 1b. The QR code has to SCAN (a real bug from earlier) -----------------------------------
# 2FA set-up once showed a perfectly normal looking QR that no phone could read. Three faults
# added up, and none of them is visible to the eye:
#   1. a quiet zone of 2 modules where the QR standard wants 4, so scanners could not separate
#      the code from its background;
#   2. `algorithm=SHA1&digits=6&period=30` in the URI, all defaults every app assumes anyway;
#      those 34 extra characters pushed the symbol from version 6 (41x41) to version 8 (49x49);
#   3. CSS squeezing the 265px image to 200px, leaving 3.77px per module. People aim the phone
#      at a MONITOR, not at paper, so the size of a module decides everything.
# Only numbers can guard this, so the checks below measure rather than read text.
import re  # noqa: E402

import segno  # noqa: E402

plain_uri = totp.otpauth_uri(SECRET, 'admin', 'NAOTA')
for default_param in ('algorithm=', 'digits=', 'period='):
    check(
        f'URI KHÔNG nhét tham số mặc định ({default_param!r}) - chỉ làm QR dày thêm',
        default_param not in plain_uri,
    )
check(
    'nhưng vẫn đủ phần bắt buộc',
    plain_uri.startswith('otpauth://totp/')
    and f'secret={SECRET}' in plain_uri
    and 'issuer=' in plain_uri,
)

# If the constants change but the URI keeps quiet, the app computes codes the server does not
# expect: a silent break that forces everyone to enrol again.
saved_constants = (totp.SO_CHU_SO, totp.CHU_KY)
try:
    totp.SO_CHU_SO = 8
    totp.CHU_KY = 60
    custom_uri = totp.otpauth_uri(SECRET, 'admin', 'NAOTA')
    check(
        'CANARY: đổi hằng số khác mặc định thì URI PHẢI khai ra',
        'digits=8' in custom_uri and 'period=60' in custom_uri,
    )
finally:
    totp.SO_CHU_SO, totp.CHU_KY = saved_constants

# The workspace name appears TWICE in the URI, so every character costs double. Measured: 48
# characters move the QR from version 6 to version 11 (69 modules), which no longer scans.
long_uri = totp.otpauth_uri(
    SECRET, 'nguyenvanadmin' * 3, 'Cong ty TNHH Thuong mai Dich vu Hoang Ngoc Vuong Sai Gon'
)
check('tên workspace/tài khoản dài bị cắt để QR không phình', len(long_uri) <= 180)

# The name shown in the app: USER_NAME (what the person calls themselves) beats auth.username,
# which is usually "admin": technically right, useless among a dozen 2FA entries on a phone.
fake_settings = {'auth': {'username': 'admin'}}
previous_user_name = os.environ.get('USER_NAME')
try:
    for user_name, shown in (
        ('Hoàng Ngọc Vương', 'Hoàng Ngọc Vương'),
        ('Bạn', 'admin'),
        ('', 'admin'),
        ('  ', 'admin'),
    ):
        os.environ['USER_NAME'] = user_name
        check(
            f'USER_NAME={user_name!r} -> app hiện {shown!r}',
            main._ten_hien_thi(fake_settings) == shown,
        )
    os.environ.pop('USER_NAME', None)
    check('không có USER_NAME -> lấy tên đăng nhập', main._ten_hien_thi(fake_settings) == 'admin')
    check("không có gì cả -> 'admin', không nổ", main._ten_hien_thi({}) == 'admin')
finally:
    if previous_user_name is not None:
        os.environ['USER_NAME'] = previous_user_name
    else:
        os.environ.pop('USER_NAME', None)


def pixels_per_module(uri):
    """Module size in pixels at the SVG's natural size: the number that decides whether it scans.
    Returns (pixels, svg text)."""
    svg = totp.qr_svg(uri)
    width = int(re.search(r'width="(\d+)"', svg).group(1))
    modules = segno.make(uri, error='m').symbol_size(scale=1, border=4)[0]
    return width / modules, svg


for workspace, account in (
    ('NAOTA', 'admin'),
    ('Cong ty TNHH Thuong mai Dich vu Hoang Ngoc Vuong Sai Gon', 'nguyenvanadmin'),
):
    module_px, _ = pixels_per_module(totp.otpauth_uri(SECRET, account, workspace))
    check(
        f'CANARY: mỗi ô >= 7px ở cỡ tự nhiên (workspace {len(workspace)} ký tự) - đang {module_px:.1f}px',
        module_px >= 7,
    )

module_px, plain_svg = pixels_per_module(plain_uri)
check(
    'QR có nền TRẮNG THẬT, không dựa vào màu nền của thẻ bọc (tông tối vẫn quét được)',
    '#fff' in plain_svg.lower(),
)
totp_source = (SERVER / 'totp.py').read_text(encoding='utf-8')
check('CANARY: vùng trắng viền đúng chuẩn 4 ô', 'border=4' in totp_source)
check('CANARY: KHÔNG để nền trong suốt', 'light=None' not in totp_source)

# A CSS size rule is the quietest way to undo all of the above: the server sends the right size,
# the browser shrinks it, and no server-side test would ever notice.
console_css = (ROOT / 'dashboard' / 'console.css').read_text(encoding='utf-8')
qr_rules = [line for line in console_css.splitlines() if '.tfa-qr svg' in line]
check('có luật CSS cho ảnh QR', len(qr_rules) == 1)
check(
    'CANARY: CSS KHÔNG ép ảnh QR về một cỡ pixel cố định',
    bool(qr_rules) and not re.search(r'width:\s*\d+px', qr_rules[0]),
)


# --- 2. Storage (config.py) ------------------------------------------------------------------
create_admin_account()
check('chưa bật thì totp_enabled False', c.totp_enabled() is False)
c.totp_set(secret=SECRET, enabled=False, recovery=RECOVERY)
check('CANARY: có secret mà chưa enabled thì vẫn coi là CHƯA bật', c.totp_enabled() is False)
c.totp_set(secret=None, enabled=True)
check('bật rồi thì True', c.totp_enabled() is True)
check('đọc lại secret đúng', c.totp_secret() == SECRET)
check('đếm đúng số mã khôi phục còn lại', c.totp_recovery_left() == 10)
check(
    'mã khôi phục dùng được, gõ thường/không gạch cũng được',
    c.totp_dung_ma_khoi_phuc(RECOVERY[0].lower().replace('-', '')) is True,
)
check(
    'và bị TIÊU luôn, không dùng lại được',
    c.totp_dung_ma_khoi_phuc(RECOVERY[0]) is False and c.totp_recovery_left() == 9,
)
check('mã bịa thì không qua', c.totp_dung_ma_khoi_phuc('ZZZZ-ZZZZ') is False)

settings_path = os.path.join(os.environ['NAOTA_STATE_DIR'], 'settings.json')
with open(settings_path, encoding='utf-8') as settings_file:
    on_disk = settings_file.read()
check('CANARY: secret TOTP được mã hoá trên đĩa, không nằm nguyên văn', SECRET not in on_disk)
check(
    'CANARY: mã khôi phục cũng không nằm nguyên văn', not any(code in on_disk for code in RECOVERY)
)
c.totp_tat()
check(
    'tắt thì xoá sạch secret + mã khôi phục',
    c.totp_enabled() is False and c.totp_secret() == '' and c.totp_recovery_left() == 0,
)


# --- 3. The full life cycle over real HTTP ---------------------------------------------------
create_admin_account()
check('đăng nhập thường khi chưa bật 2FA', login().json().get('ok') is True)

enrolment = post_form('/auth/2fa/start').json()
check(
    'start trả secret + uri + QR',
    len(enrolment['secret']) == 32
    and enrolment['uri'].startswith('otpauth://')
    and len(enrolment['qr_svg']) > 500,
)
NEW_SECRET = enrolment['secret']
check(
    'chưa xác nhận thì CHƯA bật (secret mới nằm trong RAM, không ghi cấu hình)',
    c.totp_enabled() is False,
)
check('sai mã -> không bật được', post_form('/auth/2fa/enable', code='000000').status_code == 400)

ENROL_STEP = totp.buoc_hien_tai()
enabled = post_form('/auth/2fa/enable', code=code_at(ENROL_STEP, NEW_SECRET)).json()
ISSUED = enabled['recovery']
check('xác nhận đúng -> bật + trả 10 mã khôi phục', enabled['ok'] and len(ISSUED) == 10)
check('và /auth/status khai đã bật', client.get('/auth/status').json()['totp_enabled'] is True)

client.cookies.clear()
no_code = login()
check(
    'thiếu mã -> 401 kèm needs_2fa để giao diện hiện ô mã',
    no_code.status_code == 401 and no_code.json().get('needs_2fa') is True,
)
check(
    'CANARY: SAI MẬT KHẨU thì KHÔNG lộ needs_2fa (ô mã không thành máy dò)',
    login(password='sai').json().get('needs_2fa') is None,
)
check(
    'CANARY: mã vừa dùng để BẬT thì không đăng nhập lại được',
    login(code=code_at(ENROL_STEP, NEW_SECRET)).status_code == 401,
)
check(
    'mã mới -> vào được', login(code=code_at(ENROL_STEP + 1, NEW_SECRET)).json().get('ok') is True
)
client.cookies.clear()
check(
    'CANARY: dùng LẠI đúng mã vừa đăng nhập -> từ chối',
    login(code=code_at(ENROL_STEP + 1, NEW_SECRET)).status_code == 401,
)

check('mã khôi phục đăng nhập được', login(code=ISSUED[0].lower()).json().get('ok') is True)
check('và bị tiêu', c.totp_recovery_left() == 9)
client.cookies.clear()
check('mã khôi phục đã dùng thì hết tác dụng', login(code=ISSUED[0]).status_code == 401)

# A fresh set of recovery codes.
login(code=ISSUED[1])
check(
    'sinh lại mã khôi phục phải có mật khẩu',
    post_form('/auth/2fa/recovery', password='sai').status_code == 401,
)
reissued = post_form('/auth/2fa/recovery', password=PASSWORD).json()
check('sinh lại -> bộ mới 10 mã', reissued['ok'] and len(reissued['recovery']) == 10)
check('bộ CŨ hết hiệu lực ngay', c.totp_dung_ma_khoi_phuc(ISSUED[2]) is False)
check('bộ MỚI dùng được', c.totp_dung_ma_khoi_phuc(reissued['recovery'][0]) is True)

# Turning it off takes BOTH the password and a code.
spare_code = reissued['recovery'][1]
check(
    'tắt mà sai mật khẩu -> chặn',
    post_form('/auth/2fa/disable', password='sai', code=spare_code).status_code == 401,
)
check(
    'tắt mà sai mã -> chặn',
    post_form('/auth/2fa/disable', password=PASSWORD, code='000000').status_code == 401,
)
check('vẫn đang bật sau hai lần thử hỏng', c.totp_enabled() is True)
check(
    'tắt đúng -> ok',
    post_form('/auth/2fa/disable', password=PASSWORD, code=spare_code).json().get('ok') is True,
)
check(
    'tắt rồi thì đăng nhập không cần mã nữa',
    c.totp_enabled() is False and login().json().get('ok') is True,
)


# --- 4. The 2FA endpoints refuse API tokens --------------------------------------------------
# Same reasoning as /auth/tokens: if a token could change how the owner signs in, a leaked token
# would let its holder attach their own 2FA and lock the owner out.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
tfa_block = main_source[
    main_source.index('def _doi_phien_that(') : main_source.index('@app.post("/auth/2fa/recovery")')
]
check(
    'CANARY: mọi endpoint 2FA đều đòi session trình duyệt',
    tfa_block.count('_doi_phien_that(request)') == 3 and 'valid_session' in tfa_block,
)
public_start = main_source.index('_AUTH_PUBLIC_EXACT = ')
check(
    'CANARY: /auth/2fa/* KHÔNG nằm trong danh sách miễn đăng nhập',
    '2fa' not in main_source[public_start : public_start + 400],
)

# install.sh only records the WISH to use 2FA; it must not switch it on (on before the QR scan
# means locking yourself out).
installer = (ROOT / 'install.sh').read_text(encoding='utf-8')
check('install.sh có hỏi bật 2FA', 'NAOTA_SETUP_2FA' in installer)
check(
    'CANARY: install.sh KHÔNG tự bật, chỉ ghi cờ gợi ý',
    '_env_set NAOTA_SETUP_2FA 1' in installer and 'totp' not in installer.lower(),
)

print()
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test 2fa_totp đã qua.')
