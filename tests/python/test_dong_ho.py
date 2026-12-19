"""Naota must always know the current time, on every path, the tool-less shortcut included.

Run with: python tests/run.py dong_ho

The real bug: asked "giờ Việt Nam là mấy giờ", Naota replied that its MCP server had lost the
connection and it would call naota_now once reconnected. No server was down. That turn had taken
the shortcut of the Super-saver level, and the shortcut sends a capsule with no tools at all,
which is exactly where its saving comes from. With neither a clock nor a tool, the model did the
worst possible thing and made up a plausible excuse.

The question filter does catch "bây giờ", "hôm nay" and similar words, but keyword blocking is a
chase that never ends, and "giờ Việt Nam là mấy giờ" slipped through just like that. The fix is
at the root: every prompt Naota sends carries one line with the real time. About 30 tokens buys
the removal of every opening for invention.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import re  # noqa: F401
import sys
import tempfile
from datetime import datetime, timedelta, timezone

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-dongho-')

import context_compiler as cc  # noqa: E402
import main  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


VIETNAM = timezone(timedelta(hours=7))

# Part 1: the clock line says what it has to say.
monday_evening = datetime(2026, 8, 3, 21, 34, tzinfo=VIETNAM)
line = cc.dong_ho(monday_evening)
check('hour and minute are shown', '21:34' in line)
check('the weekday is written in Vietnamese', 'Thứ Hai' in line)
check('the date uses the Vietnamese day/month/year order', '03/08/2026' in line)
check('the UTC offset is stated', 'UTC+7' in line)
check('the configured time zone name is stated too', 'Asia/Ho_Chi_Minh' in line)
check('no em dash in the line', '\u2014' not in line)
# Saying outright that no tool is needed stops the model from hunting for one and then
# reporting that it is missing.
check('the line says no tool call is needed', 'không cần gọi tool' in line)

# The zone is a fixed UTC+7 and never the server's local zone: a VPS usually runs on UTC.
from_utc = datetime(2026, 8, 3, 14, 34, tzinfo=timezone.utc).astimezone(VIETNAM)
check('14:34 UTC reads as 21:34 Vietnam time', '21:34' in cc.dong_ho(from_utc))

# Without a pinned moment it must be the actual run time, not a constant someone forgot.
live_line = cc.dong_ho()
now = datetime.now(VIETNAM)
next_minute = now + timedelta(minutes=1)
check('unpinned, the date is today', now.strftime('%d/%m/%Y') in live_line)
check(
    'unpinned, the time is now',
    now.strftime('%H:%M') in live_line or next_minute.strftime('%H:%M') in live_line,
)

# Part 2: the SHORTCUT capsule carries the time. This is where the real bug lived.
from capability_registry import CapabilityRegistry  # noqa: E402

registry = CapabilityRegistry(tempfile.mkdtemp(prefix='naota-dongho-reg-'))
registry.refresh_tools('brain-a', [], {})
registry.refresh_model_profile('groq', 'model-a', 'api', True, {'observed': True})
request = cc.CompileRequest(
    task_id='t1',
    step_id='s1',
    objective='giờ Việt Nam là mấy giờ',
    brain='brain-a',
    channel='dashboard',
    provider='groq',
    model='model-a',
    model_kind='api',
)
compiled = cc.ContextCompiler(registry).compile_shadow(request, {'selected': []})
capsule = compiled.capsule
check('the capsule compiles', compiled.status == 'compiled')
check('the capsule takes the shortcut', capsule.path == 'fast')
system_text = capsule.rendered_request['messages'][0]['content']
# The zone label now comes from settings (e.g. "Asia/Ho_Chi_Minh (UTC+7)") rather than a fixed
# "Việt Nam": if the owner changed zones, claiming Vietnam time would be wrong in a way nobody
# would suspect because the digits look right. So the test keys on the OFFSET, always present.
check('CANARY: the shortcut capsule DOES carry the time', 'UTC+7' in system_text)
check(
    'the time is a REQUIRED item with its own source-map name',
    'time' in (capsule.source_map or {}),
)
# By design the shortcut exposes no tools, which is precisely why the time must be preloaded.
check('and indeed there is no tool to call', capsule.capabilities == ())

# Part 3: the FULL path has it as well, or toggling the saver would give two behaviours.
full_prompt = main.build_system_prompt('brain')
check('the full prompt carries the time too', 'UTC+7' in full_prompt)
check('that block has an easy-to-spot heading', 'BÂY GIỜ' in full_prompt)

# Part 4: the savings estimate COUNTS the clock line.
# Otherwise the page boasts a larger saving than real. Small, but it is exactly the kind of silent
# error the whole page exists to prevent.


def capsule_tokens(estimate):
    return ((estimate.get('muc') or {}).get('max') or {}).get('token_moi_request')


real_clock = cc.dong_ho
try:
    baseline_estimate = asyncio.run(main._uoc_tinh_tiet_kiem('brain'))
    # The stub must accept `lang` (added when the clock learned other languages); otherwise
    # the real call raises TypeError and the test would be measuring the error branch.
    cc.dong_ho = lambda now=None, lang='': 'X' * 30000
    padded_estimate = asyncio.run(main._uoc_tinh_tiet_kiem('brain'))
finally:
    cc.dong_ho = real_clock
baseline_tokens = capsule_tokens(baseline_estimate)
padded_tokens = capsule_tokens(padded_estimate)
check('the estimate measures the capsule', isinstance(baseline_tokens, int) and baseline_tokens > 0)
check(
    'CANARY: the clock line is counted in the estimated capsule',
    isinstance(padded_tokens, int) and padded_tokens > baseline_tokens + 9000,
)

print()
if failed_checks:
    print(f'THẤT BẠI {len(failed_checks)}: {failed_checks}')
    sys.exit(1)
print('OK - test_dong_ho: tất cả pass')
