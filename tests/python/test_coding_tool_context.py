"""An engine WITHOUT native file tools must still reach the source tree of a Coding session.

    python tests/run.py coding_tool_context

This removes a hard block (spec section 2.2). The Coding page moves `cwd` to the repo, but only
the CLI engines benefit, since only they have native file tools. API engines read and write
through `mcp_hub`, and the hub always took `vault_root = brain`, so such an engine sitting in a
Coding session could not open a single file of the repo. (It was first seen with
`chatgpt-web`, which is gone now.)

The most important check is NOT "the repo is readable" but **an ordinary chat session does not
change at all**. Loosening a fence is easy to overdo; this change may only take effect inside a
coding session.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-codingctx-')
os.environ['NAOTA_STATE_DIR'] = STATE

import coding_store  # noqa: E402
import coding_ctx  # noqa: E402
import mcp_hub  # noqa: E402

errors = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        errors.append(label)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def commit_all(repo):
    """git init the folder and commit everything in it."""
    for args in (
        ['init', '-q'],
        ['config', 'user.email', 't@t'],
        ['config', 'user.name', 't'],
        ['add', '-A'],
        ['commit', '-qm', 'đầu'],
    ):
        subprocess.run(
            ['git', *args],
            cwd=str(repo),
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def session_context(session):
    return coding_ctx.CodingToolContext.from_session(session)


# A brain and a real git repo, in two separate places.
BRAIN = Path(STATE) / 'brain'
BRAIN_NOTE = BRAIN / 'notes' / 'ghi-chu.md'
write(BRAIN_NOTE, 'ghi chú trong brain')

REPO = Path(STATE) / 'du-an'
REPO_ROOT = str(REPO.resolve())
AUTH = REPO / 'server' / 'auth.py'
write(AUTH, 'def login():\n    return None\n')
commit_all(REPO)

main_folder = coding_store.them_thu_muc(str(REPO), brain='brain', ten='du-an')
SID = 'phien-coding-1'
PLAIN_SID = 'phien-chat-thuong'
coding_store.dat_rang_buoc(SID, thu_muc_id=main_folder['id'])


# Part 1: CodingToolContext reads the right ledger.
ctx = session_context(SID)
check('phiên coding thì có workspace_root', ctx.active)
check('workspace_root chính là repo', Path(ctx.workspace_root) == REPO.resolve())
check('nhận ra thư mục là repo git', ctx.is_git_repo)
check('mức quyền ban đầu là auto, không phải full', ctx.permission_mode == 'auto')
check('auto được ghi', ctx.cho_ghi)
check('auto được chạy lệnh', ctx.cho_chay_lenh)

coding_store.dat_rang_buoc(SID, muc_quyen='suggest')
plan_ctx = session_context(SID)
check('suggest thì không được ghi', not plan_ctx.cho_ghi)
check('suggest thì không được chạy lệnh', not plan_ctx.cho_chay_lenh)
coding_store.dat_rang_buoc(SID, muc_quyen='auto')

summary = ctx.mo_ta()
check('mô tả đưa vào prompt có ghi thư mục', REPO_ROOT in summary)
check('mô tả đưa vào prompt có ghi mức quyền', 'auto' in summary)
check('một thư mục thì danh sách gốc chỉ có nó', ctx.workspace_roots == (REPO_ROOT,))


# Part 1b: SEVERAL folders in one session.
# A CLI engine only gets the MAIN folder, because its native file tools follow `cwd` and a
# process can stand in one place only. An engine going through the hub runs no process, so that
# limit does not apply to it; ignoring that would quietly let it read less than the very
# folders the Coding page just promised belong to this task.
REPO2 = Path(STATE) / 'du-an-hai'
REPO2_ROOT = str(REPO2.resolve())
UTIL = REPO2 / 'lib' / 'util.py'
write(UTIL, 'X = 1\n')
side_folder = coding_store.them_thu_muc(str(REPO2), brain='brain', ten='du-an-hai')
coding_store.dat_rang_buoc(SID, thu_muc_ids=[main_folder['id'], side_folder['id']])

multi = session_context(SID)
roots = multi.workspace_roots
check('gắn hai thư mục thì cả hai nằm trong danh sách gốc', set(roots) == {REPO_ROOT, REPO2_ROOT})
check('thư mục chính đứng đầu', roots[0] == REPO_ROOT)
check('workspace_root (số ít) vẫn là thư mục chính', multi.workspace_root == REPO_ROOT)
check('mô tả cho prompt có cả thư mục phụ', REPO2_ROOT in multi.mo_ta())
check('goc_file_cua_phien trả đúng danh sách ấy', coding_ctx.goc_file_cua_phien(SID) == roots)
check('phiên thường thì goc_file_cua_phien rỗng', coding_ctx.goc_file_cua_phien(PLAIN_SID) == ())


def hub_path(rel, root):
    return mcp_hub._safe_path(str(BRAIN), rel, workspace_root=root)


# The hub has to reach files in the SIDE folder too, not just the main one.
check('hub đọc được file ở thư mục phụ', hub_path('lib/util.py', list(roots)) == UTIL.resolve())
check(
    'hub vẫn đọc đúng file ở thư mục chính',
    hub_path('server/auth.py', list(roots)) == AUTH.resolve(),
)
check(
    'file có thật trong brain thì brain vẫn được ưu tiên',
    hub_path('notes/ghi-chu.md', list(roots)) == BRAIN_NOTE.resolve(),
)
check(
    'truyền một chuỗi vẫn chạy như trước (chỗ gọi cũ không phải sửa)',
    hub_path('server/auth.py', str(REPO)) == AUTH.resolve(),
)
check(
    'danh sách rỗng nghĩa là không có gốc làm việc, giống None',
    mcp_hub._goc_lam_viec([]) == [] and mcp_hub._goc_lam_viec(None) == [],
)

# Back to a single folder for the parts below.
coding_store.dat_rang_buoc(SID, thu_muc_ids=[main_folder['id']])


# Part 2: a session that is not a coding session is empty, and that is normal.
plain = session_context(PLAIN_SID)
check('phiên thường thì không active', not plain.active)
check('phiên thường thì workspace_root rỗng', plain.workspace_root == '')
check('phiên thường thì mô tả rỗng, không chèn rác vào prompt', plain.mo_ta() == '')
check('session_id rỗng không gây lỗi', not session_context('').active)
check('session_id None không gây lỗi', not session_context(None).active)


# Part 3: the path fence with two roots.
def call_tool(tool, args, root=None):
    """Run one built-in hub tool with the brain as vault and `root` as workspace."""
    _tools, route = mcp_hub._builtin_tools('full', str(BRAIN), workspace_root=root)
    return asyncio.run(route[tool]['call'](args))


def read(rel, root=None):
    return call_tool('naota_read_file', {'path': rel}, root)


check(
    'không có workspace: đọc được file trong brain',
    'ghi chú trong brain' in read('notes/ghi-chu.md'),
)
reply = read('server/auth.py')
check('không có workspace: file của repo không đọc được (như cũ)', reply.startswith('ERROR:'))
# A relative path like this, joined to the brain, is still valid AS TEXT; there is simply no
# file there, so the error says "no file", not "outside". That is why the two-root fence must
# test EXISTENCE and not only containment.
check('không có workspace: báo là không có file, không phải nằm ngoài', 'không có file' in reply)
reply = read('../../../etc/passwd')
check(
    'không có workspace: thoát khỏi brain vẫn bị chặn với câu cũ',
    'nằm ngoài bộ não đang làm việc' in reply,
)

ws = REPO_ROOT
check('có workspace: đọc được file trong repo', 'def login()' in read('server/auth.py', ws))
check(
    'có workspace: vẫn đọc được file trong brain (gốc cũ không bị chiếm)',
    'ghi chú trong brain' in read('notes/ghi-chu.md', ws),
)

reply = read('../../../etc/passwd', ws)
check('có workspace: ra ngoài cả hai gốc vẫn bị chặn', reply.startswith('ERROR:'))
check(
    'có workspace: câu lỗi kể đủ mọi chỗ được đọc (spec 7.1)',
    'bộ não' in reply and 'thư mục làm việc' in reply,
)
check('có workspace: câu lỗi in thư mục làm việc để model biết đang ở đâu', ws in reply)


# Part 4: when both roots hold the path, the vault wins.
write(REPO / 'notes' / 'ghi-chu.md', 'BẢN TRONG REPO')
check(
    'cùng đường dẫn ở hai gốc thì vault thắng, không lặng lẽ đọc bản trong repo',
    'ghi chú trong brain' in read('notes/ghi-chu.md', ws),
)

# The root is chosen by EXISTENCE first and by PARENT FOLDER second. Without that step every
# repo path falls into the brain and gives "no file", the very block this parameter removes.
check('file chỉ có trong repo thì đọc từ repo', 'def login()' in read('server/auth.py', ws))
check('file chỉ có trong brain thì đọc từ brain', 'ghi chú' in read('notes/ghi-chu.md', ws))


# Part 5: writing follows the two roots as well and still blocks escapes.
def save(rel, text, root=None):
    return call_tool('naota_write_file', {'path': rel, 'content': text}, root)


save('server/moi.py', '# file mới\n', ws)
check(
    'có workspace: file mới vào repo vì brain không có thư mục server/',
    (REPO / 'server' / 'moi.py').is_file(),
)
check('có workspace: file mới không lạc vào brain', not (BRAIN / 'server' / 'moi.py').exists())
(BRAIN / 'chi-brain').mkdir(exist_ok=True)
save('chi-brain/moi.md', 'nháp', ws)
check(
    'có workspace: file mới trong thư mục chỉ brain có thì vào brain',
    (BRAIN / 'chi-brain' / 'moi.md').is_file(),
)


def only_in_repo(rel):
    return (REPO / rel).is_file() and not (BRAIN / rel).exists()


# When the parent folder exists under BOTH roots (notes/ is in brain and repo since part 4), a
# new file belongs to the repo, top-level files included: `moi_goc.py` created in a Coding
# session must not land at the brain root.
save('notes/moi.md', 'nháp', ws)
check(
    'có workspace: thư mục cha có ở cả hai gốc thì file mới vào repo', only_in_repo('notes/moi.md')
)
save('moi_goc.py', 'x = 1\n', ws)
check('có workspace: file mới ở gốc vào repo, không vào gốc brain', only_in_repo('moi_goc.py'))

reply = save('../../../tmp/ngoai.py', 'x', ws)
check('ghi ra ngoài cả hai gốc thì trả câu lỗi, không ném exception', reply.startswith('ERROR:'))
check('câu lỗi khi ghi cũng kể đủ chỗ được ghi', 'bộ não' in reply and 'thư mục làm việc' in reply)
check('câu lỗi khi ghi in thư mục làm việc', ws in reply)


# Part 6: listing a folder follows the two roots too.
def listing(rel, root=None):
    return call_tool('naota_list_dir', {'path': rel}, root)


check('có workspace: liệt kê được thư mục trong repo', 'auth.py' in listing('server', ws))
check('không có workspace: không liệt kê được thư mục repo', 'auth.py' not in listing('server'))


# Part 7: invariant, an ordinary session behaves exactly as before.
def tool_names(**extra):
    tools, _route = mcp_hub._builtin_tools('full', str(BRAIN), **extra)
    return [tool['fn'] for tool in tools]


baseline = tool_names()
check(
    'workspace_root=None cho đúng bộ tool như khi không truyền',
    baseline == tool_names(workspace_root=None),
)
check('có workspace cũng không thêm bớt tool nào', baseline == tool_names(workspace_root=ws))


# Part 8: the cache key has to include the workspace, or two repos would share one route.
# Test the BEHAVIOUR rather than a string in the key: the old check pinned the exact expression
# `str(workspace_root or "")`, so moving the root from ONE string to a LIST turned it red even
# though the key still told them apart. What matters is that different roots give different keys.
hub_source = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
check(
    'hai bộ gốc khác nhau cho hai khoá cache khác nhau (không chung route)',
    mcp_hub._ten_goc([str(REPO)]) != mcp_hub._ten_goc([str(REPO), str(REPO2)]),
)
check(
    'không có gốc nào thì khoá rỗng, phiên chat thường giữ nguyên khoá',
    mcp_hub._ten_goc(None) == '' and mcp_hub._ten_goc([]) == '',
)
check('khoá cache của discover_all tính cả gốc làm việc', '_ten_goc(workspace_root)' in hub_source)
check(
    'discover_all chuyển workspace_root xuống _builtin_tools',
    'workspace_root=workspace_root)' in hub_source,
)


# Part 9: a broken ledger must not kill a chat turn.
class BrokenLedger:
    def cwd_cua_phien(self, *args, **kwargs):
        raise RuntimeError('sổ hỏng')


real_ledger = coding_ctx.coding_store
coding_ctx.coding_store = BrokenLedger()
try:
    check('kho coding hỏng thì trả context rỗng, không ném lỗi', not session_context(SID).active)
finally:
    coding_ctx.coding_store = real_ledger


# Part 10: coding_ctx must not drag half the server along.
ctx_source = (SERVER / 'coding_ctx.py').read_text(encoding='utf-8')
for banned in ('import main', 'from main', 'fastapi', 'import mcp_hub'):
    check(f"coding_ctx thuần, không '{banned}'", banned not in ctx_source)

print()
if errors:
    print(f'THẤT BẠI {len(errors)}: {errors}')
    sys.exit(1)
print('OK - test_coding_tool_context: tất cả pass')
