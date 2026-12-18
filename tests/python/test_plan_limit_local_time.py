"""The plan-limit notice "You've hit your 5-hour limit · resets 5:20pm (UTC)".

    python tests/run.py plan_limit_local_time      (offline)

Until this fix the sentence matched no pattern, so the chat printed the raw UTC time with no
reset card and no automatic re-run. The reset card already converts reset_epoch to the
viewer's local time, so recognising the sentence fixes that side. The server hint now
formats the time in the owner's configured zone (localefmt.tz) rather than the OS clock
(VPSes usually run on UTC), and adds the date when the reset lands on another day.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import os
import sys
import tempfile
import time
from datetime import datetime, timezone

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-limit-tz-'))
# Reproduce the VPS situation: the OS clock runs on UTC while the owner lives in Vietnam.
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

failures = []


def check(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + (f'  [{note}]' if note and not passed else ''))
    if not passed:
        failures.append(label)


def utc_epoch(*parts) -> float:
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


def owner_timezone(name):
    localefmt._cau_hinh = lambda: {'tz': name}


NOW = utc_epoch(2026, 11, 1, 15, 0)  # 22:00 in Vietnam
NOTICE = "You've hit your 5-hour limit · resets 5:20pm (UTC)"

limit = limit_learner.parse_subscription_limit(NOTICE, engine_hint='claude-code', now=NOW)
check("5-hour 'hit your' notice is recognised", limit is not None)
check(
    "engine comes from the caller's hint",
    limit is not None and limit.engine == 'claude-code',
    repr(limit),
)
check('scope is the 5-hour window', limit is not None and limit.scope == '5 giờ', repr(limit))
check(
    'reset epoch is 17:20 UTC the same day',
    limit is not None and abs(limit.reset_epoch - utc_epoch(2026, 11, 1, 17, 20)) < 1,
    repr(limit),
)

ordinary_prose = 'The 5-hour window is a soft limit for most users.'
check(
    'ordinary prose about limits is not a plan limit',
    limit_learner.parse_subscription_limit(ordinary_prose, engine_hint='codex', now=NOW) is None,
)

# Owner in Vietnam: 17:20 UTC is 00:20 on the following day there.
owner_timezone('Asia/Ho_Chi_Minh')
hint = model_limits.subscription_blocked_hint(limit, now=NOW)
check('hint uses the configured time zone and the next-day date', '00:20 ngày 02/11' in hint, hint)
check("hint keeps the provider's own words", '5:20pm (UTC)' in hint, hint)

# Owner on UTC: the reset is the same day, so only the clock is shown.
owner_timezone('UTC')
hint = model_limits.subscription_blocked_hint(limit, now=NOW)
check('same-day reset shows the clock only', 'tầm 17:20,' in hint or 'tầm 17:20)' in hint, hint)

print()
if failures:
    print(f'FAIL: {len(failures)} check(s)')
    sys.exit(1)
print('All checks passed.')
