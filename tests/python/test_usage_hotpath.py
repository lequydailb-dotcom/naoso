"""usage_index: the price-table cache never changes a result, and sqlite copes with concurrent reads and writes.

    python tests/run.py usage_hotpath     (no network)

Background:
- estimate_cost walked the WHOLE price table for EVERY row. On real data: 53,496 calls and
  321,009 startswith calls over three summary+insights passes, for only 11 distinct models and
  6 price keys. Model -> price key is now cached.
- summary/insights moved into asyncio.to_thread, so they read IN PARALLEL with a refresh()
  that is writing. Without WAL the reader and the writer lock each other out, and the owner
  sees "database is locked" exactly when opening the Usage page.

A broken cache would quietly report the wrong AMOUNT OF MONEY, so every row is compared with
the original algorithm.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-usagehot-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import usage_index as u  # noqa: E402
import usage_parsers as up  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def reference_cost(event, price_table):
    """The algorithm as it was before the cache, used as the yardstick."""
    model = event.get('model') or ''
    longest_key = ''
    for key in price_table:
        if model.startswith(key) and len(key) > len(longest_key):
            longest_key = key
    if not longest_key:
        return 0.0
    rate = price_table[longest_key]
    total = (
        int(event.get('input') or 0) * float(rate.get('in') or 0)
        + int(event.get('output') or 0) * float(rate.get('out') or 0)
        + int(event.get('cache_read') or 0) * float(rate.get('cache_read') or 0)
        + int(event.get('cache_create') or 0) * float(rate.get('cache_write') or 0)
    )
    return total / 1_000_000.0


def token_event(model, input_tokens, output_tokens, cache_read=0, cache_create=0):
    return {
        'model': model,
        'input': input_tokens,
        'output': output_tokens,
        'cache_read': cache_read,
        'cache_create': cache_create,
    }


prices = up.load_prices()
check(f'đọc được bảng giá ({len(prices)} khoá)', len(prices) > 0)

# 1. Compare against the reference on every suspicious model name.
ODD_MODEL_NAMES = [
    '',
    'khong-ton-tai',
    'claude',
    'claude-opus-5',
    'claude-opus-5-20260101',
    'gpt',
    'gpt-5-codex',
    'gpt-5-codex-high',
    'x' * 200,
]
# Nested prefixes are where a cache goes wrong most easily: the LONGEST key must win.
models_to_try = (
    sorted(prices)
    + ODD_MODEL_NAMES
    + [key + '-hau-to' for key in prices]
    + [key[:-1] for key in prices if len(key) > 1]
)
TOKEN_MIXES = ((0, 0, 0, 0), (1000, 500, 0, 0), (0, 0, 12345, 6789), (10**9, 10**9, 10**9, 10**9))

mismatched = []
for model in models_to_try:
    for mix in TOKEN_MIXES:
        event = token_event(model, *mix)
        if up.estimate_cost(event, prices) != reference_cost(event, prices):
            mismatched.append(model)
check(
    f'đối chiếu {len(models_to_try)} model x 4 mức token: khớp tuyệt đối'
    + (f' (LỆCH: {mismatched[:4]})' if mismatched else ''),
    not mismatched,
)

# 2. A different price table must reset the cache instead of reusing the old key.
cheap_table = {'claude-': {'in': 3.0, 'out': 15.0}}
pricey_table = {'claude-': {'in': 999.0, 'out': 999.0}}
one_million_in = {'model': 'claude-opus-5', 'input': 1_000_000, 'output': 0}
cheap_cost = up.estimate_cost(one_million_in, cheap_table)
pricey_cost = up.estimate_cost(one_million_in, pricey_table)
check('đổi bảng giá thì tính lại theo bảng MỚI', cheap_cost == 3.0 and pricey_cost == 999.0)
check('quay lại bảng cũ vẫn ra giá cũ', up.estimate_cost(one_million_in, cheap_table) == 3.0)

# 3. An EMPTY price table costs nothing and does not blow up.
check('bảng giá rỗng thì chi phí = 0', up.estimate_cost(one_million_in, {}) == 0.0)


# 4. The cache really skips the scan: count how often the table gets iterated.
class IterationCountingDict(dict):
    def __init__(self, *args):
        super().__init__(*args)
        self.scans = 0

    def __iter__(self):
        self.scans += 1
        return dict.__iter__(self)


counted_table = IterationCountingDict(
    {'claude-': {'in': 3.0, 'out': 15.0}, 'gpt-': {'in': 1.0, 'out': 2.0}}
)
for _ in range(500):
    up.estimate_cost({'model': 'claude-opus-5', 'input': 1, 'output': 1}, counted_table)
check(
    f'500 lần tính cùng model chỉ quét bảng giá 1 lần (đếm {counted_table.scans})',
    counted_table.scans == 1,
)

counted_table.scans = 0
for i in range(500):
    up.estimate_cost({'model': f'model-{i % 7}', 'input': 1, 'output': 1}, counted_table)
check(
    f'7 model phân biệt chỉ quét 7 lần dù gọi 500 lần (đếm {counted_table.scans})',
    counted_table.scans == 7,
)

# 5. sqlite: reads while a writer is busy (what to_thread next to refresh does).
u.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
probe = u._connect()
journal_mode = probe.execute('PRAGMA journal_mode').fetchone()[0]
probe.close()
check(f'kho usage bật WAL (đang là {journal_mode})', str(journal_mode).lower() == 'wal')

INSERT_ROW = (
    'INSERT INTO file_daily(path,day,provider,source,activity,model,project,'
    'input,output,cache_read,cache_create) VALUES(?,?,?,?,?,?,?,?,?,?,?)'
)
errors = []


def keep_writing():
    try:
        writer = u._connect()
        for i in range(200):
            row = (f'/p/{i}', '2026-07-28', 'claude', 'naota', 'chat')
            row += ('claude-opus-5', 'prj', 10, 5, 0, 0)
            writer.execute(INSERT_ROW, row)
            writer.commit()
        writer.close()
    except Exception as exc:
        errors.append(f'ghi: {type(exc).__name__}: {exc}')


writer_thread = threading.Thread(target=keep_writing)
writer_thread.start()
try:
    for _ in range(60):
        reader = u._connect()
        reader.execute('SELECT count(*) FROM file_daily').fetchone()
        reader.close()
        time.sleep(0.001)
except Exception as exc:
    errors.append(f'đọc: {type(exc).__name__}: {exc}')
writer_thread.join()
check(
    "đọc song song lúc đang ghi: không 'database is locked'"
    + (f' ({errors[:2]})' if errors else ''),
    not errors,
)

print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
