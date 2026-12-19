"""The Files page scans a brain for "broken .md from an old release" only ONCE.

    python tests/run.py vault_soi_md_mot_lan

Owner complaint: *"tìm kiếm trên cây thư mục ở phần naota load rất lâu và chậm"*.

The search box was not to blame. Every visit to the Files page made the dashboard call
`/files/md-hong`, which READ EVERY .md in the brain and ran regexes over each one. A brain of a
few thousand notes meant tens of MB re-read on every visit, fighting for disk and threads with
the very search the owner had just typed.

That scan is a ONE-OFF MIGRATION: it looks for damage left by a release that no longer exists.
Once a brain comes back clean it cannot get dirty again on its own, so scanning it again is
wasted work forever.

Three behaviours are pinned: a clean result stops further scans, a dirty result keeps being
rescanned (the owner has not fixed it yet), and `force=1` always rescans (for an old vault
copied over from another machine).
"""

import os
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-mdhong-'))

import asyncio  # noqa: E402
import pathlib  # noqa: E402
import sys  # noqa: E402

import main  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = ('  [' + str(detail) + ']') if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def make_brain(prefix, note_name, note_text):
    folder = tempfile.mkdtemp(prefix=prefix)
    pathlib.Path(folder, note_name).write_text(note_text, encoding='utf-8')
    return folder


def open_files_page(brain, **query):
    return asyncio.run(main.files_md_hong(brain=brain, **query))


def marked_clean(brain):
    return main._md_hong_da_sach(str(pathlib.Path(brain).resolve()))


class CountingScanner:
    """Stands in for the real disk scan: counts calls and returns a canned list of findings."""

    def __init__(self):
        self.calls = 0
        self.findings = []

    def __call__(self, brain_arg, chi_path=None):
        self.calls += 1
        return list(self.findings)


clean_brain = make_brain('naota-brain-', 'ghi-chu.md', '# lành\n')
scanner = CountingScanner()
real_scanner = main._quet_md_hong
main._quet_md_hong = scanner
try:
    # First visit: the scan really has to run.
    first = open_files_page(clean_brain)
    check('lần mở đầu tiên: có soi', scanner.calls == 1, scanner.calls)
    check('brain sạch → không mời chữa gì', first.get('items') == [], first)

    # Later visits must leave the disk alone.
    second = open_files_page(clean_brain)
    check('lần mở thứ hai: KHÔNG soi lại (đây là cả cái sửa)', scanner.calls == 1, scanner.calls)
    check('và nói rõ vì sao bỏ qua', second.get('bo_qua') == 'da-soi-sach', second)
    for _ in range(5):
        open_files_page(clean_brain)
    check('mở thêm 5 lần nữa vẫn không soi lại', scanner.calls == 1, scanner.calls)

    # force=1 still gets a fresh scan.
    open_files_page(clean_brain, force='1')
    check('force=1 thì soi lại', scanner.calls == 2, scanner.calls)

    # A brain that STILL has broken files is rescanned every visit until the owner fixes it.
    dirty_brain = make_brain('naota-brain-hong-', 'hong.md', '* * *\n')
    scanner.findings = [{'path': 'hong.md', 'name': 'hong.md', 'van_de': ['fm'], 'mo_ta': 'x'}]
    calls_before = scanner.calls
    dirty_first = open_files_page(dirty_brain)
    dirty_second = open_files_page(dirty_brain)
    check(
        'brain còn file hỏng thì VẪN soi lại lần sau',
        scanner.calls == calls_before + 2,
        scanner.calls,
    )
    check(
        'và vẫn mời chữa như cũ',
        len(dirty_first.get('items') or []) == 1 and len(dirty_second.get('items') or []) == 1,
    )

    # The "clean" mark is stored per brain and never leaks onto another one.
    check("dấu 'đã soi sạch' ghi riêng cho brain sạch", marked_clean(clean_brain) is True)
    check('brain còn hỏng thì không mang dấu sạch', marked_clean(dirty_brain) is False)
finally:
    main._quet_md_hong = real_scanner

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures[:4]))
    sys.exit(1)
print('Tất cả xanh.')
