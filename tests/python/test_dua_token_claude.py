"""Two people sharing one Claude account no longer knock each other out of the login.

    python tests/run.py dua_token_claude

The real problem (two people on one Naota server): Naota runs several `claude` processes in
parallel on the SAME ~/.claude/.credentials.json. An OAuth refresh token can only be used once,
so when the token expires while both are chatting, the later run gets "refresh token was already
used", while the file itself stays healthy and the other person notices nothing. Exactly the
"wife gets logged out, husband carries on" picture.

Two things must hold, and they pull in OPPOSITE directions, so both are guarded:
  1. A race recognised as a race does NOT light the red "lost login" lamp and does not send the
     user off to reconnect (pressing Disconnect also deletes the credentials guard's backup,
     turning one failed turn into a REAL lost login).
  2. A REAL lost login is still caught as before. Loosening (1) so far that it swallows this case
     would hide an error the user has to act on.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import time

import claude_token_gate as gate  # noqa: E402

failures = []


def expect(name, cond, detail=''):
    note = '  [' + str(detail) + ']' if not cond and detail else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


def write_credentials(seconds_left, with_tokens=True):
    """Write a fake ~/.claude/.credentials.json in a temp HOME, expiring in `seconds_left`."""
    os.environ['HOME'] = tempfile.mkdtemp(prefix='naota-cred-')
    path = gate.duong_cred()
    path.parent.mkdir(parents=True, exist_ok=True)
    oauth = {'expiresAt': int((time.time() + seconds_left) * 1000)}
    if with_tokens:
        oauth['accessToken'] = 'sk-fake'
        oauth['refreshToken'] = 'rt-fake'
    path.write_text(json.dumps({'claudeAiOauth': oauth}), encoding='utf-8')
    return path


def queue():
    """Run the token gate once, return what it decided and how long it took."""
    started = time.time()
    decision = asyncio.run(gate.xep_hang())
    return decision, time.time() - started


# -- 1. Tell a RACE apart from a REAL lost login --
RACE_MESSAGE = (
    'Your access token could not be refreshed because your refresh token was '
    'already used. Please log out and sign in again.'
)
EXPIRED_MESSAGE = 'Failed to authenticate: OAuth session expired and could not be refreshed'

expect('nhận ra câu của cuộc đua', gate.la_loi_tranh_lam_moi(RACE_MESSAGE))
# The marker must be "already used". Matching a bare "could not be refreshed" would also swallow
# a REAL expired session (the Claude incident): the user must sign in again, yet the screen would
# say "just send the message again" and leave them stuck there forever.
expect(
    'CANARY: KHÔNG bắt nhầm mất đăng nhập thật thành cuộc đua',
    not gate.la_loi_tranh_lam_moi(EXPIRED_MESSAGE),
)
expect('chuỗi rỗng không phải cuộc đua', not gate.la_loi_tranh_lam_moi(''))

# -- 2. Reading the token expiry, surviving every kind of broken file --
write_credentials(3600)
expect('đọc được hạn token từ file', abs(gate.han_token() - (time.time() + 3600)) < 5)
expect('còn token thì biết là còn đăng nhập', gate.con_dang_nhap())

write_credentials(3600, with_tokens=False)
expect('file lành nhưng hết token thì biết là đã đăng xuất', not gate.con_dang_nhap())

gate.duong_cred().write_text('{ hỏng', encoding='utf-8')
expect('file hỏng không làm nổ, trả 0', gate.han_token() == 0.0)
expect('file hỏng thì coi như chưa đăng nhập', not gate.con_dang_nhap())

os.environ['HOME'] = tempfile.mkdtemp(prefix='naota-nohome-')
# macOS keeps the token in the Keychain, so there is NO file. With no expiry to read the gate must
# never queue, or every chat turn on a Mac would wait for nothing.
expect('CANARY: không có file (macOS) thì trả 0, không xếp hàng', gate.han_token() == 0.0)
expect('và xếp hàng trả rỗng ngay', asyncio.run(gate.xep_hang()) == '')

# -- 3. The queue gate only holds turns inside a narrow window --
write_credentials(3600)


async def do_nothing():
    return ''


# A valid token is the FAST PATH: 99.9% of chat turns, so even one extra millisecond here is a tax
# on everyone to fix a rare case. Measure against a BASELINE, not absolute milliseconds. The old
# version fixed 50ms, but `asyncio.run` alone spends tens of ms building and tearing down a loop on
# a busy CI box, so that limit measured the machine, not "did it queue". The real slow path waits
# for a token refresh, in SECONDS, so a few times the baseline separates them cleanly. The 0.5s
# floor keeps the comparison meaningful on a fast machine (baseline close to 0).
loop_started = time.time()
asyncio.run(do_nothing())
loop_baseline = time.time() - loop_started  # cost of one event loop on this machine

decision, spent = queue()
expect('token còn hạn thì không xếp hàng', decision == '', decision)
expect(
    f'và đường nhanh phải THẬT nhanh ({spent*1000:.0f}ms, nền {loop_baseline*1000:.0f}ms)',
    spent < max(loop_baseline * 5, 0.5),
    f'{spent:.3f}s',
)

write_credentials(10)  # inside the CHUAN_BI_S window
gate._MOC_DI_TRUOC = 0.0
expect('token sắp hết hạn: người đầu tiên được đi luôn', asyncio.run(gate.xep_hang()) == 'di-truoc')


async def second_arrival():
    """A second user arrives while the first is refreshing; fake that turn writing new tokens."""

    async def refresh_finishes():
        await asyncio.sleep(0.6)
        write_credentials(3600)  # the first turn writes a new expiry, the second must notice

    asyncio.ensure_future(refresh_finishes())
    return await gate.xep_hang()


waited_from = time.time()
decision = asyncio.run(second_arrival())
waited = time.time() - waited_from
expect('người tới sau CHỜ tới khi có token mới rồi mới chạy', decision == 'cho', decision)
expect('và chờ đúng lúc cần, không chờ hết trần', 0.4 < waited < gate.CHO_TOI_DA_S)

# If the leading turn dies midway (Stop, or killed by the watchdog) its hold must EXPIRE by itself.
# Without that one dead turn locks every later turn forever: a rare bug traded for a fatal one.
write_credentials(10)
gate._MOC_DI_TRUOC = time.time() - gate.GIU_TOI_DA_S - 1
expect(
    'CANARY: lượt đi trước chết thì lượt sau vẫn được đi',
    asyncio.run(gate.xep_hang()) == 'di-truoc',
)

# -- 4. The engine names the right problem, and background work moves to the next brain --
engine_source = (ROOT / 'server' / 'claude_sdk_engine.py').read_text(encoding='utf-8')
expect(
    'engine gọi cổng xếp hàng trước khi chạy claude',
    'claude_token_gate' in engine_source and 'xep_hang()' in engine_source,
)
# The condition must be RACE **AND** STILL SIGNED IN. Without the second half a machine that is
# really signed out, but happens to print "already used", is let off and the brain lamp goes quiet.
expect(
    'CANARY: chỉ tha khi file credentials VẪN còn token',
    'la_loi_tranh_lam_moi' in engine_source and 'con_dang_nhap()' in engine_source,
)
expect(
    'cuộc đua KHÔNG thắp đèn đỏ mất đăng nhập',
    'if race_only:\n            connect_health.engine_run_ok' in engine_source
    and "'dua_token': race_only" in engine_source,
)
expect('và câu trả về nói rõ phiên không mất', 'Phiên KHÔNG mất' in engine_source)

aux_source = (ROOT / 'server' / 'aux_engine.py').read_text(encoding='utf-8')
# Background work CANNOT resend, so it must still treat the turn as failed and move to the next
# brain. It reads the FLAG rather than matching text: the user-facing sentence was rewritten in
# plain Vietnamese, and a text match would break on the next rewording.
expect('việc nền nhảy mắt kế tiếp khi gặp cuộc đua', "ev.get('dua_token')" in aux_source)
expect('CANARY: đọc cờ, không khớp chữ tiếng Việt', 'Phiên KHÔNG mất' not in aux_source)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục')
    raise SystemExit(1)
print('Tất cả xanh.')
