"""Switching the Main Model must NOT make Claude look signed out.

    python tests/run.py claude_auth_khong_mat      (no network, no claude install needed)

The bug: switch the Main Model to Antigravity and back, and the **Anthropic OAuth (Claude Code)**
card showed "○ Chưa đăng nhập" with a sign-in button, so the owner went and reconnected Claude
although the account had lost nothing.

The root cause mixed up two different things. `auth_status()` runs `claude auth status --json`,
a Node process that costs about a second. Changing model redraws the Models page while `agy models`
and /provider/models spawn child processes of their own. On a small machine that query ran past 25
seconds and raised TimeoutExpired, and the old code returned `connected: False` for it, exactly
what it returns when the CLI truly says "not signed in". The card draws from `connected`, so out
came the sign-in button.

The two must stay apart, and that is all this file is about:

  - `connected: False`  = the CLI SAYS not signed in  -> showing the sign-in button is right.
  - `unknown: True`     = the question could not be asked -> nothing is known, never say "not signed in".

Two more things make that case rarer: the answer is remembered for 90 seconds (no process per page
draw), and a failed query hands back the remembered answer marked `stale` instead of a guess.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import subprocess
import sys
import tempfile
import types

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-cauth-')

import claude_cli  # noqa: E402

broken = []


def check(name, cond, more=''):
    shown = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        broken.append(name)


def finished_run(stdout):
    return types.SimpleNamespace(stdout=stdout, stderr='', returncode=0)


spawns = [0]


def signed_in(*_args, **_kwargs):
    spawns[0] += 1
    return finished_run('{"loggedIn": true, "email": "ai@do.com", "subscriptionType": "max"}')


def times_out(*_args, **_kwargs):
    spawns[0] += 1
    raise subprocess.TimeoutExpired(cmd='claude', timeout=25)


def signed_out(*_args, **_kwargs):
    spawns[0] += 1
    return finished_run('{"loggedIn": false}')


def answer_with(fake_run):
    claude_cli.subprocess.run = fake_run


status = claude_cli.auth_status
forget = claude_cli.auth_quen_cache


real_find, real_run = claude_cli.find_claude_cli, claude_cli.subprocess.run
claude_cli.find_claude_cli = lambda: '/usr/bin/claude'

try:
    # --- 1. a readable answer is reported as is, and REMEMBERED
    forget()
    answer_with(signed_in)
    spawns[0] = 0
    first = status()
    check('đăng nhập rồi thì báo đã kết nối', first.get('connected') is True, first)
    status()
    status()
    check(
        'CANARY: hỏi thêm hai lần nữa KHÔNG đẻ thêm tiến trình nào (nhớ 90 giây)',
        spawns[0] == 1,
        spawns[0],
    )
    check('và bản nhớ không tự dán nhãn cũ khi còn hạn', 'stale' not in status())

    # --- 2. the query FAILS after an earlier success -> keep the old state, never invent "signed out"
    answer_with(times_out)
    after_timeout = status(bo_qua_cache=True)
    check(
        'CANARY: hết giờ mà trước đó đang đăng nhập -> VẪN báo đã kết nối, không đá người '
        'dùng về màn đăng nhập',
        after_timeout.get('connected') is True,
        after_timeout,
    )
    check(
        'và nói rõ đây là trạng thái lần trước', after_timeout.get('stale') is True, after_timeout
    )
    check(
        'kèm lý do thật để còn tra', 'Timeout' in str(after_timeout.get('error', '')), after_timeout
    )

    # --- 3. the query fails and NOTHING was ever learned -> 'unknown', never "not signed in"
    forget()
    answer_with(times_out)
    never_known = status()
    check(
        "CANARY: không hỏi được -> unknown=True, KHÁC hẳn 'chưa đăng nhập'",
        never_known.get('unknown') is True and never_known.get('connected') is False,
        never_known,
    )

    # --- 4. the CLI really says not signed in -> must NOT be marked unknown
    forget()
    answer_with(signed_out)
    told_out = status()
    check(
        'CANARY: CLI nói chưa đăng nhập -> connected=False mà KHÔNG unknown (chỗ này phải '
        'bày nút đăng nhập thật)',
        told_out.get('connected') is False and not told_out.get('unknown'),
        told_out,
    )

    # --- 5. signing in or out forgets the remembered answer at once
    answer_with(signed_in)
    status()
    forget()
    spawns[0] = 0
    status()
    check('quên bản nhớ thì lượt sau hỏi lại CLI thật', spawns[0] == 1, spawns[0])
finally:
    claude_cli.find_claude_cli = real_find
    claude_cli.subprocess.run = real_run
    forget()

# --- wired into the server and the page?
main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check('endpoint có đường ép hỏi lại CLI', 'bo_qua_cache=bool(refresh)' in main_src)
check(
    'ngắt xong quên bản nhớ ngay',
    'auth_quen_cache()' in (ROOT / 'server' / 'claude_cli.py').read_text(encoding='utf-8'),
)

console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
vi_words = (ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8')


def calls_t(key):
    return re.search(r't\([\'"]' + re.escape(key) + r'[\'"]\)', console_js)


check(
    "CANARY: thẻ vẽ RIÊNG trạng thái chưa kiểm được, không gộp vào 'chưa đăng nhập'",
    'd.unknown' in console_js
    and calls_t('models.st_unknown')
    and 'Chưa kiểm được trạng thái' in vi_words,
)
check(
    'và nói thẳng là KHÔNG có nghĩa bị đăng xuất',
    calls_t('models.cli_unk2') and 'Không có nghĩa là bạn bị' in vi_words,
)
check(
    'nút Kiểm tra lại ép hỏi lại CLI chứ không đọc bản nhớ',
    'refreshClaudeCard(el, true)' in console_js,
)
check(
    'đang kết nối mà hỏi lại hỏng thì thẻ nói rõ đang hiện trạng thái cũ', 'd.stale' in console_js
)

print()
if broken:
    print(f'{len(broken)} test HỎNG: ' + ', '.join(broken))
    sys.exit(1)
print('Tất cả test claude_auth_khong_mat đã qua.')
