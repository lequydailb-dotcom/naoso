"""Tests for the /brains/delete and /brains/new endpoints (tombstone).
Run with: python tests/run.py brain_delete_endpoint"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import asyncio
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='nt-del-state-'))
import main  # noqa: E402
import git_brain as git_brain_mod  # noqa: E402

_failures = []


def record(name, passed):
    print(('ok   ' if passed else 'FAIL ') + name)
    if not passed:
        _failures.append(name)


BRAINS_DIR = Path(tempfile.mkdtemp(prefix='nt-del-brains-')).resolve()
main.BRAINS_DIR = str(BRAINS_DIR)
(BRAINS_DIR / 'Brain Default').mkdir(parents=True)
foo_dir = BRAINS_DIR / 'Foo'
foo_dir.mkdir(parents=True)
(foo_dir / 'n.md').write_text('hi', encoding='utf-8')


# Deleting Foo with a matching confirmation: it goes to the trash plus a tombstone, and leaves the brains list.
del_foo = asyncio.run(main.delete_brain(name='Foo', confirm='Foo'))
record('xóa Foo trả ok', isinstance(del_foo, dict) and del_foo.get('ok'))
record('Foo biến khỏi brains', not foo_dir.exists())
record('tombstone Foo được ghi', (BRAINS_DIR / git_brain_mod.TOMBSTONE_DIR / 'Foo.json').exists())
import config as cfgmod

trash_dir = Path(cfgmod.STATE_DIR) / 'brain-trash'
record('Foo nằm trong thùng rác', trash_dir.is_dir() and len(list(trash_dir.glob('Foo__*'))) == 1)


# The default brain cannot be deleted.
del_default = asyncio.run(main.delete_brain(name='Brain Default', confirm='Brain Default'))
record(
    'chặn xóa não mặc định', hasattr(del_default, 'status_code') and del_default.status_code == 400
)


bar_dir = BRAINS_DIR / 'Bar'
bar_dir.mkdir(parents=True)
# A wrong confirmation blocks the delete.
del_bad = asyncio.run(main.delete_brain(name='Bar', confirm='sai'))
record('confirm sai -> chặn, Bar còn nguyên', hasattr(del_bad, 'status_code') and bar_dir.exists())


roll_dir = BRAINS_DIR / 'Roll'
roll_dir.mkdir(parents=True)
(roll_dir / 'n.md').write_text('hi', encoding='utf-8')
# Atomicity: if write_tombstone fails AFTER move_to_trash succeeded, the move must be ROLLED BACK (the
# brain returns to brains). A brain that is gone without a tombstone is the state we refuse, because it
# can be resurrected by mistake.
_real_write = git_brain_mod.write_tombstone


def _boom(*a, **kw):
    raise RuntimeError('boom giả lập lỗi ghi tombstone')


git_brain_mod.write_tombstone = _boom
try:
    del_roll = asyncio.run(main.delete_brain(name='Roll', confirm='Roll'))
finally:
    git_brain_mod.write_tombstone = _real_write
record(
    'tombstone lỗi -> trả lỗi 500', hasattr(del_roll, 'status_code') and del_roll.status_code == 500
)
record('tombstone lỗi -> Roll được hoàn tác, còn nguyên trong brains', roll_dir.is_dir())
record(
    'tombstone lỗi -> không để lại tombstone cho Roll',
    not (BRAINS_DIR / git_brain_mod.TOMBSTONE_DIR / 'Roll.json').exists(),
)


# /brains/new removes the tombstone of the same name (re-creating Foo).
git_brain_mod.write_tombstone(str(BRAINS_DIR), 'Foo')
r4 = asyncio.run(main.new_brain(name='Foo'))
record(
    'tạo lại Foo -> gỡ tombstone Foo',
    not (BRAINS_DIR / git_brain_mod.TOMBSTONE_DIR / 'Foo.json').exists(),
)

print()
print('TẤT CẢ PASS' if not _failures else f'{len(_failures)} FAIL: {_failures}')
sys.exit(1 if _failures else 0)
