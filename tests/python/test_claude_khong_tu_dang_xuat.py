"""Claude Code no longer signs itself out now and then: a credentials guard plus a graceful kill.

    python tests/run.py claude_khong_tu_dang_xuat     (offline, no claude install needed)

Symptom: every so often Claude Code was signed out and needed a new login, while ChatGPT
never was. That difference was the clue. Naota itself holds the ChatGPT token and writes
it atomically, but the Claude CLI manages ~/.claude/.credentials.json on its own and
rewrites it at every OAuth refresh, while Naota runs several claude processes at once AND
has a watchdog that SIGKILLs a hung one. A kill landing mid-write leaves a truncated token
file; the next run cannot parse it and treats the user as signed out. connect_health.py
already records a lesson from the same family: refreshing by itself logged users out.

Two layers of fix, both pinned here:
1. _kill_tree: send TERM to the whole group first, give it time to close its files, and
   only KILL what refuses.
2. giu_credentials: a healthy file is backed up; a broken or missing file is restored from
   the backup, loudly; a DELIBERATE sign-out deletes the backup so a session the user just
   ended is never brought back.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_fails = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


import claude_cli  # noqa: E402

HEALTHY_CREDENTIALS = json.dumps(
    {
        'claudeAiOauth': {
            'accessToken': 'sk-ant-test',
            'refreshToken': 'rt-test',
            'expiresAt': 9999999999,
        }
    }
)
GRACE_SECONDS = 2.0


def check_credentials_guard(home):
    token_file = home / '.claude' / '.credentials.json'
    backup_file = home / '.claude' / '.credentials.json.naota-bak'

    def stored():
        return token_file.read_text(encoding='utf-8')

    # Never signed in (macOS keeps it in the Keychain, which also lands here): do nothing.
    check('chưa có file + chưa có sao lưu → không làm gì', claude_cli.giu_credentials() == '')
    check('không tự đẻ file', not token_file.exists() and not backup_file.exists())

    # A healthy file is copied aside, once.
    token_file.write_text(HEALTHY_CREDENTIALS, encoding='utf-8')
    check('bản lành → sao lưu', claude_cli.giu_credentials() == 'backup')
    check(
        'bản sao lưu đúng nội dung',
        backup_file.read_text(encoding='utf-8') == HEALTHY_CREDENTIALS,
    )
    check('không đổi thì không ghi lại', claude_cli.giu_credentials() == '')

    # Killed halfway through a write: the JSON is cut in two.
    token_file.write_text(HEALTHY_CREDENTIALS[: len(HEALTHY_CREDENTIALS) // 2], encoding='utf-8')
    check('CANARY: file hỏng → PHỤC HỒI từ sao lưu', claude_cli.giu_credentials() == 'restore')
    check('nội dung về lại nguyên bản lành', stored() == HEALTHY_CREDENTIALS)

    # The file disappears entirely.
    token_file.unlink()
    check('CANARY: file mất → phục hồi', claude_cli.giu_credentials() == 'restore')
    check('file sống lại', stored() == HEALTHY_CREDENTIALS)

    # A clean sign-out (valid JSON, no token left) is respected and the backup removed.
    token_file.write_text(json.dumps({'claudeAiOauth': {}}), encoding='utf-8')
    check(
        'CANARY: đăng xuất chủ động → xoá sao lưu, KHÔNG hồi sinh',
        claude_cli.giu_credentials() == 'logout' and not backup_file.exists(),
    )
    check('vòng sau cũng không phục hồi gì', claude_cli.giu_credentials() in ('logout', ''))


def start_in_own_group(script):
    process = subprocess.Popen(['bash', '-c', script], start_new_session=True)
    time.sleep(0.3)
    return process


def check_graceful_kill():
    polite = start_in_own_group("trap 'exit 7' TERM; sleep 300 & wait")
    # Measured against the real grace period, not a hand-picked number. An older version
    # allowed 2.5 s with a 2.0 s grace, i.e. a limit outside the grace, so it stayed green
    # even when the process used up the whole grace and was then KILLed, exactly the case
    # it was meant to catch. A clean exit releases on the first 0.1 s tick, so "under the
    # full grace" is both the intent and a wide margin.
    started = time.time()
    claude_cli._kill_tree(polite, grace_s=GRACE_SECONDS)
    elapsed = time.time() - started
    check(
        'CANARY: tiến trình bắt TERM được thoát TỬ TẾ (kịp đóng file token)',
        polite.poll() is not None and polite.returncode == 7,
    )
    check(
        f'và thoát nhanh, KHÔNG cần hết ân hạn {GRACE_SECONDS}s (thật: {elapsed:.2f}s)',
        elapsed < GRACE_SECONDS,
    )

    stubborn = start_in_own_group("trap '' TERM; sleep 300")
    claude_cli._kill_tree(stubborn, grace_s=0.6)
    time.sleep(0.3)
    check('tiến trình lì vẫn bị KILL sau ân hạn', stubborn.poll() is not None)


fake_home_dir = tempfile.TemporaryDirectory()
fake_home = Path(fake_home_dir.name)
(fake_home / '.claude').mkdir()
real_home_lookup = claude_cli._home_dir
claude_cli._home_dir = lambda: fake_home
try:
    check_credentials_guard(fake_home)
finally:
    claude_cli._home_dir = real_home_lookup
    fake_home_dir.cleanup()

if os.name == 'nt':
    print('ok   (bỏ qua phần kill - Windows dùng taskkill /T)')
else:
    check_graceful_kill()

# Wiring in the server code.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check('server có vòng vệ sĩ định kỳ', 'giu_credentials' in main_source)
cli_source = (SERVER / 'claude_cli.py').read_text(encoding='utf-8')
check(
    'Ngắt trên UI xoá luôn bản sao lưu (tôn trọng ý người dùng)',
    '_cred_bak_path().unlink' in cli_source,
)
check('mất đăng nhập thật thì log CÓ GIỜ để truy vết', 'ĐÃ ĐĂNG XUẤT' in cli_source)

if _fails:
    print(f'\nFAIL {len(_fails)} muc: ' + ', '.join(_fails))
    sys.exit(1)
print('\nOK - test_claude_khong_tu_dang_xuat: tat ca pass')
