"""Integration test: deleting a brain spreads to other machines through sync (a local file:// remote).
Run with: python tests/run.py brain_delete_sync
Needs git on PATH. NO real network."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import time
import tempfile
import subprocess
from pathlib import Path
import git_brain as git_brain_mod  # noqa: E402

_failures = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


if not git_brain_mod.has_git():
    print('SKIP: máy không có git')
    sys.exit(0)

ROOT = Path(tempfile.mkdtemp(prefix='nt-delsync-')).resolve()
REMOTE = ROOT / 'remote.git'
subprocess.run(['git', 'init', '--bare', str(REMOTE)], capture_output=True)
URL = 'file:///' + str(REMOTE).replace('\\', '/').lstrip('/')
TOKEN = 'x'


def make_machine(tag):
    b = ROOT / tag / 'brains'
    m = ROOT / tag / 'mirror'
    t = ROOT / tag / 'trash'
    b.mkdir(parents=True, exist_ok=True)
    return str(b), str(m), str(t)


def seed_brain(brains, label, text='hi'):
    d = Path(brains) / label
    d.mkdir(parents=True, exist_ok=True)
    (d / 'note.md').write_text(text, encoding='utf-8')


def run_sync(brains, mirror, trash):
    return git_brain_mod.sync_brains(
        brains, mirror, URL, TOKEN, 'main', trash_dir=trash, protected_names={'Brain Default'}
    )


# Setup: A creates Foo and pushes; B pulls; both machines and the remote have Foo.
a_brains, a_mirror, a_trash = make_machine('A')
b_brains, b_mirror, b_trash = make_machine('B')
seed_brain(a_brains, 'Foo')
run_sync(a_brains, a_mirror, a_trash)
run_sync(b_brains, b_mirror, b_trash)
record('B nhận được Foo từ remote', (Path(b_brains) / 'Foo' / 'note.md').exists())


# A deletes Foo (move to trash plus tombstone), then syncs.
git_brain_mod.move_to_trash(str(Path(a_brains) / 'Foo'), a_trash, 'Foo')
git_brain_mod.write_tombstone(a_brains, 'Foo')
r = run_sync(a_brains, a_mirror, a_trash)
record('A: sync sau xóa ok', r.get('ok'))
record('A: Foo không còn trong brains', not (Path(a_brains) / 'Foo').exists())


# B syncs: Foo is deleted on B and goes to B's trash, and the remote is clean.
r2 = run_sync(b_brains, b_mirror, b_trash)
record('B: sync ok', r2.get('ok'))
record('B: Foo bị xóa khỏi brains', not (Path(b_brains) / 'Foo').exists())
trashed = list(Path(b_trash).glob('Foo__*')) if Path(b_trash).is_dir() else []
record('B: Foo nằm trong thùng rác B', len(trashed) == 1 and (trashed[0] / 'note.md').exists())


# Time guard: re-create Foo on A (fresh mtime) and sync. It must NOT be deleted, and the tombstone is lifted.
seed_brain(a_brains, 'Foo', 'moi')


# The mtime must be CLEARLY greater than deleted_at + 1 (the tolerance against clock skew in
# _dir_newer_than). It is set well into the future and NOT to "now": the whole test runs in under a
# second on a fast CI, so mtime=now would exceed deleted_at by less than 1s and Foo would count as
# still deleted (a one-second race that fails CI).
_future = time.time() + 10
os.utime(Path(a_brains) / 'Foo' / 'note.md', (_future, _future))
r3 = run_sync(a_brains, a_mirror, a_trash)
record(
    'A: Foo dựng lại KHÔNG bị xóa (chốt thời gian)', (Path(a_brains) / 'Foo' / 'note.md').exists()
)
record(
    'A: tombstone Foo đã gỡ',
    not (Path(a_brains) / git_brain_mod.TOMBSTONE_DIR / 'Foo.json').exists(),
)


# Protection WITHOUT a tombstone: Bar deleted by hand from B's brains is restored by sync, never lost.
c_brains, c_mirror, c_trash = make_machine('C')
seed_brain(c_brains, 'Bar')
run_sync(c_brains, c_mirror, c_trash)
d_brains, d_mirror, d_trash = make_machine('D')
run_sync(d_brains, d_mirror, d_trash)
import shutil as _sh

_sh.rmtree(str(Path(d_brains) / 'Bar'))
run_sync(d_brains, d_mirror, d_trash)
record('Bảo vệ: Bar biến mất không tombstone -> được khôi phục', (Path(d_brains) / 'Bar').exists())


# The default brain is immune: a forged tombstone pointing at 'Brain Default' does not delete it.
e_brains, e_mirror, e_trash = make_machine('E')
seed_brain(e_brains, 'Brain Default')
git_brain_mod.write_tombstone(e_brains, 'Brain Default')
run_sync(e_brains, e_mirror, e_trash)
record('Não mặc định miễn nhiễm tombstone', (Path(e_brains) / 'Brain Default').exists())


# Multi-brain protection WITHOUT a tombstone (the REAL case of _restore_missing_brains): a machine
# with several brains has only ONE removed by hand; that one is restored, the other is untouched, and
# the remote does not lose the hand-deleted brain. This differs from the single-brain Bar case above:
# after rmtree the brains folder is completely empty, so _brains_has_content is False and the
# "restored" branch runs, the snapshot/prune branch does not, and _restore_missing_brains is never
# really reached (that test would pass vacuously even if the function were deleted). Here "Keep"
# keeps the folder non-empty, so _brains_has_content is True and the snapshot/prune branch really runs,
# which is the path that needs protecting.
f_brains, f_mirror, f_trash = make_machine('F')
g_brains, g_mirror, g_trash = make_machine('G')
seed_brain(f_brains, 'Keep')
seed_brain(f_brains, 'Gone')
run_sync(f_brains, f_mirror, f_trash)
run_sync(g_brains, g_mirror, g_trash)
record(
    'Đa não: G nhận cả Keep lẫn Gone từ remote',
    (Path(g_brains) / 'Keep' / 'note.md').exists()
    and (Path(g_brains) / 'Gone' / 'note.md').exists(),
)
_sh.rmtree(str(Path(g_brains) / 'Gone'))
run_sync(g_brains, g_mirror, g_trash)
record('Đa não: Gone xóa tay được khôi phục trên G', (Path(g_brains) / 'Gone' / 'note.md').exists())
record('Đa não: Keep không bị đụng tới', (Path(g_brains) / 'Keep' / 'note.md').exists())
h_brains, h_mirror, h_trash = make_machine('H')
run_sync(h_brains, h_mirror, h_trash)
record('Đa não: remote không mất Gone', (Path(h_brains) / 'Gone').exists())


# Rollback when applying a tombstone FAILS: move_to_trash raising halfway must not let sync push a half
# result (invariant "tombstone apply failed -> roll the mirror back -> postpone the push" in
# _apply_tombstones/_sync_brains_locked).
i_brains, i_mirror, i_trash = make_machine('I')
j_brains, j_mirror, j_trash = make_machine('J')
seed_brain(i_brains, 'Doomed')
run_sync(i_brains, i_mirror, i_trash)
run_sync(j_brains, j_mirror, j_trash)
record('Rollback: J nhận Doomed từ remote', (Path(j_brains) / 'Doomed' / 'note.md').exists())
git_brain_mod.move_to_trash(str(Path(i_brains) / 'Doomed'), i_trash, 'Doomed')
git_brain_mod.write_tombstone(i_brains, 'Doomed')
run_sync(i_brains, i_mirror, i_trash)

_orig_move_to_trash = git_brain_mod.move_to_trash


def _boom_move_to_trash(*a, **k):
    raise RuntimeError('boom')


git_brain_mod.move_to_trash = _boom_move_to_trash
try:
    r_fail = run_sync(j_brains, j_mirror, j_trash)
finally:
    git_brain_mod.move_to_trash = _orig_move_to_trash

record('Rollback: sync báo KHÔNG ok khi áp giấy báo tử lỗi', r_fail.get('ok') is not True)
record('Rollback: sync báo lỗi cụ thể', bool(r_fail.get('error')))
record(
    'Rollback: Doomed vẫn còn nguyên trên J (không nửa vời)',
    (Path(j_brains) / 'Doomed' / 'note.md').exists(),
)

print()
print('TẤT CẢ PASS' if not _failures else f'{len(_failures)} FAIL: {_failures}')
sys.exit(1 if _failures else 0)
