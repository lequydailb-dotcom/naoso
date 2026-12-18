"""The learning log must list the NEWEST entry first, within a single day too.

    python tests/run.py nhat_ky_hoc_moi_truoc

The bug: the log was out of time order, showing 08-31 06:13 -> 06:58 -> 07:02 ->
... and only then 08-30.

The cause: `learn_log` sorted the FILES newest first (one file per day) but kept
the order inside each file, while `_log` APPENDS, so inside one day the oldest
came first again. The function's docstring promised "newest first", which was
only half true.

Why this matters beyond looks: one day brings 100-200 entries and the dashboard
shows 10 per page, so the newest entry ended up somewhere in the middle of twenty
pages. People open the log precisely to see what Naota just learned and whether a
background model run failed; the entry they always want is the newest, and it
was the hardest one to find."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

import learn  # noqa: E402

failures = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note) + ']') if not passed and note else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


stamp_of = learn._moc_log
DASH = ' \u2014 '  # the separator real log headers use after the source name

# ---- Reading the timestamp at the head of an entry ----
expect(
    'đọc được mốc thời gian chuẩn',
    stamp_of('## [2026-08-31 06:13] learn' + DASH + 'auto') == '2026-08-31 06:13',
)
expect(
    'chấp cả dạng có chữ T ngăn ngày với giờ',
    stamp_of('## [2026-08-31T06:13] learn') == '2026-08-31 06:13',
)
# A malformed entry jumping to the top would take the exact spot the user is looking at.
expect(
    'CANARY: mục hỏng định dạng trả chuỗi rỗng để rơi xuống ĐÁY',
    stamp_of('rác không đúng khuôn') == '',
)
expect('thiếu dấu ngoặc cũng coi là hỏng', stamp_of('## 2026-08-31 06:13 learn') == '')


# ---- Sorting: the exact scene from the user's screenshot ----
def entry(stamp, source='auto'):
    return f'## [{stamp}] learn{DASH}{source}\nĐã học.'


SCREENSHOT_ORDER = [
    entry('2026-08-31 06:13'),
    entry('2026-08-31 06:58'),
    entry('2026-08-31 07:02'),
    entry('2026-08-31 07:10'),
    entry('2026-08-30 07:31', 'không parse được manifest'),
]
newest_first = sorted(SCREENSHOT_ORDER, key=stamp_of, reverse=True)
stamps = [stamp_of(e) for e in newest_first]
expect('mục mới nhất lên đầu', stamps[0] == '2026-08-31 07:10', newest_first[0][:30])
expect('và cũ nhất xuống cuối', stamps[-1] == '2026-08-30 07:31')
expect(
    'giảm dần suốt danh sách',
    all(earlier >= later for earlier, later in zip(stamps, stamps[1:])),
    stamps,
)
# Newest first INSIDE one day as well: the half the old code got wrong.
same_day = [stamp_of(e) for e in newest_first if e.startswith('## [2026-08-31')]
expect('CANARY: trong cùng một ngày cũng mới trước', same_day[0] > same_day[-1], same_day)
expect(
    'mục hỏng nằm cuối, không chiếm chỗ mới nhất',
    sorted(SCREENSHOT_ORDER + ['hỏng'], key=stamp_of, reverse=True)[-1] == 'hỏng',
)

# ---- The real log reader actually sorts ----
learn_src = (ROOT / 'server' / 'learn.py').read_text(encoding='utf-8')
expect(
    'learn_log sắp theo dấu thời gian chứ không tin thứ tự file',
    'entries.sort(key=_moc_log, reverse=True)' in learn_src,
)
# The old docstring promised "newest first" while the code only half delivered. The promise
# stays, now with code behind it.
expect('và docstring vẫn hứa mới nhất trước', 'mới nhất trước' in learn_src)

print('')
if failures:
    print(f'ĐỎ {len(failures)} mục')
    sys.exit(1)
print('Tất cả xanh.')
