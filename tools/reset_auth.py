"""Erase the Naota login password on this machine so the owner can choose a new one.

Meant for an owner who no longer knows the current password. The dashboard asks for that password before changing
anything, so recovery has to begin on the machine itself. reset-auth.bat (Windows) and reset-auth.command (macOS)
run this script, and the Account page shows the right one in Explorer or Finder.

Cleared:
- the whole ``auth`` block of settings.json (user name, password and 2FA). The old password is just gone; the owner
  opens Naota and sets a new one on the Account page, or in the account form shown when a login is required;
- NAOTA_ADMIN_PASSWORD and NAOTA_ADMIN_USER in the install's .env. install.sh writes them on macOS and Linux and
  Naota applies them again at boot when the account carries no marker of them, so keeping them would restore the
  old password at the next start.

Kept: ``setup_done`` and everything else (models, channels, keys), so the first-run wizard does NOT come back and
ask for the AI brain again.

Added: ``.setup_reopen`` beside settings.json. Once an owner account has existed, Naota refuses to create another
from any device except the machine itself (owner incident 2026-11-22: a lost password let a stranger create one
through Cloudflare). Running this script proves it is the owner, so for 24 hours the account form opens from any
device, and the first account created closes it again.

settings.json is written directly and .auth_stamp.json is left alone on purpose: a running Naota notices the
account block changed outside the app and ends every signed-in session (config.auth_guard_check). No restart
needed.

    python tools/reset_auth.py                  # settings.json in server/, or $NAOTA_STATE_DIR
    python tools/reset_auth.py --state-dir /data/state
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_KEYS = ('NAOTA_ADMIN_PASSWORD', 'NAOTA_ADMIN_USER')
_EXPORT = 'export '
_BANNER = (
    '',
    '  ==========================================',
    '  NAOTA - xoá mật khẩu / reset password',
    '  ==========================================',
    '',
)


def _settings_file(state_dir: str = '') -> Path:
    folder = state_dir or os.environ.get('NAOTA_STATE_DIR', '') or str(ROOT / 'server')
    return Path(folder, 'settings.json')


def clear_auth(data: dict) -> dict:
    """A copy of ``data`` with no login account; every other key, setup_done included, stays."""
    return {**data, 'auth': {}}


def _is_admin_line(line: str) -> bool:
    entry = line.strip()
    if entry.startswith(_EXPORT):
        entry = entry[len(_EXPORT) :].lstrip()
    return any(entry.startswith(f'{key}=') for key in ENV_KEYS)


def _without_admin_lines(text: str) -> tuple[str, bool]:
    """The .env text minus the admin account lines, plus whether any line was dropped."""
    lines = text.splitlines(keepends=True)
    kept = [line for line in lines if not _is_admin_line(line)]
    return ''.join(kept), len(kept) != len(lines)


def _replace_file(path: Path, text: str) -> None:
    staging = path.with_name(f'.{path.name}.reset.{os.getpid()}.tmp')
    staging.write_text(text, encoding='utf-8')
    os.replace(staging, path)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def _open_account_form(settings: Path) -> None:
    """Allow any device to create the next account for one day (read by config.setup_reopen_valid)."""
    _replace_file(settings.with_name('.setup_reopen'), json.dumps({'ts': time.time()}))


def _tell(vi: str, en: str) -> None:
    print(f'  {vi}\n  {en}')


def _load_settings(path: Path):
    """The settings object, or None (after explaining why) when the file is missing or unreadable."""
    if not path.is_file():
        _tell(
            f'Không thấy {path}. Naota đã chạy lần nào trên máy này chưa?',
            f'{path} not found. Has Naota run on this computer yet?',
        )
        return None
    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(loaded, dict):
            raise ValueError('not an object')
    except Exception as exc:  # noqa: BLE001 - a file that could not be read is never overwritten
        _tell(
            f'Không đọc được {path} ({exc}). Không sửa gì cả.',
            f'Could not read {path} ({exc}). Nothing changed.',
        )
        return None
    return loaded


def _clean_env_file(env: Path) -> None:
    if not env.is_file():
        return
    try:
        text, changed = _without_admin_lines(env.read_text(encoding='utf-8'))
        if changed:
            _replace_file(env, text)
    except Exception as exc:  # noqa: BLE001 - the account is already gone; say what is still to do
        _tell(
            f'Chưa xoá được mật khẩu cũ trong {env} ({exc}). Hãy xoá dòng NAOTA_ADMIN_PASSWORD bằng tay.',
            f'Could not remove the old password from {env} ({exc}). Delete the NAOTA_ADMIN_PASSWORD line by hand.',
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Forget the Naota login password on this machine.')
    parser.add_argument('--state-dir', default='', help='folder that holds settings.json')
    parser.add_argument('--env-file', default=str(ROOT / '.env'), help="the install's .env")
    options = parser.parse_args(argv)
    settings = _settings_file(options.state_dir)
    for line in _BANNER:
        print(line)
    data = _load_settings(settings)
    if data is None:
        return 1
    _replace_file(settings, json.dumps(clear_auth(data), ensure_ascii=False, indent=2))
    try:
        _open_account_form(settings)
    except OSError as exc:
        _tell(
            f'Chưa mở được trang tạo tài khoản ({exc}). Hãy đặt mật khẩu mới ngay trên máy chủ (http://127.0.0.1).',
            f'Could not reopen the account form ({exc}). Set the new password on the server itself (http://127.0.0.1).',
        )
    _clean_env_file(Path(options.env_file))
    _tell(
        'Xong, mật khẩu cũ đã bị xoá. Mọi thiết bị đang đăng nhập bị đăng xuất.',
        'Done, the old password is gone. Every signed-in device is signed out.',
    )
    _tell(
        'Mở lại Naota rồi đặt mật khẩu mới trong vòng 24 giờ.',
        'Open Naota again and set a new password within 24 hours.',
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
