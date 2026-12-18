"""Tests for the tombstone files that git_brain leaves when a brain is deleted.
Run with: python tests/run.py brain_tombstone. No network needed."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import time
import tempfile
from pathlib import Path
import git_brain  # noqa: E402

failed_checks = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


brain_dir = Path(tempfile.mkdtemp(prefix='nt-tomb-')).resolve()


# Write, then read back the right content in a file with the right name.
git_brain.write_tombstone(str(brain_dir), 'Minh Thư Trần')
stone_file = brain_dir / git_brain.TOMBSTONE_DIR / 'Minh Thư Trần.json'
record('write_tombstone tạo đúng file', stone_file.is_file())
stones = git_brain._read_tombstones(str(brain_dir))
record('read_tombstones trả 1 mục', len(stones) == 1)
record('mục có name đúng (giữ dấu)', stones and stones[0]['name'] == 'Minh Thư Trần')
record(
    'mục có deleted_at là số > 0',
    stones and isinstance(stones[0]['deleted_at'], int) and stones[0]['deleted_at'] > 0,
)


# Clearing removes it.
git_brain.clear_tombstone(str(brain_dir), 'Minh Thư Trần')
record('clear_tombstone gỡ file', not stone_file.exists())
record('read sau clear = rỗng', git_brain._read_tombstones(str(brain_dir)) == [])
record(
    'clear tên không tồn tại không ném',
    (git_brain.clear_tombstone(str(brain_dir), 'Không Có') or True),
)


# gc_tombstones: expired entries are removed and fresh ones kept.
git_brain.write_tombstone(str(brain_dir), 'Cu')
stale_file = brain_dir / git_brain.TOMBSTONE_DIR / 'Cu.json'
import json

payload = json.loads(stale_file.read_text(encoding='utf-8'))
payload['deleted_at'] = int(time.time()) - (181 * 86400)
stale_file.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
git_brain.write_tombstone(str(brain_dir), 'Moi')
removed = git_brain.gc_tombstones(str(brain_dir))
record('gc xóa đúng 1 mục quá hạn', removed == 1)
left_names = {stone['name'] for stone in git_brain._read_tombstones(str(brain_dir))}
record('gc giữ mục mới, bỏ mục cũ', left_names == {'Moi'})

print()
print('TẤT CẢ PASS' if not failed_checks else f'{len(failed_checks)} FAIL: {failed_checks}')
sys.exit(1 if failed_checks else 0)
