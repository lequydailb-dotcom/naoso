"""Mã hoá các bí mật lúc lưu (API key, token MCP) bằng Fernet (AES128-CBC kèm HMAC).

- Khoá của máy nằm ở STATE_DIR/.secret_key: sinh một lần, không bao giờ commit (STATE_DIR đã
  gitignore).
- Giá trị đã mã hoá mang tiền tố "enc:". Máy thiếu thư viện cryptography thì lưu "plain:" và cảnh
  báo, không chặn người dùng (cài `pip install cryptography` để bật mã hoá).
- Mất file khoá thì giải mã ra "" và người dùng nhập lại bí mật cho kết nối đó: chấp nhận được, an
  toàn hơn để lộ khoá."""

import contextlib
import os
import sys

from config import STATE_DIR

_KEY_PATH = STATE_DIR / '.secret_key'
# None: chưa khởi tạo; False: thiếu thư viện hoặc khoá hỏng; còn lại: đối tượng Fernet dùng được.
# Test đặt lại về None để giả lập khởi động lại.
_fernet = None

_ENC = 'enc:'
_PLAIN = 'plain:'


def _warn(text: str) -> None:
    print(f'[secrets] {text}', file=sys.stderr)


def _load_or_create_key(fernet_cls) -> bytes:
    if not _KEY_PATH.exists():
        fresh = fernet_cls.generate_key()
        _KEY_PATH.write_bytes(fresh)
        # Hệ tệp không hỗ trợ quyền kiểu Unix (Windows...) thì thôi, khoá vẫn dùng được.
        with contextlib.suppress(Exception):
            os.chmod(_KEY_PATH, 0o600)
        return fresh
    return _KEY_PATH.read_bytes().strip()


def _cipher():
    """Đối tượng Fernet của máy, khởi tạo ở lần gọi đầu; None khi không mã hoá được."""
    global _fernet
    if _fernet is None:
        _fernet = _build_fernet()
    return _fernet if _fernet else None


def _build_fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        _warn("thiếu lib cryptography - secret lưu 'plain:' (chạy: pip install cryptography)")
        return False
    try:
        return Fernet(_load_or_create_key(Fernet))
    except Exception as err:
        _warn(f'không init được key: {err}')
        return False


def _seal(cipher, text: str) -> str:
    return _ENC + cipher.encrypt(text.encode('utf-8')).decode('ascii')


def encrypt(value):
    """Mã hoá một chuỗi. Gọi lại nhiều lần vẫn vậy: chuỗi rỗng, không phải chuỗi, hay đã mang tiền
    tố 'enc:' / 'plain:' thì trả nguyên."""
    is_text = isinstance(value, str)
    if not is_text or not value or value.startswith((_ENC, _PLAIN)):
        return value
    cipher = _cipher()
    return _seal(cipher, value) if cipher else _PLAIN + value


def _open_sealed(token: str) -> str:
    cipher = _cipher()
    if not cipher:
        _warn('gặp giá trị enc: nhưng thiếu cryptography/key - trả rỗng')
        return ''
    try:
        return cipher.decrypt(token.encode('ascii')).decode('utf-8')
    except Exception:
        _warn('giải mã thất bại (file key đổi?) - cần nhập lại secret')
        return ''


def decrypt(value):
    """Giải mã. Giá trị cũ không có tiền tố (registry đời trước chưa mã hoá) thì trả nguyên văn."""
    if not (isinstance(value, str) and value):
        return value or ''
    if value.startswith(_PLAIN):
        return value[len(_PLAIN) :]
    if not value.startswith(_ENC):
        return value
    return _open_sealed(value[len(_ENC) :])


def encryption_available() -> bool:
    """Bằng chứng và tệp công cụ cần chắc chắn được mã hoá; bản lưu ``plain:`` không tính."""
    return _cipher() is not None


def encrypt_required(value: str) -> str:
    """Mã hoá bắt buộc: máy chưa có Fernet hay khoá hợp lệ thì ném lỗi thay vì lưu trần."""
    if not isinstance(value, str):
        raise TypeError('value_must_be_text')
    cipher = _cipher()
    if cipher is None:
        raise RuntimeError('encryption_unavailable')
    return _seal(cipher, value)


def encrypt_map(d):
    return {name: encrypt(item) for name, item in (d or {}).items()}


def decrypt_map(d):
    return {name: decrypt(item) for name, item in (d or {}).items()}
