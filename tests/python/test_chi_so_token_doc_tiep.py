"""The token index must continue reading a transcript where it stopped, not reparse it.

Measured on a real machine whose Usage page lagged on every visit: `~/.claude/projects`
held 651 files totalling 602 MB, the largest 25 MB. The old `_scan_claude` saw a size or
mtime change, called `_clear_file` and parsed the WHOLE file again from line one, even
though session transcripts only ever grow at the end. A running Claude Code session appends
a line at a time, so each append cost a full reparse. A complete scan took 27 seconds and
the page waited for it before drawing anything.

This test pins the tricky part of incremental reading, which is counting correctly:
  - continuing must give exactly what a full rescan gives, nothing missed, nothing doubled;
  - an unfinished last line (no trailing newline yet) is counted now, and when its newline
    arrives it is still counted ONCE;
  - a file that shrinks (log cleaned up or rotated) is rescanned in full instead of being
    added on top of the old totals.

Run:
    python tests/run.py chi_so_token_doc_tiep
"""

import _paths  # noqa: F401
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix='naota-token-index-'))
os.environ['NAOTA_STATE_DIR'] = str(_TMP / 'state')
(_TMP / 'state').mkdir(parents=True, exist_ok=True)

import usage_index as ui  # noqa: E402

fails = []

PROJECTS_DIR = _TMP / 'projects'
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
TRANSCRIPT = PROJECTS_DIR / 'phien-thu.jsonl'
ui.DB_PATH = _TMP / 'usage_index.db'
ui._claude_dir = lambda: str(PROJECTS_DIR)

TOTALS_SQL = (
    'SELECT COALESCE(SUM(input),0), COALESCE(SUM(output),0), '
    'COALESCE(SUM(turns),0) FROM file_daily'
)


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        fails.append(name)


def usage_line(tokens_in, tokens_out, ts='2026-09-21T08:00:00.000Z'):
    record = {
        'type': 'assistant',
        'sessionId': 's1',
        'cwd': '/x/brain-thu',
        'timestamp': ts,
        'entrypoint': 'sdk-cli',
        'message': {
            'model': 'claude-opus-5',
            'usage': {'input_tokens': tokens_in, 'output_tokens': tokens_out},
        },
    }
    return json.dumps(record, ensure_ascii=False)


def _push_mtime_forward() -> None:
    # Windows file times are coarser than one write. The scanner also compares size, so
    # it would notice anyway, but moving mtime on keeps the test independent of the clock.
    info = os.stat(TRANSCRIPT)
    os.utime(TRANSCRIPT, (info.st_atime, info.st_mtime + 10))


def write_lines(lines, mode='a') -> None:
    with open(TRANSCRIPT, mode, encoding='utf-8', newline='\n') as handle:
        handle.writelines(line + '\n' for line in lines)
    _push_mtime_forward()


def write_raw(text) -> None:
    """Append text exactly as given, without a newline: a line still being written."""
    with open(TRANSCRIPT, 'a', encoding='utf-8', newline='\n') as handle:
        handle.write(text)
    _push_mtime_forward()


@contextlib.contextmanager
def index_db():
    conn = ui._connect()
    try:
        yield conn
    finally:
        conn.close()


def scan():
    """Run one scan; returns how many files it actually read."""
    with index_db() as conn:
        files_read = ui._scan_claude(conn, set(), {})
        conn.commit()
        return files_read


def totals():
    with index_db() as conn:
        return tuple(conn.execute(TOTALS_SQL).fetchone())


def saved_offset():
    with index_db() as conn:
        row = conn.execute(
            'SELECT offset FROM files_seen WHERE path=?', (str(TRANSCRIPT),)
        ).fetchone()
    return (row[0] or 0) if row else 0


def forget_everything():
    with index_db() as conn:
        for table in ('files_seen', 'file_daily', 'file_hourly'):
            conn.execute(f'DELETE FROM {table}')
        conn.commit()


# First scan reads the file and remembers how far it got.
write_lines([usage_line(100, 10), usage_line(200, 20)], mode='w')
check('quét lần đầu có đọc file', scan() == 1)
check('cộng đúng token lần đầu', totals() == (300, 30, 2))
check('có ghi lại offset để lần sau đọc tiếp', saved_offset() == os.path.getsize(TRANSCRIPT))

# An untouched file is skipped.
check('file không đổi -> bỏ qua, không đọc lại', scan() == 0)
check('và số liệu giữ nguyên', totals() == (300, 30, 2))

# Appending one line adds only that line.
write_lines([usage_line(1, 2)])
check('ghi thêm thì có quét', scan() == 1)
check('đọc tiếp cộng đúng phần mới, không đếm trùng phần cũ', totals() == (301, 32, 3))

# The easiest place to get it wrong: a final line without a newline. Ignoring it loses the
# last turn of a session that ends without one; counting it while still resuming from after
# it counts it twice once the newline lands.
write_raw(usage_line(50, 5))
check('file dài ra thì có quét', scan() == 1)
check('dòng cuối không có xuống dòng vẫn được tính', totals() == (351, 37, 4))
check('nhưng offset dừng TRƯỚC dòng đó', saved_offset() < os.path.getsize(TRANSCRIPT))
write_raw('\n')
scan()
check('ghi nốt xuống dòng KHÔNG làm nó bị đếm lần hai', totals() == (351, 37, 4))
write_lines([usage_line(2, 1)])
scan()
check('và dòng trọn vẹn tiếp theo vẫn cộng đúng', totals() == (353, 38, 5))

# Incremental totals must equal a from-scratch scan of the same file.
incremental_totals = totals()
forget_everything()
scan()
check(
    f'quét lại trọn file ra đúng bằng đường đọc tiếp ({incremental_totals})',
    totals() == incremental_totals,
)

# Overwrite with something shorter: start counting again from zero.
write_lines([usage_line(7, 3)], mode='w')
check('file teo lại thì có quét', scan() == 1)
check('và đếm lại từ đầu chứ không cộng lên số cũ', totals() == (7, 3, 1))

print('')
print(('ĐỎ: ' + ', '.join(fails)) if fails else 'OK - test_chi_so_token_doc_tiep: tất cả pass')
sys.exit(1 if fails else 0)
