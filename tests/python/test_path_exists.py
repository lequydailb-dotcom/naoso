"""The /path/exists endpoint, used by the brain picker to drop external folders that were deleted.

    python tests/run.py path_exists

Offline: the endpoint function is awaited directly. Four inputs are covered, each with the
(exists, is_dir) pair it must report: a real folder, a path that no longer exists, a plain
file (which the dropdown must leave out), and an empty path.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-pathtest-'))

import main  # noqa: E402

_failures = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


def probe(path):
    """Ask the endpoint about `path`; return its (exists, is_dir) answer."""
    answer = asyncio.run(main.path_exists(path=str(path)))
    return answer['exists'], answer['is_dir']


workspace = Path(tempfile.mkdtemp(prefix='naota-pathexists-')).resolve()
real_folder = workspace / 'brain-that'
real_folder.mkdir()
plain_file = workspace / 'la-file.md'
plain_file.write_text('hi', encoding='utf-8')
never_created = workspace / 'da-xoa'

# (label, path, expected (exists, is_dir))
CASES = [
    ('thư mục thật → exists=True, is_dir=True', real_folder, (True, True)),
    ('path đã xoá → exists=False, is_dir=False', never_created, (False, False)),
    ('là FILE → exists=True nhưng is_dir=False (dropdown sẽ loại)', plain_file, (True, False)),
    ('path rỗng → exists=False', '', (False, False)),
]

try:
    for label, path, (want_exists, want_is_dir) in CASES:
        exists, is_dir = probe(path)
        expect(label, exists is want_exists and is_dir is want_is_dir)
finally:
    shutil.rmtree(workspace, ignore_errors=True)

print()
if _failures:
    print(f'{len(_failures)} FAIL: {_failures}')
    sys.exit(1)
print('TẤT CẢ PASS')
