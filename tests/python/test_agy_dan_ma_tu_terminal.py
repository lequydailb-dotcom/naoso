"""Signing in to `agy` from the Code tab must offer a place to paste the code back.

Run offline: python tests/run.py agy_dan_ma

What a user hit (Naota in Docker, browser on a Mac): typing `agy` in the Code tab printed a
Google link and then sat there, with nowhere to enter a code, so sign-in never finished.

The terminal itself works (a real pty, typing is fine). The trouble is how `agy` picks its
sign-in flow. When `SSH_CONNECTION` is set it prints the link and waits for the callback URL to
be pasted in. Otherwise it assumes the browser runs on the same machine, opens a loopback port
and waits silently. Naota's terminal is a pty on the server with no SSH variables, so it always
took the second flow, while the browser lived on another machine and the code never arrived.

Two things are pinned here: `_env` announces a remote session when the server has no display,
and the hint on the Models card describes the manual paste step.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
from contextlib import contextmanager
from unittest import mock

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


import terminal  # noqa: E402
import antigravity_cli  # noqa: E402

SESSION_VARS = (
    'NAOTA_TERMINAL_REMOTE',
    'SSH_CONNECTION',
    'SSH_CLIENT',
    'DISPLAY',
    'WAYLAND_DISPLAY',
)
saved_env = {name: os.environ.get(name) for name in SESSION_VARS}


def use_env(**values):
    """Clear every session variable, then set only the given ones for this scenario."""
    for name in SESSION_VARS:
        os.environ.pop(name, None)
    for name, value in values.items():
        if value is not None:
            os.environ[name] = value


def restore_env():
    for name, value in saved_env.items():
        os.environ.pop(name, None)
        if value is not None:
            os.environ[name] = value


@contextmanager
def pretend_platform(name, windows=False):
    with (
        mock.patch.object(terminal, 'IS_WINDOWS', windows),
        mock.patch.object(sys, 'platform', name),
    ):
        yield


def browserless():
    return terminal._khong_co_trinh_duyet()


try:
    with pretend_platform('linux'):
        # Headless server (VPS, Docker, including Docker on a Mac).
        use_env()
        check('CANARY: máy chủ không có màn hình -> coi là phiên từ xa', browserless() is True)
        headless_env = terminal._env()
        fake_ssh = headless_env.get('SSH_CONNECTION', '')
        check('CANARY: _env đặt SSH_CONNECTION (agy mới hỏi chỗ dán mã)', bool(fake_ssh))
        check('SSH_CONNECTION đúng dạng 4 phần <ip> <cổng> <ip> <cổng>', len(fake_ssh.split()) == 4)
        check('có kèm SSH_CLIENT cho CLI nào đọc biến đó', bool(headless_env.get('SSH_CLIENT')))

        # A Linux desktop has its browser right there: keep the loopback flow.
        use_env(DISPLAY=':0')
        check(
            'Linux có DISPLAY -> KHÔNG khai từ xa (trình duyệt cùng máy)',
            browserless() is False,
        )
        check('và _env không chèn SSH_CONNECTION', not terminal._env().get('SSH_CONNECTION'))
        use_env(WAYLAND_DISPLAY='wayland-0')
        check('Wayland cũng tính là có màn hình', browserless() is False)

        # A genuine SSH session keeps the value the system set.
        real_ssh = '10.0.0.9 51234 10.0.0.1 22'
        use_env(SSH_CONNECTION=real_ssh)
        check(
            'SSH thật thì giữ nguyên giá trị gốc',
            terminal._env().get('SSH_CONNECTION') == real_ssh,
        )

        # The manual override wins in both directions.
        use_env(NAOTA_TERMINAL_REMOTE='0')
        check(
            'NAOTA_TERMINAL_REMOTE=0 tắt được (bố trí lạ: X11 forwarding...)',
            browserless() is False,
        )
        use_env(NAOTA_TERMINAL_REMOTE='1', DISPLAY=':0')
        check('NAOTA_TERMINAL_REMOTE=1 bật được kể cả khi có DISPLAY', browserless() is True)

    # Desktops running Naota directly (macOS, Windows) open the browser themselves.
    use_env()
    with pretend_platform('darwin'):
        check('macOS chạy thẳng -> giữ luồng tự mở trình duyệt', browserless() is False)
    with mock.patch.object(terminal, 'IS_WINDOWS', True):
        check('Windows chạy thẳng -> giữ luồng tự mở trình duyệt', browserless() is False)
finally:
    restore_env()

# The Models card hint must walk the user through pasting the address back.
hint = antigravity_cli.login_huong_dan()
note = hint['ghi_chu']
check('hướng dẫn nói phải DÁN địa chỉ ngược vào terminal', 'dán' in note.lower())
check('nói trước rằng localhost báo lỗi là bước ĐÚNG', 'localhost' in note.lower())
check(
    'vẫn giữ lời cảnh báo đăng nhập đúng user (trang Code trong Naota)',
    'NGAY TRONG Naota' in note and 'root' in note,
)
check('có đường cứu hộ bằng curl cho bản agy cũ', 'curl' in (hint.get('cuu_ho') or ''))

console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
draws_rescue = re.search(r'esc\((\w+)\.cuu_ho\)', console_js)
check('thẻ Antigravity có vẽ dòng cứu hộ ra màn hình', bool(draws_rescue))

if failures:
    print(f'\nFAIL {len(failures)} muc: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_agy_dan_ma_tu_terminal: tat ca pass')
