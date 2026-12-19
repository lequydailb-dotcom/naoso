"""An idle Zalo bot must show a clean card and keep listening.

    python tests/run.py zalo_ranh      (offline, Zalo is faked)

Seen on the "Naota An" bot card: a red **Lỗi** dot with a grey box reading only
"Request timeout", while the bot itself was alive and had answered a message.

Root cause: Zalo's `getUpdates` does not behave like Telegram's. When the long-poll window
closes with nothing to deliver, Telegram says `ok: true` with an empty list, while Zalo says
`ok: false` with `description: "Request timeout"`. That is the normal heartbeat of an idle bot.

Treating it as a failure cost two things:

1. **A lying card.** Idle is where a support bot spends most of its life, so the card was red
   nearly all the time, and a genuine breakage would blend right in.
2. **Ten deaf seconds per round.** The failure branch slept 10 s before polling again, so a
   message arriving in that window waited for the next round.

The hard part is not spotting the word "timeout" but refusing to swallow a real fault: when
the Naota server itself loses the network, the exception text says timeout too. What tells
them apart is who spoke: Zalo answers with a JSON body, a local outage only raises.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-zaloranh-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import zalo_bot  # noqa: E402
from zalo_bot import ZaloBot, _la_het_gio_cho  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def zalo_error(description, code=None, **extra):
    """Build an `ok: false` getUpdates reply, optionally carrying an error code."""
    reply = {'ok': False, 'description': description, **extra}
    if code is not None:
        reply['error_code'] = code
    return reply


# ------------------------------------------------------------
# Part 1: telling "nothing arrived" apart from "something broke"
# ------------------------------------------------------------
IDLE_REPLIES = [
    ('Zalo replied Request timeout -> idle beat', zalo_error('Request timeout')),
    ('letter case does not matter', zalo_error('REQUEST TIMEOUT')),
]
for label, reply in IDLE_REPLIES:
    check(label, _la_het_gio_cho(reply) is True)

# The single most important boundary here. `_api` tags dicts it builds from an exception with
# `loi_mang`; without that tag a server that lost its connection would look idle forever.
check(
    'CANARY: our own network outage -> NOT an idle beat',
    _la_het_gio_cho(zalo_error('ReadTimeout: quá lâu', loi_mang=True)) is False,
)
for code in (401, 403, 404, 429):
    check(
        f'code {code} -> real error whatever the text says',
        _la_het_gio_cho(zalo_error('Request timeout', code)) is False,
    )
for description in ('Unauthorized', 'Bot not found', ''):
    check(
        f"'{description or '(empty)'}' -> real error",
        _la_het_gio_cho(zalo_error(description)) is False,
    )

# The first draft of the fix rejected ANY reply with an `error_code`, guessing that Zalo's idle
# beat never carries one. Zalo documents nothing about it, and guessing wrong that way makes the
# fix silently inert: the owner sees the same red card and no clue why.
for code in (408, 504):
    check(
        f'timeout code {code} with timeout text -> still idle',
        _la_het_gio_cho(zalo_error('Request timeout', code)) is True,
    )
check(
    'an unrelated code -> do not guess idle',
    _la_het_gio_cho(zalo_error('Request timeout', 500)) is False,
)

# The helper above is only right on paper unless `_api` really adds the tag.
bot_source = (ROOT / 'server' / 'zalo_bot.py').read_text(encoding='utf-8')
check('CANARY: _api tags the exception branch with loi_mang', "'loi_mang': True}" in bot_source)


# ------------------------------------------------------------
# Part 2: the real loop, idle means a clean card and an instant re-poll
# ------------------------------------------------------------
def fresh_bot():
    bot = ZaloBot('TOKEN', '', lambda *a, **kw: None)
    bot.status = 'polling'
    return bot


async def run_one_round(bot, scripted_reply):
    """Drive exactly ONE round of `_loop` with a canned getUpdates reply; return the sleeps.

    `_loop` polls once to drain any backlog before the real loop starts. Only the second poll
    gets the scripted reply, and it also flags the bot to stop right after that round.
    """
    poll_count = 0

    async def fake_api(client, method, **payload):
        nonlocal poll_count
        if method != 'getUpdates':
            return {'ok': True, 'result': []}
        poll_count += 1
        if poll_count == 1:
            return {'ok': True, 'result': []}  # backlog drain
        bot._stop = True
        return scripted_reply

    async def identity_ok(*a, **kw):
        return True

    sleeps = []

    async def record_sleep(seconds, *a, **kw):
        sleeps.append(seconds)

    bot._api = fake_api
    bot._hoi_danh_tinh = identity_ok
    bot._boc_su_kien = lambda d: []
    real_sleep = zalo_bot.asyncio.sleep
    zalo_bot.asyncio.sleep = record_sleep
    try:
        await bot._loop()
    finally:
        zalo_bot.asyncio.sleep = real_sleep
    return sleeps


def run_rounds(bot, replies):
    """Feed several rounds in a row to the same bot, as a long-running poller would see them."""
    for reply in replies:
        bot._stop = False
        asyncio.run(run_one_round(bot, reply))


# Idle beat: the card is clean and there is no 10-second nap.
idle_bot = fresh_bot()
idle_bot.last_error = 'lỗi từ vòng trước'
idle_sleeps = asyncio.run(run_one_round(idle_bot, zalo_error('Request timeout')))
check('idle: status stays polling', idle_bot.status == 'polling')
check('idle: no error line on the card', idle_bot.last_error == '')
check(
    'idle: the stale error is wiped (this round proves the path is open)',
    'lỗi từ vòng trước' not in idle_bot.last_error,
)
check(
    'CANARY: idle never sleeps 10 s (a deaf bot every round was the original bug)',
    all(s < 10 for s in idle_sleeps),
)

# Real errors keep their old behaviour: relaxing for idle must not mute them.
auth_bot = fresh_bot()
auth_sleeps = asyncio.run(run_one_round(auth_bot, zalo_error('Unauthorized', 401)))
check('CANARY: a real error still turns the card red', auth_bot.status == 'error')
check('the real error keeps its reason', 'Unauthorized' in auth_bot.last_error)
check('a real error still waits a long beat before retrying', any(s >= 10 for s in auth_sleeps))

throttled_bot = fresh_bot()
throttled_sleeps = asyncio.run(run_one_round(throttled_bot, zalo_error('Too many requests', 429)))
check('Zalo 429 still backs off a full 60 s', any(s >= 60 for s in throttled_sleeps))

# If Zalo answers almost instantly (ignoring `timeout`), the loop must slow itself down, or it
# would hammer the API several times a second and earn a real 429, recreating the bug above.
check(
    'an instant Zalo reply is still followed by a short pause', any(0 < s <= 5 for s in idle_sleeps)
)


# ------------------------------------------------------------
# Part 3: unexplained breaks only turn the card red when they repeat
# ------------------------------------------------------------
# One broken round is a network hiccup, not something the owner needs to act on. Going red for
# it would cheapen the card exactly the way going red on every idle round did.
UNKNOWN_FAILURE = zalo_error('Internal error', 500)

single_break_bot = fresh_bot()
asyncio.run(run_one_round(single_break_bot, UNKNOWN_FAILURE))
check('first unexplained break -> card NOT red yet', single_break_bot.status == 'polling')
check('and nothing pinned to the card', single_break_bot.last_error == '')

repeated_break_bot = fresh_bot()
run_rounds(repeated_break_bot, [UNKNOWN_FAILURE] * 3)
check('3 breaks IN A ROW -> card red', repeated_break_bot.status == 'error')
check('the card says how many rounds failed in a row', 'liên tiếp' in repeated_break_bot.last_error)
check('the original reason is quoted', 'Internal error' in repeated_break_bot.last_error)

# A good round resets the counter: two breaks an hour apart are not an outage.
recovered_bot = fresh_bot()
run_rounds(recovered_bot, [UNKNOWN_FAILURE, UNKNOWN_FAILURE, {'ok': True, 'result': []}])
check('a good round resets the break counter', recovered_bot._gay_lien_tiep == 0)
run_rounds(recovered_bot, [UNKNOWN_FAILURE])
check('so the next break starts counting again, card not red', recovered_bot.status == 'polling')

# The idle beat also resets it, since it too proves the path is open.
idle_reset_bot = fresh_bot()
run_rounds(idle_reset_bot, [UNKNOWN_FAILURE, UNKNOWN_FAILURE, zalo_error('Request timeout')])
check('an idle beat also resets the break counter', idle_reset_bot._gay_lien_tiep == 0)

check('no em dash in the source (CLAUDE.md rule)', '\u2014' not in bot_source)

if failures:
    raise SystemExit(f'\nFAIL - test_zalo_ranh_khong_phai_loi: {len(failures)} lỗi')
print('\nOK - test_zalo_ranh_khong_phai_loi: tất cả pass')
