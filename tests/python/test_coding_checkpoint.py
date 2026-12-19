"""Automatic restore points and safe Undo for Coding sessions.

    python tests/run.py coding_checkpoint

Four promises:
  - Taking a restore point does NOT touch the user's repo: no index change, and no commit, ref,
    tag or stash added to their `.git`. It also works in a folder that is not a git repo.
  - At most one restore point per folder per turn.
  - Safe undo puts back the files the model touched, KEEPS files the user changed after the model
    last worked, and snapshots the current state first (so the undo itself can be undone).
  - A folder that is too large, or a drive root/home folder, is not snapshotted, and the reason is
    given instead of hanging.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-checkpoint-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR

import coding_checkpoint as cc  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


if not shutil.which('git'):
    print('bỏ qua: máy không có git')
    print('OK - test_coding_checkpoint: bỏ qua trên máy không có git')
    sys.exit(0)


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True).stdout


def write(path, text):
    path.write_text(text, encoding='utf-8')


def repo_fingerprint(repo):
    """Everything a restore point must leave alone in the user's repo."""
    return (
        git(repo, 'status', '--porcelain'),
        git(repo, 'rev-parse', 'HEAD'),
        git(repo, 'for-each-ref'),
        git(repo, 'stash', 'list'),
        (repo / '.git' / 'index').read_bytes(),
    )


def refused(action):
    """True when `action` raises the module's checkpoint error."""
    try:
        action()
    except cc.LoiMoc:
        return True
    return False


project = Path(STATE_DIR) / 'du-an'
project.mkdir()
write(project / 'a.py', 'A1\n')
write(project / 'b.py', 'B1\n')
(project / 'node_modules').mkdir()
write(project / 'node_modules' / 'rac.js', 'x')
identity = ('-c', 'user.email=a@b', '-c', 'user.name=a')
git(project, 'init', '-q')
git(project, *identity, 'add', 'a.py')
git(project, *identity, 'commit', '-q', '-m', 'dau')
fingerprint_before = repo_fingerprint(project)

# 1. Take a restore point, once per turn.
cc.luot_moi('s')
check('the first restore point raises no error', cc.tao_neu_can('s', str(project), 'thử') == '')
cc.tao_neu_can('s', str(project), 'lần hai cùng lượt')
check('only one restore point per turn', len(cc.danh_sach('s')) == 1)
check(
    "the user's repo is untouched (status, HEAD, refs, stash, index)",
    fingerprint_before == repo_fingerprint(project),
)

# 2. The model edits, the user edits, then a safe undo.
checkpoint_id = cc.danh_sach('s')[0]['id']
write(project / 'a.py', 'A2 model\n')
cc.ghi_nhan_hoat_dong('s', project / 'a.py')
write(project / 'moi.py', 'model tạo\n')
(project / 'b.py').unlink()
cc.ghi_nhan_hoat_dong('s')
time.sleep(2.2)
user_file = project / 'nguoi.py'
write(user_file, 'người dùng tạo\n')
later = time.time() + 5
os.utime(user_file, (later, later))
changes = {entry['file']: entry['trang_thai'] for entry in cc.thay_doi('s', checkpoint_id)['file']}
check(
    'modified, new and deleted files are all seen',
    changes.get('a.py') == 'M' and changes.get('moi.py') == 'A' and changes.get('b.py') == 'D',
)
check('node_modules is not tracked', not any(name.startswith('node_modules') for name in changes))
file_diff = cc.diff_file('s', checkpoint_id, 'a.py')
check('a single-file diff', '-A1' in file_diff and '+A2 model' in file_diff)
undo = cc.khoi_phuc('s', checkpoint_id)
check("the model's edit is reverted", (project / 'a.py').read_text() == 'A1\n')
check('a file the model created is removed', not (project / 'moi.py').exists())
check('a deleted file is restored', (project / 'b.py').read_text() == 'B1\n')
check(
    'a file the user created after the model last worked is kept',
    user_file.exists() and 'nguoi.py' in undo['giu_nguyen'],
)
check('the state is snapshotted before undoing', bool(undo['moc_truoc_khi_hoan_tac']))

# 3. Undo the undo.
cc.khoi_phuc('s', undo['moc_truoc_khi_hoan_tac'], an_toan=False)
check(
    "undoing the undo brings the model's edits back",
    (project / 'a.py').read_text() == 'A2 model\n' and (project / 'moi.py').exists(),
)
single = cc.khoi_phuc('s', checkpoint_id, chi_file='a.py')
check(
    'restoring exactly one file',
    (project / 'a.py').read_text() == 'A1\n'
    and (project / 'moi.py').exists()
    and single['da_tra'] == ['a.py'],
)

# 4. A folder that is not a git repo can still be snapshotted.
plain_folder = Path(STATE_DIR) / 'thu-muc-thuong'
plain_folder.mkdir()
write(plain_folder / 'x.txt', '1')
cc.luot_moi('s2')
check(
    'a non-git folder still gets a restore point',
    cc.tao_neu_can('s2', str(plain_folder)) == '' and len(cc.danh_sach('s2')) == 1,
)

# 5. Refusals come with a reason.
saved_file_cap = cc.FILE_TOI_DA_SO
cc.FILE_TOI_DA_SO = 3
for i in range(5):
    write(plain_folder / f'f{i}.txt', str(i))
cc.luot_moi('s2')
warning = cc.tao_neu_can('s2', str(plain_folder))
check(
    'a folder with too many files is skipped, with the reason',
    'hơn' in warning and 'file' in warning,
)
cc.FILE_TOI_DA_SO = saved_file_cap
check('the home folder is never snapshotted', 'home' in cc._quet(str(Path.home()))[2])
check('an unknown restore point is refused', refused(lambda: cc.thay_doi('s', 'khong-co')))
check(
    "another session's restore point is refused",
    refused(lambda: cc.thay_doi('s2', checkpoint_id)),
)

# 6. Keep at most GIU_MOC restore points per folder; deleting the session drops them all.
saved_keep = cc.GIU_MOC
cc.GIU_MOC = 3
for _ in range(5):
    cc.luot_moi('s4')
    cc.tao_neu_can('s4', str(plain_folder))
check('only the latest GIU_MOC restore points are kept', len(cc.danh_sach('s4')) == 3)
cc.GIU_MOC = saved_keep
cc.don_phien('s4')
check('deleting the session drops all its restore points', cc.danh_sach('s4') == [])

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_coding_checkpoint: tất cả pass')
