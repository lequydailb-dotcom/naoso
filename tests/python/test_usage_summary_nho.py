"""usage_index.summary() is cached against a fingerprint of the index.

    python tests/run.py usage_summary_nho     (no network)

Background: opening the Usage page computes summary(this_month) three times over:
/usage/summary, /usage/insights (which calls summary inside) and /usage/tong-quan, three
threads fighting over one Python core. Measured on 15 thousand rows: 0.05 s per call alone,
0.7-1.7 s for the whole page together. summary() now remembers its result per period plus
index-file fingerprint.

A cache that goes wrong quietly serves OLD numbers, so this file pins exactly these points:
  - asking again with an unchanged index does not recompute and matches a direct computation;
  - new rows in the index trigger a recompute at once, without waiting for expiry;
  - a caller editing the returned result does not taint the next call;
  - several threads asking for the same period compute it only once.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sys
import tempfile
import threading

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-usagenho-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import usage_index as u  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


TODAY = u._today_local().isoformat()
INSERT_ROW = (
    'INSERT INTO file_daily(path,day,provider,source,activity,model,project,'
    'input,output,cache_read,cache_create) VALUES(?,?,?,?,?,?,?,?,?,?,?)'
)


def add_usage_rows(count, path_prefix='/p/a'):
    """Write `count` rows for today, each worth 100 input + 50 output tokens."""
    conn = u._connect()
    for i in range(count):
        row = (f'{path_prefix}/{i}', TODAY, 'claude', 'naota', 'chat')
        row += ('claude-opus-5', 'prj', 100, 50, 0, 0)
        conn.execute(INSERT_ROW, row)
    conn.commit()
    conn.close()


class ComputeCounter:
    """Wraps the uncached summary so the test can see how often it really ran."""

    def __init__(self, real):
        self.real = real
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return self.real(*args, **kwargs)


u.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
add_usage_rows(5)

uncached_summary = u._summary_that
computed = ComputeCounter(uncached_summary)
u._summary_that = computed

# 1. Asking twice with an unchanged index.
first = u.summary(period='this_month')
second = u.summary(period='this_month')
check(f'gọi hai lần, chỉ số không đổi: tính một lần (đếm {computed.calls})', computed.calls == 1)
check('kết quả nhớ y hệt bản tính thẳng', second == uncached_summary(period='this_month'))
check('có số thật (5 dòng x 150 token)', first['kpi']['tokens'] == 750)

# 2. Mutating what came back must not damage the cached copy.
first['kpi']['tokens'] = 0
first['timeseries'].clear()
third = u.summary(period='this_month')
check(
    'sửa kết quả trả về không dính sang lần sau',
    third['kpi']['tokens'] == 750 and len(third['timeseries']) > 0,
)

# 3. New rows land: recompute right away.
computed.calls = 0
add_usage_rows(3, '/p/b')
after_insert = u.summary(period='this_month')
check(f'ghi thêm dòng vào chỉ số: tính lại (đếm {computed.calls})', computed.calls == 1)
check(
    f'và ra số mới (đang là {after_insert["kpi"]["tokens"]})',
    after_insert['kpi']['tokens'] == 8 * 150,
)

# 4. Another period or another provider is a separate cache key.
computed.calls = 0
u.summary(period='last_month')
u.summary(period='this_month', provider='codex')
check(f'kỳ khác và nhánh khác tính riêng (đếm {computed.calls})', computed.calls == 2)
check(
    'nhánh codex không lẫn số claude',
    u.summary(period='this_month', provider='codex')['kpi']['tokens'] == 0,
)

# 5. Six threads asking for the same period at once: one computation.
computed.calls = 0
u._NHO_SUMMARY.clear()
results = []
threads = [
    threading.Thread(target=lambda: results.append(u.summary(period='this_week'))) for _ in range(6)
]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
check(f'6 luồng cùng lúc: tính một lần (đếm {computed.calls})', computed.calls == 1)
check(
    'cả 6 luồng nhận cùng một kết quả',
    len(results) == 6 and all(result == results[0] for result in results),
)

# 6. Past its lifetime the entry is recomputed even with the same fingerprint.
computed.calls = 0
saved_lifetime = u._NHO_SONG
u._NHO_SONG = 0.0
u.summary(period='this_month')
u._NHO_SONG = saved_lifetime
check(f'quá hạn sống: tính lại (đếm {computed.calls})', computed.calls == 1)

# 7. A bad period still raises ValueError (main.py turns that into a 400).
try:
    u.summary(period='month')
    check('kỳ sai báo ValueError', False)
except ValueError:
    check('kỳ sai báo ValueError', True)

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
