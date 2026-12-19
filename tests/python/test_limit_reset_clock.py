"""Plan limits whose reset is given as a time of day.

Claude Pro says "You've hit your limit · resets 1:50am (Asia/Bangkok)". Naota used to understand
only delays such as "resets in 2 hours", so the card claimed the provider gave no reopening time
and nothing was scheduled to retry. Now the time is read in the zone named in parentheses (via
zoneinfo), or in local time when no zone is named, and the reset is the next time that clock
time comes round.

Run directly:
    python tests/python/test_limit_reset_clock.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path, see _paths.py)
import os
import sys
import time
from datetime import datetime, timezone

# Fix local time for the samples that name no zone. Windows has no tzset; there the expected
# values are worked out from the machine's own local time instead, so they still agree.
os.environ['TZ'] = 'Asia/Ho_Chi_Minh'
if hasattr(time, 'tzset'):
    time.tzset()

import limit_learner  # noqa: E402
import limit_resume  # noqa: E402
import model_limits  # noqa: E402

CUSTOMER_NOTICE = "You've hit your limit · resets 1:50am (Asia/Bangkok)"
failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def utc(*parts) -> float:
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


def local(*parts) -> float:
    """Epoch of a naive datetime, i.e. this machine's local time, the same rule the parser uses."""
    return datetime(*parts).timestamp()


NOW = utc(2026, 10, 22, 18, 0)  # 01:00 on 23 October in Bangkok, which is UTC+7
reset_at = limit_learner._reset_clock_epoch


def expect_reset(name, notice, expected, now=NOW):
    check(name, reset_at(notice, now) == expected)


def the_customer_sample():
    expect_reset(
        'customer sample: 1:50am Bangkok, 50 minutes later',
        CUSTOMER_NOTICE,
        utc(2026, 10, 22, 18, 50),
    )
    expect_reset(
        "customer sample after 1:50 Bangkok: tomorrow's 1:50",
        CUSTOMER_NOTICE,
        utc(2026, 10, 23, 18, 50),
        now=utc(2026, 10, 22, 19, 0),
    )
    limit = limit_learner.parse_subscription_limit(
        CUSTOMER_NOTICE, engine_hint='claude-code', now=NOW
    )
    found = limit is not None
    check('customer sample is a subscription limit', found and limit.engine == 'claude-code')
    check(
        "customer sample has a reset time (not 'unknown')",
        found and limit.reset_epoch == utc(2026, 10, 22, 18, 50),
    )
    check(
        "customer sample keeps the provider's words",
        found and limit.reset_text == 'resets 1:50am (Asia/Bangkok)',
    )
    return limit


# (check name, notice, expected reset) read at NOW
OTHER_WORDINGS = (
    ('12pm (UTC)', "You've hit your session limit · resets 12pm (UTC)", utc(2026, 10, 23, 12, 0)),
    (
        'reset at 5pm (America/New_York), DST-aware',
        'Your limit will reset at 5pm (America/New_York).',
        utc(2026, 10, 22, 21, 0),
    ),
    ('a.m. with dots', 'resets 9:05 a.m. (UTC)', utc(2026, 10, 23, 9, 5)),
    ('midnight (UTC)', 'resets midnight (UTC)', utc(2026, 10, 23, 0, 0)),
    (
        'weekly form with a date',
        'Weekly limit reached ∙ resets Oct 24, 1am (UTC)',
        utc(2026, 10, 24, 1, 0),
    ),
    ('a past date means next year', 'resets Jan 2 at 3pm (UTC)', utc(2027, 1, 2, 15, 0)),
    ('GMT+7 offset form', 'resets 1:50am (GMT+7)', utc(2026, 10, 22, 18, 50)),
)


