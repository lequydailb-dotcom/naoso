"""Claude's notice "You've hit your 5-hour limit · resets 5:20pm (UTC)" and the owner's clock.

Run with: python tests/run.py plan_limit_local_time   (offline)

Before the fix no pattern matched this sentence, so chat showed the bare UTC time with no reset
card and nothing re-ran by itself. The card already turns reset_epoch into the viewer's local
time, so recognising the sentence is enough on that side. On the server, the hint now writes the
time in the zone the owner configured (localefmt.tz) instead of the machine clock, which is UTC on
most VPSes, and it adds the date whenever the reset falls on a different day.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - makes server/ importable
import os
import sys
import tempfile
import time
from datetime import datetime, timezone

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-plan-limit-clock-'))
# A typical VPS: the machine clock is UTC, the owner lives in Vietnam.
os.environ['TZ'] = 'UTC'
if hasattr(time, 'tzset'):
    time.tzset()
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import limit_learner  # noqa: E402
import localefmt  # noqa: E402
import model_limits  # noqa: E402

failed = []


def check(label, passed, note=''):
    suffix = f'  [{note}]' if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def at_utc(*fields) -> float:
    return datetime(*fields, tzinfo=timezone.utc).timestamp()


def hint_for_zone(zone, limit, now):
    localefmt._cau_hinh = lambda: {'tz': zone}
    return model_limits.subscription_blocked_hint(limit, now=now)


NOW = at_utc(2026, 11, 1, 15, 0)  # 22:00 for an owner in Vietnam
CLAUDE_NOTICE = "You've hit your 5-hour limit · resets 5:20pm (UTC)"
SMALL_TALK = 'The 5-hour window is a soft limit for most users.'

parsed = limit_learner.parse_subscription_limit(CLAUDE_NOTICE, engine_hint='claude-code', now=NOW)
check("the 5-hour 'hit your' notice is recognised", parsed is not None)
expectations = (
    ("the engine is taken from the caller's hint", lambda lim: lim.engine == 'claude-code'),
    ('the scope is the 5-hour window', lambda lim: lim.scope == '5 giờ'),
    (
        'the reset lands at 17:20 UTC on the same day',
        lambda lim: abs(lim.reset_epoch - at_utc(2026, 11, 1, 17, 20)) < 1,
    ),
)
for label, holds in expectations:
    check(label, parsed is not None and holds(parsed), repr(parsed))

check(
    'plain talk about limits is not taken for a plan limit',
    limit_learner.parse_subscription_limit(SMALL_TALK, engine_hint='codex', now=NOW) is None,
)

# For the owner in Vietnam 17:20 UTC is already 00:20 of the next day.
vietnam_hint = hint_for_zone('Asia/Ho_Chi_Minh', parsed, NOW)
check(
    "the hint follows the owner's zone and names the next day",
    '00:20 ngày 02/11' in vietnam_hint,
    vietnam_hint,
)
check("the provider's own wording stays in the hint", '5:20pm (UTC)' in vietnam_hint, vietnam_hint)

# For an owner on UTC the reset is today, so the clock alone is shown.
utc_hint = hint_for_zone('UTC', parsed, NOW)
check(
    'a reset later today shows only the clock',
    'tầm 17:20,' in utc_hint or 'tầm 17:20)' in utc_hint,
    utc_hint,
)

print()
if failed:
    print(f'FAIL: {len(failed)} check(s)')
    sys.exit(1)
print('All checks passed.')
