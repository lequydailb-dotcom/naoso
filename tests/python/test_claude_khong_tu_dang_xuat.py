"""Claude Code stops signing itself out from time to time: a guard on the credentials file plus a
gentle kill.

    python tests/run.py claude_khong_tu_dang_xuat     (offline, no claude install needed)

The symptom: every so often Claude Code was signed out and wanted a fresh login, while ChatGPT
never was, and that difference was the clue. Naota holds the ChatGPT token itself and writes it
atomically. The Claude CLI looks after ~/.claude/.credentials.json on its own and rewrites it on
every OAuth refresh, while Naota runs several claude processes at once AND has a watchdog that
SIGKILLs a hung one. A kill that lands mid-write leaves a truncated token file, the next run cannot
parse it, and the user is treated as signed out. connect_health.py already notes a lesson of the
same kind: a refresh on its own logged people out.

Both layers of the fix are pinned here:
1. _kill_tree sends TERM to the whole process group first, gives it time to close its files, and
   only KILLs whatever refuses.
2. giu_credentials backs up a healthy file and restores a broken or missing one from that backup,
   loudly; a DELIBERATE sign-out deletes the backup so a session the user just ended never comes
   back.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

failures = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if cond:
        return
    failures.append(name)


import claude_cli  # noqa: E402

GOOD_LOGIN = json.dumps(
    {
        'claudeAiOauth': {
            'accessToken': 'sk-ant-test',
            'refreshToken': 'rt-test',
            'expiresAt': 9999999999,
        }
    }
)
GRACE_SECONDS = 2.0
guard = claude_cli.giu_credentials


def credentials_guard(home):
    login = home / '.claude' / '.credentials.json'
    spare = home / '.claude' / '.credentials.json.naota-bak'

    # Never signed in (macOS keeps the login in the Keychain, which ends up here too): do nothing.
    check('chưa có file + chưa có sao lưu → không làm gì', guard() == '')
    check('không tự đẻ file', not login.exists() and not spare.exists())

    # A healthy file is copied aside, once.
    login.write_text(GOOD_LOGIN, encoding='utf-8')
    check('bản lành → sao lưu', guard() == 'backup')
    check('bản sao lưu đúng nội dung', spare.read_text(encoding='utf-8') == GOOD_LOGIN)
    check('không đổi thì không ghi lại', guard() == '')

    # Killed in the middle of a write: the JSON is cut short.
    login.write_text(GOOD_LOGIN[: len(GOOD_LOGIN) // 2], encoding='utf-8')
    check('CANARY: file hỏng → PHỤC HỒI từ sao lưu', guard() == 'restore')
    check('nội dung về lại nguyên bản lành', login.read_text(encoding='utf-8') == GOOD_LOGIN)

    # The file vanishes altogether.
    login.unlink()
    check('CANARY: file mất → phục hồi', guard() == 'restore')
    check('file sống lại', login.read_text(encoding='utf-8') == GOOD_LOGIN)

    # A clean sign-out (valid JSON with no token left) is respected, and the backup goes.
    login.write_text(json.dumps({'claudeAiOauth': {}}), encoding='utf-8')
    check(
        'CANARY: đăng xuất chủ động → xoá sao lưu, KHÔNG hồi sinh',
        guard() == 'logout' and not spare.exists(),
    )
    check('vòng sau cũng không phục hồi gì', guard() in ('logout', ''))


def spawn_group(shell_line):
    child = subprocess.Popen(['bash', '-c', shell_line], start_new_session=True)
    time.sleep(0.3)
    return child


def gentle_kill():
    obliging = spawn_group("trap 'exit 7' TERM; sleep 300 & wait")
    # The bound is the real grace period, not a number picked by hand. An earlier version set
    # its limit half a second past a 2.0 s grace, so it passed even when the process burned the
    # whole grace and got KILLed, which is the very case it was meant to catch. A clean exit is
    # released on the first 0.1 s tick, so "within the full grace" is both the intent and a
    # wide margin.
    t0 = time.monotonic()
    claude_cli._kill_tree(obliging, grace_s=GRACE_SECONDS)
    took = time.monotonic() - t0
    check(
        'CANARY: tiến trình bắt TERM được thoát TỬ TẾ (kịp đóng file token)',
        obliging.poll() is not None and obliging.returncode == 7,
    )
    check(
        f'và thoát nhanh, KHÔNG cần hết ân hạn {GRACE_SECONDS}s (thật: {took:.2f}s)',
        took < GRACE_SECONDS,
    )

    deaf = spawn_group("trap '' TERM; sleep 300")
    claude_cli._kill_tree(deaf, grace_s=0.6)
    time.sleep(0.3)
    check('tiến trình lì vẫn bị KILL sau ân hạn', deaf.poll() is not None)


with tempfile.TemporaryDirectory() as scratch:
    home = Path(scratch)
    (home / '.claude').mkdir()
    with patch.object(claude_cli, '_home_dir', return_value=home):
        credentials_guard(home)

if os.name != 'nt':
    gentle_kill()
else:
    print('ok   (bỏ qua phần kill - Windows dùng taskkill /T)')

# Is it wired into the server code?
check(
    'server có vòng vệ sĩ định kỳ',
    'giu_credentials' in (SERVER / 'main.py').read_text(encoding='utf-8'),
)
cli_src = (SERVER / 'claude_cli.py').read_text(encoding='utf-8')
check(
    'Ngắt trên UI xoá luôn bản sao lưu (tôn trọng ý người dùng)',
    '_cred_bak_path().unlink' in cli_src,
)
check('mất đăng nhập thật thì log CÓ GIỜ để truy vết', 'ĐÃ ĐĂNG XUẤT' in cli_src)

if failures:
    print(f'\nFAIL {len(failures)} muc: ' + ', '.join(failures))
else:
    print('\nOK - test_claude_khong_tu_dang_xuat: tat ca pass')
sys.exit(1 if failures else 0)
