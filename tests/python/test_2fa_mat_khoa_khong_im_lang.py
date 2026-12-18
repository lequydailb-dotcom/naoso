"""Losing `.secret_key` must make 2FA fail LOUDLY, never silently open the door.

    python tests/run.py 2fa_mat_khoa_khong_im_lang     (no network)

The real incident: an owner had 2FA on, updated Naota, and the UI said "not enabled", which looked
like the update had wiped it. The cause: the 2FA secret is Fernet-encrypted with
STATE_DIR/.secret_key. When that file is lost or replaced, decrypting returns "", and
`totp_enabled = enabled AND secret` turns False. Two consequences, both worse than the symptom:
  1. FAIL-OPEN: the sign-in gate stops asking for a code, so anyone with the password walks in,
     exactly what 2FA is meant to stop, and the owner never learns it because the UI only says
     "not enabled".
  2. DATA LOSS: the next write_settings stores an empty secret, so the encrypted blob is gone for
     good and restoring the old key no longer helps.

The test pins the four layers of the fix: totp_hong detects the state correctly; write_settings
does not destroy the blob; the sign-in gate fails closed (recovery codes, which are hashed and not
encrypted, still work); and the UI plus /auth/status tell the truth."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_failures = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


_scratch = tempfile.TemporaryDirectory()
os.environ['NAOTA_STATE_DIR'] = _scratch.name

import config as settings_cfg  # noqa: E402
import secrets_store  # noqa: E402

assert str(settings_cfg.STATE_DIR) == _scratch.name, 'STATE_DIR phải trỏ vào thư mục tạm của test'


# Reproduces the incident: the .secret_key file disappears and the server restarts.
def _mat_key():
    try:
        os.remove(settings_cfg.STATE_DIR / '.secret_key')
    except FileNotFoundError:
        pass
    secrets_store._fernet = None
    settings_cfg._SETTINGS_CACHE['sig'] = None


# Scene setup: a password plus a fully enabled 2FA, with the secret stored encrypted.
_start_settings = settings_cfg.read_settings()
_pw_hash, _pw_salt = settings_cfg.hash_password('mat-khau-manh')
_start_settings['auth'].update({'username': 'chu-nha', 'password_hash': _pw_hash, 'salt': _pw_salt})
settings_cfg.write_settings(_start_settings)
settings_cfg.totp_set(
    secret='JBSWY3DPEHPK3PXP', enabled=True, recovery=['ABCD-EFGH', 'JKMN-PQRS'], last_step=7
)
record(
    'tiền đề: 2FA đang bật, chưa hỏng', settings_cfg.totp_enabled() and not settings_cfg.totp_hong()
)
saved = json.loads(settings_cfg.SETTINGS_PATH.read_text(encoding='utf-8'))
record(
    'tiền đề: secret nằm dạng enc: trong file',
    str(saved['auth']['totp']['secret']).startswith('enc:'),
)


# Lost key: 2FA must fail LOUDLY (reported as broken, never silently switched off).
_mat_key()
record('CANARY: totp_hong bắt được trạng thái khoá hỏng', settings_cfg.totp_hong())
record('totp_enabled vẫn False (không giả vờ chạy được)', not settings_cfg.totp_enabled())
record(
    'secret_paths_hong liệt kê đúng auth.totp.secret',
    'auth.totp.secret' in settings_cfg.secret_paths_hong(),
)


# A settings write round trip must not destroy the encrypted blob while the key is unreadable.
# Keeping the blob is what lets 2FA come back untouched once the old key can be found again.
# The old key is random, so that restore cannot be simulated here; instead we check the other side:
# with the blob still present, totp_hong keeps reporting "broken", not "not enabled".
blob_before = saved['auth']['totp']['secret']
settings_cfg.write_settings(settings_cfg.read_settings())
saved_after_write = json.loads(settings_cfg.SETTINGS_PATH.read_text(encoding='utf-8'))
record(
    'CANARY: blob mã hoá SỐNG SÓT qua write_settings khi khoá đang lỗi',
    saved_after_write['auth']['totp']['secret'] == blob_before,
)


record("trạng thái sau ghi vẫn là HỎNG, không tụt về 'chưa bật'", settings_cfg.totp_hong())


# Recovery codes are hashed (not encrypted), so they still work: this is the fail-closed way in.
record('mã khôi phục vẫn dùng được khi khoá hỏng', settings_cfg.totp_dung_ma_khoi_phuc('abcd efgh'))
record('mã khôi phục tiêu xong là hết (còn 1)', settings_cfg.totp_recovery_left() == 1)


# Really turning 2FA off must still wipe it; the keep-the-blob branch must not block that.
settings_cfg.totp_tat()
saved_after_login = json.loads(settings_cfg.SETTINGS_PATH.read_text(encoding='utf-8'))
record(
    'totp_tat vẫn xoá sạch được secret',
    saved_after_login['auth']['totp']['secret'] == ''
    and not saved_after_login['auth']['totp']['enabled'],
)
record("tắt xong thì hết hỏng, về 'chưa bật' thật", not settings_cfg.totp_hong())


# Wiring check: login gate, /auth/status and the UI must all react to the broken state.
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
record(
    'CANARY: cổng đăng nhập fail-closed (hỏi mã cả khi khoá hỏng)',
    'two_factor = key_broken or cfgmod.totp_enabled(settings)' in main_src,
)
record('/auth/status lộ totp_broken cho UI', '"totp_broken"' in main_src)
record('khởi động hô to danh sách secret hỏng', 'secret_paths_hong()' in main_src)

console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')


# The wording moved into the i18n dictionary, so the proof has to go both ways: console.js uses the
# key AND the key carries the Vietnamese sentence. Checking only one side leaves a hole: a key check
# stays green if the text becomes "Chưa bật", a dictionary check stays green if the warning is
# removed from the UI.
_VI_TEXT = json.loads((ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
record(
    "thẻ Tài khoản có nhánh khoá hỏng (không hiện 'Chưa bật' nữa)",
    'a.totp_broken' in console_js
    and 'cs.tfa_broken_a' in console_js
    and 'khoá bị lỗi' in _VI_TEXT.get('cs.tfa_broken_a', '')
    and 'cs.tfa_row_broken' in console_js
    and 'khoá bị lỗi' in _VI_TEXT.get('cs.tfa_row_broken', ''),
)
record(
    "có đường 'bật lại với khoá mới' ngay trên UI",
    'cs.tfa_reenable' in console_js and _VI_TEXT.get('cs.tfa_reenable') == 'Bật lại xác thực 2 lớp',
)

_scratch.cleanup()
if _failures:
    print(f'\nFAIL {len(_failures)} muc: ' + ', '.join(_failures))
    sys.exit(1)
print('\nOK - test_2fa_mat_khoa_khong_im_lang: tat ca pass')