def dates_with_a_year():
    # Issue 1334: the ChatGPT plan adds the year when the reset is days off. The year was not
    # accepted, the sentence matched nothing, and the reset showed as unknown (reset_epoch 0).
    notice = "You've hit your usage limit. try again at Nov 13th, 2026 3:32 PM."
    expect_reset('a year after the day is read', notice, local(2026, 11, 13, 15, 32))
    limit = limit_learner.parse_subscription_limit(notice, engine_hint='codex', now=NOW)
    check(
        "the dated notice has a reset time (not 'unknown')",
        limit is not None
        and limit.engine == 'codex'
        and limit.reset_epoch == local(2026, 11, 13, 15, 32),
    )
    for name, text, expected in (
        (
            'the same notice without the year reads as before',
            "You've hit your usage limit. try again at Nov 13th 3:32 PM.",
            local(2026, 11, 13, 15, 32),
        ),
        ("year, then 'at', then a tz", 'resets Jan 2, 2027 at 3pm (UTC)', utc(2027, 1, 2, 15, 0)),
        ('year without a comma', 'resets Oct 24 2026 1am (UTC)', utc(2026, 10, 24, 1, 0)),
        (
            "the stated year wins over 'the next occurrence'",
            'resets Nov 13, 2027 1am (UTC)',
            utc(2027, 11, 13, 1, 0),
        ),
        (
            'a stated year is never rolled forward: a dated time already past is unknown',
            'try again at Oct 1st, 2026 3:32 PM',
            0.0,
        ),
        ('Feb 30 with a year is rejected, not guessed', 'resets Feb 30, 2027 1am (UTC)', 0.0),
    ):
        expect_reset(name, text, expected)


def no_zone_means_local_time():
    half_past_midnight = local(2026, 10, 23, 0, 30)
    expect_reset(
        '1am, no tz: local, later tonight',
        'resets 1am',
        local(2026, 10, 23, 1, 0),
        now=half_past_midnight,
    )
    expect_reset(
        '13:50, no tz: local, today',
        '5-hour limit reached ∙ resets 13:50',
        local(2026, 10, 23, 13, 50),
        now=half_past_midnight,
    )
    expect_reset(
        '1am, no tz, already past: tomorrow',
        'resets 1am',
        local(2026, 10, 24, 1, 0),
        now=local(2026, 10, 23, 2, 0),
    )
    expect_reset(
        'unknown tz name falls back to local time',
        'resets 1am (Mars/Olympus)',
        local(2026, 10, 23, 1, 0),
        now=half_past_midnight,
    )


def things_that_are_not_clock_times():
    for name, text in (
        ("'resets 5 hours' is not a clock time", 'resets 5 hours'),
        (
            "'reset your API key' is not a clock time",
            'Please reset your API key at console.anthropic.com',
        ),
        ('13pm is rejected', 'resets 13pm'),
        ('25:00 is rejected', 'resets 25:00'),
        ('Feb 30 is rejected, not guessed', 'resets Feb 30, 1am (UTC)'),
    ):
        expect_reset(name, text, 0.0)
    delayed = limit_learner.parse_subscription_limit(
        'Claude usage limit reached. Try again in 2 hours 15 minutes', now=NOW
    )
    check(
        'delay form still wins',
        delayed is not None and delayed.reset_epoch == NOW + 2 * 3600 + 15 * 60,
    )


def what_the_owner_sees(limit):
    registry = limit_resume.LimitResumeRegistry()

    async def resume_nothing(attempt):
        return None

    card = registry.schedule(
        's1', limit.reset_epoch, resume_nothing, engine=limit.engine, now=NOW, auto_default=False
    )
    check(
        "the resume card no longer reports 'no_reset'",
        card.reason != 'no_reset' and card.resume_at == limit.reset_epoch,
    )
    registry.cancel('s1')
    hint = model_limits.subscription_blocked_hint(limit, now=NOW)
    check(
        "the hint gives the wait and keeps the provider's tz",
        '50 phút' in hint and 'Asia/Bangkok' in hint and 'không nói lúc nào' not in hint,
    )


customer_limit = the_customer_sample()
for wording_name, wording, wording_reset in OTHER_WORDINGS:
    expect_reset(wording_name, wording, wording_reset)
dates_with_a_year()
no_zone_means_local_time()
things_that_are_not_clock_times()
what_the_owner_sees(customer_limit)

if failures:
    print(f'\nFAIL - test_limit_reset_clock: {len(failures)} failed: {failures}')
    sys.exit(1)
print('\nOK - test_limit_reset_clock: all pass')
