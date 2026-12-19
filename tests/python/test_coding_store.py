"""The Coding page folder ledger: add and drop folders, session binding, worktree, restore points.

    python tests/run.py coding_store      (no network, needs git on the machine)

Four things are guarded here, each of them a failure that is either silent or costly:

1. **A folder that is not a git repo is still accepted.** The old version refused it and told
   the user to run git init first, which was asking the user to do chores so the folder fits
   Naota's data model. Git is now something READ from the folder, and only the three features
   that need git refuse on their own, with directions, instead of blocking at the door.

2. **Dropping a folder never touches the disk.** That kind of loss cannot be undone. This is the
   last fence: anyone who adds `shutil.rmtree` "to keep things tidy" turns this red at once.

3. **`cwd_cua_phien` degrades quietly.** A session with no folder gives "" (the caller then keeps
   cwd=brain, so opening the page lets you chat right away); a worktree deleted by hand falls
   back to the main folder instead of raising in the middle of a chat turn.

4. **Rollback accepts only the session's OWN restore points.** `git reset --hard` asks nothing
   and cannot be undone; taking another session's tag would drag the whole repo with one
   wrong click.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-coding-')
os.environ['NAOTA_STATE_DIR'] = STATE

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import coding_store  # noqa: E402

failed = []
QUIET = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


def git(args, cwd):
    subprocess.run(['git', *args], cwd=cwd, check=True, **QUIET)


def fresh_repo(tag):
    """A new repo on branch main with one committed README."""
    repo = tempfile.mkdtemp(prefix=f'naota-{tag}-')
    for step in (
        ['init', '-q', '-b', 'main'],
        ['config', 'user.email', 'test@naota.local'],
        ['config', 'user.name', 'Naota Test'],
    ):
        git(step, repo)
    Path(repo, 'README.md').write_text('xin chao\n', encoding='utf-8')
    git(['add', '-A'], repo)
    git(['commit', '-q', '-m', 'khoi tao'], repo)
    return repo


def git_installed():
    try:
        subprocess.run(['git', '--version'], check=True, **QUIET)
    except Exception:
        return False
    return True


def ids_bound(session):
    return [folder['id'] for folder in coding_store.thu_muc_cua_phien(session)]


if not git_installed():
    print('BỎ QUA: máy này chưa cài git')
    sys.exit(0)

REPO = fresh_repo('repo')
REPO_PATH = str(Path(REPO).resolve())

# Part 1: adding folders.
plain_dir = tempfile.mkdtemp(prefix='naota-khonggit-')
PLAIN_PATH = str(Path(plain_dir).resolve())
plain = coding_store.them_thu_muc(plain_dir, brain='b1')
check('thư mục thường không có git vẫn thêm vào sổ được', bool(plain.get('id')))
check('và được nhận ra là không phải git', coding_store.la_git(plain_dir) is False)
check('không có git thì nhánh hiện tại là chuỗi rỗng', coding_store.nhanh_hien_tai(plain_dir) == '')
check('và danh sách nhánh trống, không lỗi', coding_store.danh_sach_nhanh(plain_dir) == [])

try:
    coding_store.them_thu_muc(str(Path(plain_dir) / 'khong-ton-tai'))
    check('đường dẫn không tồn tại thì bị từ chối', False)
except coding_store.LoiCoding:
    check('đường dẫn không tồn tại thì bị từ chối', True)

try:
    coding_store.them_thu_muc('')
    check('đường dẫn trống thì bị từ chối', False)
except coding_store.LoiCoding:
    check('đường dẫn trống thì bị từ chối', True)

repo_entry = coding_store.them_thu_muc(REPO, brain='b1')
check(
    'thư mục có git thêm vào được, lưu đường dẫn đã resolve',
    bool(repo_entry.get('id')) and repo_entry['duong_dan'] == REPO_PATH,
)
check('tên mặc định là tên thư mục', repo_entry['ten'] == Path(REPO).name)
check('nhánh được đọc thẳng từ git', coding_store.nhanh_hien_tai(REPO) == 'main')

same_again = coding_store.them_thu_muc(REPO, brain='b1')
check('thêm lại đúng đường dẫn đó thì không ra bản ghi mới', same_again['id'] == repo_entry['id'])
check('brain b1 có đúng hai thư mục', len(coding_store.danh_sach_thu_muc('b1')) == 2)
check('lọc theo brain khác thì không có gì', coding_store.danh_sach_thu_muc('b2') == [])

# Part 2: binding a session.
SID = 'phien0123456789'
check(
    'phiên chưa gắn thư mục thì cwd rỗng (mở trang là chat được, cwd=brain)',
    coding_store.cwd_cua_phien(SID) == '',
)
check('mức quyền ban đầu là auto', coding_store.muc_quyen_cua_phien(SID) == 'auto')

# A plain folder can be bound and chatted in; only the git-only features refuse on their own.
coding_store.dat_rang_buoc(SID, thu_muc_id=plain['id'])
check('gắn thư mục thường thì cwd chính là nó', coding_store.cwd_cua_phien(SID) == PLAIN_PATH)
git_only = {
    'điểm hồi': lambda: coding_store.tao_diem_hoi(SID),
    'worktree': lambda: coding_store.tao_worktree(SID),
}
for feature, attempt in git_only.items():
    try:
        attempt()
        check(f'{feature} trên thư mục không git bị từ chối', False)
    except coding_store.LoiCoding as err:
        check(
            f'{feature} trên thư mục không git bị từ chối, có chỉ cách sửa', 'git init' in str(err)
        )

coding_store.dat_rang_buoc(SID, thu_muc_id=repo_entry['id'])
check('gắn thư mục có git thì cwd chính là nó', coding_store.cwd_cua_phien(SID) == REPO_PATH)

try:
    coding_store.dat_rang_buoc(SID, muc_quyen='toan-quyen-nhe')
    check('mức quyền không có thật bị từ chối', False)
except coding_store.LoiCoding:
    check('mức quyền không có thật bị từ chối', True)

coding_store.dat_rang_buoc(SID, muc_quyen='full')
check('đổi mức quyền thì áp dụng ngay', coding_store.muc_quyen_cua_phien(SID) == 'full')

try:
    coding_store.dat_rang_buoc('phienkhac', thu_muc_id='khong-co-id-nay')
    check('gắn id không có trong sổ bị từ chối', False)
except coding_store.LoiCoding:
    check('gắn id không có trong sổ bị từ chối', True)

# Part 3: worktree.
tree = coding_store.tao_worktree(SID)
tree_dir = tree['worktree']
check('worktree đã được tạo trên đĩa', Path(tree_dir).is_dir())
check(
    'worktree đi trên một nhánh mới, không checkout nhánh gốc',
    tree['nhanh'].startswith('naota/') and tree['nhanh'] != 'main',
)
check('cwd của phiên chuyển vào worktree', coding_store.cwd_cua_phien(SID) == tree_dir)
check('cây chính vẫn đứng ở nhánh gốc', coding_store.nhanh_hien_tai(REPO) == 'main')
check(
    'tạo lần hai thì không thêm worktree nữa', coding_store.tao_worktree(SID).get('da_co') is True
)

# Uncommitted work in the worktree: removal must REFUSE and say where it is kept.
Path(tree_dir, 'dang-lam-do.txt').write_text('viết dở', encoding='utf-8')
refused = coding_store.go_worktree(SID)
check('còn việc dở thì không gỡ worktree', refused.get('da_go') is False and refused.get('giu_tai'))
check('worktree vẫn nằm trên đĩa', Path(tree_dir).is_dir())

check('ép thì gỡ được', coding_store.go_worktree(SID, ep=True).get('da_go') is True)
check('gỡ xong cwd trở về repo', coding_store.cwd_cua_phien(SID) == REPO_PATH)

# Part 4: restore points.
first_point = coding_store.tao_diem_hoi(SID)
check('điểm hồi đầu mang số 1', first_point['tag'].endswith('/1'))
Path(REPO, 'README.md').write_text('đã sửa\n', encoding='utf-8')
git(['commit', '-qam', 'sua'], REPO)
check('điểm hồi kế mang số 2', coding_store.tao_diem_hoi(SID)['tag'].endswith('/2'))
check('sổ giữ đủ hai mốc', len(coding_store.danh_sach_diem_hoi(SID)) == 2)

try:
    coding_store.rollback(SID, 'naota/phienkhac/1')
    check('rollback về tag của phiên khác bị từ chối', False)
except coding_store.LoiCoding:
    check('rollback về tag của phiên khác bị từ chối', True)

coding_store.rollback(SID, first_point['tag'])
readme = Path(REPO, 'README.md').read_text(encoding='utf-8')
check('rollback đưa nội dung file về đúng mốc', readme == 'xin chao\n')

# Part 5: switching folders mid-way. The folder id once lived in the session's CHANNEL NAME,
# so switching folders left the session filed under the old one. Now the folder is only a
# binding that can change, and the old folder's worktree has to be let go.
coding_store.dat_rang_buoc(SID, thu_muc_id=repo_entry['id'])
coding_store.tao_worktree(SID)
check('lúc này phiên có worktree', bool(coding_store.rang_buoc(SID).get('worktree')))
coding_store.dat_rang_buoc(SID, thu_muc_id=plain['id'])
check('đổi thư mục thì bỏ worktree cũ', coding_store.rang_buoc(SID).get('worktree') == '')
check('và cwd theo thư mục mới', coding_store.cwd_cua_phien(SID) == PLAIN_PATH)
coding_store.dat_rang_buoc(SID, thu_muc_id='')
check('bỏ gắn thư mục thì cwd rỗng, vẫn chat được', coding_store.cwd_cua_phien(SID) == '')

# Part 6: removing a folder from the ledger leaves the disk alone.
check('bỏ thư mục khỏi sổ trả True', coding_store.bo_thu_muc(repo_entry['id']) is True)
check('MÃ NGUỒN TRÊN ĐĨA VẪN CÒN NGUYÊN', Path(REPO, 'README.md').is_file())
check('bỏ lần nữa id đã bỏ thì trả False', coding_store.bo_thu_muc(repo_entry['id']) is False)

# Part 7: the prompt block added to each chat turn.
coding_store.dat_rang_buoc(SID, thu_muc_id=plain['id'], muc_quyen='auto')
block = coding_store.khoi_prompt(SID)
check('khối prompt ghi rõ thư mục làm việc', PLAIN_PATH in block)
check('mức Tự động dặn KHÔNG commit/push/deploy', 'KHÔNG commit' in block)
coding_store.dat_rang_buoc(SID, muc_quyen='suggest')
block = coding_store.khoi_prompt(SID)
check(
    'chế độ Plan bảo engine đưa kế hoạch rồi dừng',
    'KHÔNG sửa file' in block and 'KẾ HOẠCH' in block.upper(),
)
coding_store.dat_rang_buoc(SID, muc_quyen='full')
check(
    'mức Toàn quyền ghi rõ được commit/push/deploy', 'Toàn quyền' in coding_store.khoi_prompt(SID)
)
coding_store.dat_rang_buoc(SID, thu_muc_id='')
check('phiên không gắn thư mục thì prompt không thêm khối nào', coding_store.khoi_prompt(SID) == '')

# Part 8: an old ledger (key `repos`, binding `repo`) is migrated.
# Old ledgers stored the resolved path, since adding a folder always resolves it. On macOS the
# temp dir lives behind the /var -> /private/var link, so the raw REPO is not what 0.63.0 wrote.
old_ledger = {
    'version': 1,
    'repos': [{'id': 'cu1', 'ten': 'du-an-cu', 'duong_dan': REPO_PATH, 'brain': 'b1'}],
    'phien': {'phiencu': {'repo': 'cu1', 'muc_quyen': 'full'}},
}
coding_store.STORE_PATH.write_text(json.dumps(old_ledger, ensure_ascii=False), encoding='utf-8')
legacy = coding_store.danh_sach_thu_muc('b1')
check('đọc sổ cũ vẫn thấy thư mục cũ', len(legacy) == 1 and legacy[0]['id'] == 'cu1')
check(
    'ràng buộc cũ `repo` chuyển thành `thu_muc`',
    coding_store.rang_buoc('phiencu').get('thu_muc') == 'cu1',
)
check('phiên cũ vẫn ra đúng cwd', coding_store.cwd_cua_phien('phiencu') == REPO_PATH)

# Part 8b: one session bound to SEVERAL folders. Real work often spans folders at once (code
# and docs, an app and its shared library), so forcing a single choice makes the user keep
# switching back and forth mid-task.
check('phiên cũ một thư mục đọc ra thành danh sách một phần tử', ids_bound('phiencu') == ['cu1'])

side_dir = Path(REPO).parent / 'thu-muc-phu'
side_dir.mkdir(exist_ok=True)
SIDE_PATH = str(side_dir.resolve())
main_entry = coding_store.them_thu_muc(REPO, brain='bn', ten='chinh')
side_entry = coding_store.them_thu_muc(str(side_dir), brain='bn', ten='phu')
both = [main_entry['id'], side_entry['id']]
MULTI = 'pnhieu'


def bind(**fields):
    coding_store.dat_rang_buoc(MULTI, **fields)


bind(thu_muc_ids=both)
check('gắn hai thư mục một lúc được', ids_bound(MULTI) == both)
check(
    'thư mục đứng đầu là thư mục chính, cwd theo nó', coding_store.cwd_cua_phien(MULTI) == REPO_PATH
)
check(
    'trường cũ `thu_muc` vẫn chỉ đúng thư mục chính (mã cũ không vỡ)',
    coding_store.rang_buoc(MULTI).get('thu_muc') == main_entry['id'],
)

block = coding_store.khoi_prompt(MULTI)
check('prompt ghi rõ thư mục làm việc', f'Thư mục làm việc: {REPO_PATH}' in block)
check('prompt kê thư mục phụ bằng đường dẫn tuyệt đối', SIDE_PATH in block)
check('và dặn dùng đường dẫn tuyệt đối', 'ĐƯỜNG DẪN TUYỆT ĐỐI' in block)

# Unticking the main folder promotes the next one, so the session keeps a place to stand.
bind(thu_muc_ids=[side_entry['id']])
check(
    'bỏ thư mục chính thì thư mục còn lại lên thay', coding_store.cwd_cua_phien(MULTI) == SIDE_PATH
)
check(
    'còn một thư mục thì prompt không bịa ra phần thư mục phụ',
    'Thư mục khác cũng thuộc việc này' not in coding_store.khoi_prompt(MULTI),
)

bind(thu_muc_ids=[])
check('bỏ hết thì quay về chat trong bộ não', coding_store.cwd_cua_phien(MULTI) == '')

bind(thu_muc_ids=[*both, main_entry['id']])
check('id lặp bị bỏ, thứ tự giữ nguyên', ids_bound(MULTI) == both)

rejection = ''
try:
    bind(thu_muc_ids=[main_entry['id'], 'khong-co-that'])
except coding_store.LoiCoding as err:
    rejection = str(err)
check('id không có trong sổ thì từ chối, không ghi bừa', 'không có trong sổ' in rejection)
check('sau lần từ chối đó ràng buộc cũ còn nguyên', ids_bound(MULTI) == both)

# Adding or removing a SIDE folder must not lose the main folder's worktree in use.
bind(thu_muc_ids=[main_entry['id']])
bind(worktree='/tmp/gia-worktree', nhanh='nhanh-x')
bind(thu_muc_ids=both)
binding = coding_store.rang_buoc(MULTI)
check(
    'thêm thư mục phụ không xoá worktree và nhánh của thư mục chính',
    binding.get('worktree') == '/tmp/gia-worktree' and binding.get('nhanh') == 'nhanh-x',
)
bind(thu_muc_ids=both[::-1])
binding = coding_store.rang_buoc(MULTI)
check(
    'nhưng đổi thư mục chính thì worktree và nhánh cũ được dọn',
    not binding.get('worktree') and not binding.get('nhanh'),
)

# Part 9: a corrupt ledger does not take the whole page down.
coding_store.STORE_PATH.write_text('{ khong phai json', encoding='utf-8')
check('sổ hỏng thì đọc ra sổ trống, không ném lỗi', coding_store.danh_sach_thu_muc() == [])
check(
    'sổ hỏng được đổi tên để xem lại sau',
    coding_store.STORE_PATH.with_suffix('.json.hong').is_file(),
)

print()
if failed:
    print(f'FAIL {len(failed)} test: ' + ', '.join(failed))
    sys.exit(1)
print('TẤT CẢ PASS')
