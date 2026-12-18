"""Locale (time zone, currency, number format) is kept apart from language.

    python tests/run.py locale

Why apart: the two are easy to merge but really independent. Someone can read the interface in
English and ask Naota for English replies while living in Vietnam, on UTC+7 and paying in VND.
Tying them together forces a choice between understanding the words and seeing the right time.

Before this layer, UTC+7 was baked into 16 places as `timezone(timedelta(hours=7))`. Nobody
planned it: each line was the quickest answer someone wrote when they needed "what time is it".
The result was that changing the time zone in Settings did nothing, and a "7 am" reminder fired
at 7 am in Hanoi rather than where the user actually was.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import pathlib
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

import config as cfgmod
import localefmt
import cron_util
import lang_registry

_failed = []


def check(label, passed):
    print(f"       {'ok  ' if passed else 'FAIL'} {label}")
    if not passed:
        _failed.append(label)


@contextmanager
def locale_override(**fields):
    """Pretend the settings hold these locale fields. read_settings is patched; nothing is
    written to disk, and the locale cache is cleared on the way in and out."""
    real_read = cfgmod.read_settings

    def patched_read():
        settings = real_read()
        settings.setdefault('locale', {}).update(fields)
        return settings

    cfgmod.read_settings = patched_read
    localefmt._CACHE.clear()
    try:
        yield
    finally:
        cfgmod.read_settings = real_read
        localefmt._CACHE.clear()


def offset_hours():
    return localefmt.now().utcoffset().total_seconds() / 3600


def describe(expression, language=None):
    if language is None:
        return cron_util.describe_cron(expression)
    return cron_util.describe_cron(expression, language)


# == 1. The time zone comes from settings and can be changed ==
check('the default is Vietnam time', localefmt.ten_tz() == 'Asia/Ho_Chi_Minh')
check('which is exactly UTC+7', offset_hours() == 7)

with locale_override(tz='Asia/Tokyo'):
    check(
        'switching to Tokyo applies AT ONCE, no restart needed',
        localefmt.ten_tz() == 'Asia/Tokyo' and offset_hours() == 9,
    )
check('the old time zone is back after the override', localefmt.ten_tz() == 'Asia/Ho_Chi_Minh')

# Windows ships no OS time zone table. Without the tzdata package a switch to Tokyo would quietly
# stay on UTC+7, so the requirement is checked in the file itself; a Linux CI box that has the OS
# table would never notice otherwise.
requirements = (pathlib.Path(ROOT) / 'requirements.txt').read_text(encoding='utf-8')
check(
    'requirements.txt lists tzdata (Windows and slim Docker images need it to change zones)',
    re.search(r'^tzdata\b', requirements, flags=re.M) is not None,
)

with locale_override(tz='Khong/CoThat'):
    check('an unknown time zone falls back to the default instead of raising', offset_hours() == 7)


# == 2. Currency is formatted, NEVER converted ==
for label, amount, currency, expected in (
    ('VND puts the symbol AFTER the number, no decimals', 1250000, None, '1,250,000đ'),
    ('USD puts the symbol BEFORE the number, two decimals', 12.5, 'USD', '$12.50'),
    ('an unknown currency still prints, as number plus code', 99, 'JPY', '99.00 JPY'),
    ('junk input does not blow up', 'hỏng', None, '0đ'),
):
    shown = localefmt.fmt_tien(amount) if currency is None else localefmt.fmt_tien(amount, currency)
    check(label, shown == expected)

# A deliberate limit, not a gap: converting needs a REAL rate updated daily. The usage page once
# converted USD to VND with a hard coded rate and it was removed because the figure did not match
# what the user actually paid.
locale_source = pathlib.Path(SERVER, 'localefmt.py').read_text(encoding='utf-8')
check(
    'CANARY: localefmt does NOT convert currencies by itself',
    'ty_gia' not in locale_source and 'exchange' not in locale_source.lower(),
)


# == 3. Cron expressions read as words in the chosen language ==
check('Vietnamese cron text is unchanged', describe('0 7 * * *') == '7:00 mỗi ngày')
check('English cron text reads well', describe('*/30 * * * *', 'en') == 'every 30 minutes')

# Cron counts 0 as SUNDAY, while the registry's `weekdays` follows datetime.weekday() where 0 is
# MONDAY. Forget the shift and every "Monday" schedule shows as "Sunday": a silent error the user
# only notices when the job runs on the wrong day.
check('CANARY: cron 1 is MONDAY, not Sunday', 'thứ hai' in describe('0 9 * * 1').lower())
check('CANARY: cron 0 is SUNDAY', 'chủ nhật' in describe('0 9 * * 0').lower())
check(
    'and the same holds in English',
    'monday' in describe('0 9 * * 1', 'en').lower()
    and 'sunday' in describe('0 9 * * 0', 'en').lower(),
)
check(
    'a language without cron wording falls back to Vietnamese, NOT to the raw expression',
    describe('0 7 * * *', 'th') == '7:00 mỗi ngày',
)


# == 4. Guard: nobody hard codes UTC+7 again ==
# This keeps the 16 cleaned up places from growing back the next time someone needs the time
# in a hurry.
HARD_CODED_UTC7 = re.compile(r'timezone\(\s*timedelta\(\s*hours\s*=\s*7\s*\)\s*\)')
ALLOWED_FILES = {
    'server/localefmt.py',  # this is where the default is declared
    'system/plugins/naota-schedule/plugin.py',  # fallback for runs outside the server process
    'system/plugins/datetime-vn/plugin.py',  # same reason
}


def hard_coded_spots():
    root = pathlib.Path(ROOT)
    found = []
    for path in sorted(root.glob('server/**/*.py')) + sorted(root.glob('system/**/*.py')):
        relative = path.relative_to(ROOT).as_posix()
        if relative in ALLOWED_FILES or '__pycache__' in relative:
            continue
        lines = path.read_text(encoding='utf-8', errors='replace').split('\n')
        for number, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith('#') or stripped.startswith('*'):
                continue
            # Text inside backticks is documentation, not code.
            if HARD_CODED_UTC7.search(re.sub(r'`[^`]*`', '', line)):
                found.append(f'{relative}:{number}')
    return found


offenders = hard_coded_spots()
check('CANARY: no hard coded UTC+7 is left outside the default', not offenders)
if offenders:
    print('              ' + ', '.join(offenders[:6]))


# == 5. The locale bundle sent to the dashboard ==
bundle = localefmt.cho_giao_dien()
check(
    'the bundle has every field the dashboard needs',
    {'tz', 'currency', 'number_locale', 'utc_offset_minutes'} <= set(bundle),
)
ui_language = (cfgmod.read_settings().get('locale') or {}).get('ui_lang') or 'vi'
check(
    'the number locale comes from the language registry',
    bundle['number_locale'] == lang_registry.get(ui_language).number_locale,
)

with locale_override(ui_lang='en', tz='Asia/Ho_Chi_Minh'):
    english_ui = localefmt.cho_giao_dien()
    check(
        'an English interface keeps the Vietnam time zone',
        english_ui['number_locale'] == 'en-US'
        and english_ui['tz'] == 'Asia/Ho_Chi_Minh'
        and english_ui['utc_offset_minutes'] == 420,
    )

print()
if _failed:
    print(f'ĐỎ {len(_failed)} mục: ' + '; '.join(_failed[:4]))
    sys.exit(1)
print('Tất cả xanh.')
