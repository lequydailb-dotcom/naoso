"""Two people sharing one Claude account no longer knock each other out of the login.

Run with: python tests/run.py dua_token_claude

The real case (two users on one Naota server): Naota runs several `claude` processes at once on
the SAME ~/.claude/.credentials.json. An OAuth refresh token works only once, so when it expires
while both are chatting, the later run gets "refresh token was already used". The file itself is
still fine, so the other person notices nothing. That is exactly the "wife kicked out, husband
fine" picture.

Two things must hold, and they pull in OPPOSITE directions, so both are guarded:
  1. A race is recognised as a race -> NO red "login lost" light and no push to reconnect (the
     Disconnect button also wipes the credentials guard's backup, turning one failed turn into a
     REAL lost login).
  2. A REAL lost login is still caught as before. Loosening (1) until it swallows this case would
     hide an error the user has to act on.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import time

import claude_token_gate as gate  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    note = '  [' + str(detail) + ']' if not passed and detail else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


def write_credentials(seconds_left, with_tokens=True):
    """Create a fake ~/.claude/.credentials.json under a fresh temporary HOME.

    `seconds_left` is how long until the token expires.
    """
    os.environ['HOME'] = tempfile.mkdtemp(prefix='naota-cred-')
    path = gate.duong_cred()
    path.parent.mkdir(parents=True, exist_ok=True)
    oauth = {'expiresAt': int((time.time() + seconds_left) * 1000)}
    if with_tokens:
        oauth.update(accessToken='sk-fake', refreshToken='rt-fake')
    path.write_text(json.dumps({'claudeAiOauth': oauth}), encoding='utf-8')
    return path


def run(coroutine):
    return asyncio.run(coroutine)


def timed(coroutine):
    started = time.time()
    outcome = asyncio.run(coroutine)
    return outcome, time.time() - started


# Part 1: telling a RACE apart from a REAL lost login.
RACE_MESSAGE = (
    'Your access token could not be refreshed because your refresh token was '
    'already used. Please log out and sign in again.'
)
EXPIRED_MESSAGE = 'Failed to authenticate: OAuth session expired and could not be refreshed'

check('the race message is recognised', gate.la_loi_tranh_lam_moi(RACE_MESSAGE))
# The marker must be "already used". Matching plain "could not be refreshed" would also swallow a
# REAL expired session; the user must sign in again, yet the screen would say "just resend",
# leaving them stuck for good.
check(
    'CANARY: a real lost login is NOT mistaken for a race',
    not gate.la_loi_tranh_lam_moi(EXPIRED_MESSAGE),
)
check('an empty string is not a race', not gate.la_loi_tranh_lam_moi(''))

# Part 2: reading the token expiry, and surviving any kind of broken file.
write_credentials(3600)
check('the expiry is read from the file', abs(gate.han_token() - (time.time() + 3600)) < 5)
check('with a token present, the login is known to be alive', gate.con_dang_nhap())

write_credentials(3600, with_tokens=False)
check('a valid file without tokens means signed out', not gate.con_dang_nhap())

gate.duong_cred().write_text('{ hỏng', encoding='utf-8')
check('a corrupt file does not crash and gives 0', gate.han_token() == 0.0)
check('a corrupt file counts as not signed in', not gate.con_dang_nhap())

os.environ['HOME'] = tempfile.mkdtemp(prefix='naota-nohome-')
# macOS keeps the token in the Keychain, so there is NO file. When the expiry cannot be read we
# must never queue: that would make every chat turn on a Mac wait for nothing.
check('CANARY: no file (macOS) gives 0 and no queueing', gate.han_token() == 0.0)
check('and the queue returns empty at once', run(gate.xep_hang()) == '')


# Part 3: the queue only holds turns back inside a narrow window.
write_credentials(3600)


# A healthy token is the FAST PATH, 99.9% of chat turns; a single extra millisecond here taxes
# everyone to cure a rare case. It is measured against a BASELINE, not an absolute number: the
# old fixed 50 ms cap failed because `asyncio.run` alone, creating and tearing down a loop, costs
# tens of ms on a busy CI box, so the cap measured the machine rather than "did it queue". A real
# slow path waits for the token refresh, which takes SECONDS, so a few times the baseline is a
# clear divide. The 0.5 s floor keeps the comparison meaningful on a fast box (baseline ~0).
async def nothing():
    return ''


_, loop_overhead = timed(nothing())  # what creating and closing a loop costs on this machine
label, elapsed = timed(gate.xep_hang())
check('with a valid token there is no queueing', label == '', label)
check(
    f'and the fast path is REALLY fast ({elapsed * 1000:.0f}ms, baseline {loop_overhead * 1000:.0f}ms)',
    elapsed < max(loop_overhead * 5, 0.5),
    f'{elapsed:.3f}s',
)

write_credentials(10)  # inside the CHUAN_BI_S window
gate._MOC_DI_TRUOC = 0.0
check(
    'token about to expire: the first caller goes straight through',
    run(gate.xep_hang()) == 'di-truoc',
)


async def late_arrival():
    """A second caller shows up while the first is refreshing; the first then writes new tokens."""

    async def finish_refresh():
        await asyncio.sleep(0.6)
        write_credentials(
            3600
        )  # a fresh expiry from the first caller, which the second must notice

    asyncio.ensure_future(finish_refresh())
    return await gate.xep_hang()


label, waited = timed(late_arrival())
check('the late caller WAITS for the new token before running', label == 'cho', label)
check('and waits only as long as needed, not the full limit', 0.4 < waited < gate.CHO_TOI_DA_S)

# If the first turn dies midway (stopped, killed by the watchdog) its hold must EXPIRE by itself.
# Without that, one dead turn would lock every later turn forever, trading a rare bug for a fatal one.
write_credentials(10)
gate._MOC_DI_TRUOC = time.time() - gate.GIU_TOI_DA_S - 1
check(
    'CANARY: if the first turn died, the next one still gets through',
    run(gate.xep_hang()) == 'di-truoc',
)


# Part 4: the engine names the right problem, and background work falls over to the next brain.
def server_source(name):
    return (ROOT / 'server' / name).read_text(encoding='utf-8')


sdk_engine = server_source('claude_sdk_engine.py')
check(
    'the engine passes through the queue before running claude',
    'claude_token_gate' in sdk_engine and 'xep_hang()' in sdk_engine,
)
# The condition must be RACE **AND** STILL SIGNED IN. Without the second half a machine that really
# signed out but happens to print "already used" would be let off, and the brain's warning light
# would stay dark.
check(
    'CANARY: only forgiven while the credentials file STILL holds a token',
    'la_loi_tranh_lam_moi' in sdk_engine and 'con_dang_nhap()' in sdk_engine,
)
check(
    'a race does NOT light the red lost-login lamp',
    'if race_only:\n            connect_health.engine_run_ok' in sdk_engine,
)
check('and the reply states the session is not lost', 'Phiên KHÔNG mất' in sdk_engine)

aux_engine = server_source('aux_engine.py')
# Background work cannot be resent, so it must still treat this turn as failed and move to the
# next brain. It reads a FLAG rather than matching text: the user-facing sentence was rewritten
# into plain Vietnamese, and text matching would break on the next rewording.
check('background work moves on to the next brain on a race', "ev.get('dua_token')" in aux_engine)
check('CANARY: it reads the flag, not the Vietnamese text', 'Phiên KHÔNG mất' not in aux_engine)

print()
if failed_checks:
    print(f'ĐỎ {len(failed_checks)} mục')
    raise SystemExit(1)
print('Tất cả xanh.')
