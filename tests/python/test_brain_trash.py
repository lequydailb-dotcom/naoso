"""git_brain's trash helpers and `_dir_newer_than`.

Run with: python tests/run.py brain_trash"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sys
import tempfile
import time
from pathlib import Path

import git_brain as gb  # noqa: E402

failures = []
DAY_SECONDS = 86400


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def make_dir(path):
    path.mkdir(parents=True)
    return path


workspace = Path(tempfile.mkdtemp(prefix='nt-trash-')).resolve()
brains_dir = workspace / 'brains'
trash_dir = workspace / 'trash'

# move_to_trash: the brain leaves brains/ and shows up in the trash with its files.
foo_brain = brains_dir / 'Foo'
make_dir(foo_brain / 'sub')
(foo_brain / 'note.md').write_text('hi', encoding='utf-8')

trashed_path = gb.move_to_trash(str(foo_brain), str(trash_dir), 'Foo')
check('move_to_trash trả path đích', bool(trashed_path))
check('nguồn đã biến khỏi brains', not foo_brain.exists())
check(
    'đích nằm trong thùng rác + còn note',
    trashed_path and Path(trashed_path, 'note.md').read_text(encoding='utf-8') == 'hi',
)
missing = brains_dir / 'KhongCo'
check(
    'move nguồn không tồn tại -> None',
    gb.move_to_trash(str(missing), str(trash_dir), 'KhongCo') is None,
)

# _dir_newer_than compares the newest file in a folder with a timestamp.
bar_brain = make_dir(brains_dir / 'Bar')
(bar_brain / 'x.md').write_text('x', encoding='utf-8')
now = int(time.time())
check(
    '_dir_newer_than: có file mới hơn mốc quá khứ',
    gb._dir_newer_than(str(bar_brain), now - 1000) is True,
)
check(
    '_dir_newer_than: không file nào mới hơn mốc tương lai',
    gb._dir_newer_than(str(bar_brain), now + 1000) is False,
)
check('_dir_newer_than: ts<=0 -> False', gb._dir_newer_than(str(bar_brain), 0) is False)

# gc_trash removes entries older than the limit and keeps recent ones.
stale_entry = make_dir(trash_dir / 'Old__20200101-000000')
forty_days_ago = time.time() - 40 * DAY_SECONDS
os.utime(stale_entry, (forty_days_ago, forty_days_ago))
recent_entry = make_dir(trash_dir / 'New__20990101-000000')
removed = gb.gc_trash(str(trash_dir), 30)
check('gc_trash dọn mục >30 ngày', not stale_entry.exists() and removed >= 1)
check('gc_trash giữ mục mới', recent_entry.exists())

print()
print('TẤT CẢ PASS' if not failures else f'{len(failures)} FAIL: {failures}')
sys.exit(1 if failures else 0)
