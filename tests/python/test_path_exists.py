"""Checks /path/exists, which the brain picker calls to hide external folders that are gone.

    python tests/run.py path_exists

Offline: the route coroutine is awaited straight from main. Each probe below states the
(exists, is_dir) answer it needs: an existing folder, a deleted path, a regular file (the
dropdown has to skip it) and an empty string.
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

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def ask_endpoint(path):
    """Return the (exists, is_dir) pair the route reports for `path`."""
    reply = asyncio.run(main.path_exists(path=str(path)))
    return reply['exists'], reply['is_dir']


def build_sandbox():
    root = Path(tempfile.mkdtemp(prefix='naota-pathexists-')).resolve()
    folder = root / 'brain-that'
    folder.mkdir()
    regular_file = root / 'la-file.md'
    regular_file.write_text('hi', encoding='utf-8')
    return root, folder, regular_file, root / 'da-xoa'


sandbox, folder, regular_file, deleted = build_sandbox()

# Each row: what is probed, the label printed, and the answer the picker relies on.
PROBES = (
    (folder, 'thư mục thật: exists=True, is_dir=True', True, True),
    (deleted, 'path đã xoá: exists=False, is_dir=False', False, False),
    (regular_file, 'là FILE: exists=True nhưng is_dir=False (dropdown sẽ loại)', True, False),
    ('', 'path rỗng: exists=False', False, False),
)

try:
    for target, label, expected_exists, expected_dir in PROBES:
        got_exists, got_dir = ask_endpoint(target)
        check(label, got_exists is expected_exists and got_dir is expected_dir)
finally:
    shutil.rmtree(sandbox, ignore_errors=True)

print()
if failures:
    print(f'{len(failures)} FAIL: {failures}')
    sys.exit(1)
print('TẤT CẢ PASS')
