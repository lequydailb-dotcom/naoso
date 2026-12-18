"""The timezone is a first-class setting, not something only the datetime-vn plugin knows.

    python tests/run.py tz_setting

It used to surface only through a plugin. Now Settings and the first-run setup both have a
picker, the server refuses names it cannot load (localefmt used to fall back to UTC+7 without a
word), and the clock line in every prompt states that yesterday, tomorrow and MCP date ranges
count from the owner's date rather than the server's UTC date.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tz-')

import config as cfgmod  # noqa: E402
import context_compiler as cc  # noqa: E402
import localefmt  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def save_locale(patch):
    """POST a locale patch through the settings endpoint; returns (status, body)."""
    response = asyncio.run(main.settings_set('locale', json.dumps(patch)))
    if hasattr(response, 'body'):
        return response.status_code, json.loads(response.body)
    return 200, response


def stored_tz():
    return cfgmod.read_settings()['locale']['tz']


def read_repo(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


EM_DASH = chr(0x2014)
EN_DASH = chr(0x2013)

# 1. valid_tz accepts real IANA names and nothing else.
VALID_TZ_CASES = [
    ('a real IANA name passes', 'America/New_York', 'America/New_York'),
    ('UTC passes', 'UTC', 'UTC'),
    ('surrounding spaces are trimmed', '  Asia/Tokyo ', 'Asia/Tokyo'),
    ('a misspelt name is refused', 'Asia/Hanoi_City', ''),
    ('a path is refused', '../../etc/passwd', ''),
    ('empty is refused', '', ''),
]
for label, given, expected in VALID_TZ_CASES:
    check(label, localefmt.valid_tz(given) == expected)

# 2. Saving through /settings.
status, body = save_locale({'tz': 'America/New_York'})
check('a valid timezone saves', status == 200 and body.get('ok') is not False)
check('and is stored', stored_tz() == 'America/New_York')
check('localefmt follows at once', localefmt.ten_tz() == 'America/New_York')
check(
    '/settings reports it to the dashboard',
    main.settings_get()['locale_fmt']['tz'] == 'America/New_York',
)

status, body = save_locale({'tz': 'Mars/Olympus_Mons'})
check('an unknown timezone is refused with 400', status == 400 and body.get('ok') is False)
check('the refusal names the timezone', 'Mars/Olympus_Mons' in (body.get('error') or ''))
check('and the saved timezone is unchanged', stored_tz() == 'America/New_York')

status, body = save_locale({'tz': ''})
check('empty resets to the default', status == 200 and stored_tz() == 'Asia/Ho_Chi_Minh')

# 3. The clock line follows the saved timezone and says report dates count from it.
save_locale({'tz': 'America/Los_Angeles'})
# 03:30 UTC on 2 November 2026 is still 1 November in Los Angeles: a report has to use the
# owner's day, not the UTC one.
pinned_moment = datetime(2026, 11, 2, 3, 30, tzinfo=timezone.utc).astimezone(localefmt.tz())
clock_vi = cc.dong_ho(pinned_moment)
check('clock shows the local date, not the UTC one', '01/11/2026' in clock_vi)
check('clock names the timezone', 'America/Los_Angeles' in clock_vi and 'UTC-8' in clock_vi)
check(
    'clock says yesterday, tomorrow and MCP dates count from that date',
    'Hôm qua' in clock_vi and 'ngày mai' in clock_vi and 'MCP' in clock_vi,
)
check('no em dash in the clock line', EM_DASH not in clock_vi and EN_DASH not in clock_vi)
clock_en = cc.dong_ho(pinned_moment, lang='en')
check(
    'English clock gives the local date and the same rule',
    '01/11/2026' in clock_en and 'Yesterday, tomorrow' in clock_en,
)

live_clock = cc.dong_ho()
now_in_la = datetime.now(ZoneInfo('America/Los_Angeles'))
# A minute of slack in case the date rolls over between the two reads.
check(
    'unpinned clock uses the saved timezone',
    now_in_la.strftime('%d/%m/%Y') in live_clock
    or (now_in_la + timedelta(minutes=1)).strftime('%d/%m/%Y') in live_clock,
)

# 4. Local MCP servers receive the owner's timezone as TZ (not applicable on Windows).
import mcp_client  # noqa: E402

if os.name != 'nt':
    check(
        'a local MCP gets TZ from Settings',
        mcp_client._owner_tz_env({}) == {'TZ': 'America/Los_Angeles'},
    )
    check("a connector's own TZ wins", mcp_client._owner_tz_env({'TZ': 'UTC'}) == {})
    real_ten_tz = localefmt.ten_tz
    try:
        localefmt.ten_tz = lambda: 'Not/A_Zone'
        check('a broken setting adds no TZ at all', mcp_client._owner_tz_env({}) == {})
    finally:
        localefmt.ten_tz = real_ten_tz

# 5. The dashboard ships the pickers.
index_html = read_repo('dashboard', 'index.html')
app_js = read_repo('dashboard', 'app.js')
console_js = read_repo('dashboard', 'console.js')
check(
    'index.html loads tz-picker.js before app.js',
    0 < index_html.find('/static/tz-picker.js') < index_html.find('/static/app.js'),
)
check('the first-run setup has a timezone picker', 'id="wzTz"' in index_html)
check('the setup saves it to locale.tz', "section: 'locale'" in app_js and 'wzTz' in app_js)
check(
    'Settings has a timezone picker that saves locale.tz',
    'id="vpTz"' in console_js and "saveSetting('locale', { tz:" in console_js,
)
TZ_STRING_KEYS = (
    'settings.tz.title',
    'settings.tz.hint',
    'settings.tz.saved',
    'tz.now_there',
    'tz.group_suggested',
    'tz.group_all',
    'wz.s4',
    'wz.tz_note',
)
for lang in ('vi', 'en'):
    strings = json.loads(read_repo('dashboard', 'i18n', f'{lang}.json'))
    check(f'{lang}.json has the timezone strings', all(key in strings for key in TZ_STRING_KEYS))

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_tz_setting: all pass')
