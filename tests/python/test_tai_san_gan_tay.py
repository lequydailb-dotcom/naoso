"""Documents and links the USER attaches to a conversation by hand.

    python tests/run.py tai_san_gan_tay

The bug: the "In this conversation" panel already detected files and links on its own, but
there was no way to add one yourself, while the Project panel right beside it had one.

Three decisions worth guarding, because each has a wrong version that looks more reasonable:

1. MERGE the two sources when reading, never replace. The detector keeps working (it even finds
   a chat from last month), and a person can still attach what it misses (a file Naota wrote
   quietly mid-turn). On a duplicate the HAND-ATTACHED row wins: only it has an id to remove
   and pin.

2. The brain comes from the SESSION, never from the client, exactly like the project route.
   Letting the client name the brain would let one chat point at another brain's files and
   defeat `_safe_path` with DATA rather than a code bug, which no fence would ever catch.

3. Naota must SEE what was attached. Without injecting it into the system prompt the add button
   is a list to look at: someone attaches the price list, asks right away, and Naota answers as
   if it had never seen it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-gantay-'))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import sessions as sessions_mod  # noqa: E402
from sessions import get_store  # noqa: E402

fails = []


def check(name, cond, them=''):
    line = ('ok   ' if cond else 'FAIL ') + name
    if not cond:
        if them:
            line += f'  [{them}]'
        fails.append(name)
    print(line)


# A private brain in a temp folder, isolated the same way as test_tai_san_cuoc_chat: writing
# into the default brain would scatter real files into the `brains/` of whoever runs this, CI
# included.
BRAIN = tempfile.mkdtemp(prefix='naota-brain-gantay-')
broot = Path(BRAIN)
SOURCES = broot / '06 - Sources'
# PIN the browsing ceiling to this brain. Unset, `_files_ceiling` lets bare localhost reach the
# whole disk (the machine owner is trusted), relative paths start at "/" rather than the brain,
# and the test would measure a setup unlike the one the UI actually runs.
os.environ['NAOTA_FILES_ROOT'] = BRAIN
for folder in (SOURCES, broot / '05 - Projects'):
    folder.mkdir(parents=True, exist_ok=True)
(SOURCES / 'bang-gia.md').write_text('Nước mắm 500ml: 120k', encoding='utf-8')
(SOURCES / 'brief.md').write_text('Brief landing', encoding='utf-8')
(SOURCES / 'anh.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'0' * 16)
(broot / '05 - Projects' / 'ke-hoach.md').write_text('# Kế hoạch', encoding='utf-8')

PRICE = '06 - Sources/bang-gia.md'
RIVAL = 'https://doi-thu-mau.vn/'
st = get_store()
SID = 'cuoc-gan-tay'


def new_session(sid):
    st.get_or_create(sid, brain=BRAIN, engine='cli', model='x')


new_session(SID)
st.append_message(
    SID,
    'assistant',
    'Xong rồi:\n- [Kế hoạch quý 4](05 - Projects/ke-hoach.md)\n'
    'Tham khảo https://noi-that-mau.vn/bang-gia nhé.',
)

c = TestClient(main.app, base_url='http://127.0.0.1')
API = f'/sessions/{SID}/assets'


def add_file(path, api=API):
    return c.post(api + '/files', data={'path': path})


def add_link(url, label=None, api=API):
    form = {'url': url} if label is None else {'url': url, 'label': label}
    return c.post(api + '/links', data=form)


def listing():
    return c.get(API, params={'brain': BRAIN}).json()


def file_action(fid, action, **form):
    return c.post(f'{API}/files/{fid}/{action}', data=form or None)


# ---- 1. Adding a file: it goes through the path fence and must exist ----
resp = add_file(PRICE)
check(
    'thêm được file có thật trong brain',
    resp.status_code == 200 and resp.json().get('ok'),
    resp.text,
)
FID = resp.json().get('id')

check(
    'file không có trong brain thì từ chối', add_file('06 - Sources/khong-co.md').status_code == 404
)
# The path fence is the only thing keeping a chat from pointing outside the brain. It must say
# NO at the write door, not leave the error to blow up at read time.
check('đường dẫn trèo ra ngoài trần bị chặn', add_file('../../etc/passwd').status_code == 400)
# An empty path resolves to the ceiling folder itself, and a folder "exists": unblocked, a row
# could point at a directory and break once pinned.
#
# 422 COUNTS AS A PASS: fastapi 0.141 treats an empty form field as NOT SENT, so `path: str =
# Form(...)` is stopped at parameter validation and the function is never entered. fastapi
# 0.115 applied that rule only to query/header and read form bodies with a plain `.get()`, so
# the empty string reached the function, which returned 404. Two routes to the same outcome:
# nothing gets attached. The check measures that outcome, not the number. The `is_file()` fence
# inside the function is still measured by the folder case just below, which sends a REAL path.
check('đường dẫn rỗng bị từ chối', add_file('').status_code in (404, 422))
# 2026-11-12 (owner: "chọn được cả thư mục"): a real folder is accepted as ONE row whose path
# ends in "/". The full behaviour is in test_folder_documents.py; here it is added and removed
# again so the counts below stay as they were.
folder_resp = add_file('06 - Sources')
folder_id = folder_resp.json().get('id')
stored = [row['path'] for row in st.list_session_files(SID) if row['id'] == folder_id]
check(
    'a folder is accepted and stored with a trailing slash',
    folder_resp.status_code == 200
    and folder_resp.json().get('dir') is True
    and stored == ['06 - Sources/'],
    folder_resp.text,
)
file_action(folder_id, 'delete')
check(
    'phiên không tồn tại trả 404',
    add_file(PRICE, api='/sessions/khong-co-that/assets').status_code == 404,
)
check(
    'thêm CÙNG file lần hai trả lại id cũ, không đẻ bản ghi trùng',
    add_file(PRICE).json().get('id') == FID and len(st.list_session_files(SID)) == 1,
)

# ---- 2. Adding a link: http/https only ----
resp = add_link(RIVAL, 'Mẫu tham khảo')
check('thêm được link', resp.status_code == 200 and resp.json().get('ok'), resp.text)
LID = resp.json().get('id')
# Without this fence `javascript:` would land in the list and render as a clickable link right
# in the UI: an XSS trap the user pasted in themselves.
for label, url in (
    ('javascript: bị từ chối', 'javascript:alert(1)'),
    ('file: bị từ chối', 'file:///etc/passwd'),
):
    check(label, add_link(url).status_code == 400)

# ---- 3. The list MERGES both sources ----
data = listing()
by_name = {row['name']: row for row in data['files']}
price_row = by_name.get('bang-gia.md', {})
check('file gắn tay có trong danh sách', 'bang-gia.md' in by_name)
check(
    'và được đánh dấu là gắn tay (có id để gỡ/ghim)',
    price_row.get('manual') is True and price_row.get('id') == FID,
)
check('file Naota tự dò ra vẫn còn nguyên', 'ke-hoach.md' in by_name)
check('và KHÔNG bị đánh dấu gắn tay', by_name.get('ke-hoach.md', {}).get('manual') is False)
# What you deliberately attached belongs where the eye lands first.
check('phần gắn tay đứng TRƯỚC phần tự dò', data['files'][0]['manual'] is True)
check('có đường dẫn theo gốc brain để hiện cho người đọc', price_row.get('brain_path') == PRICE)
by_url = {row['url']: row for row in data['links']}
rival_row = by_url.get(RIVAL, {})
check(
    'link gắn tay có, kèm nhãn',
    rival_row.get('manual') is True and rival_row.get('label') == 'Mẫu tham khảo',
)
check(
    'link Naota dò ra vẫn còn',
    by_url.get('https://noi-that-mau.vn/bang-gia', {}).get('manual') is False,
)

# Hand-attaching the SAME file the detector also found: only ONE row may show, and it must be the
# hand-attached one, since the detected row has no id and its remove button would seem broken.
add_file('05 - Projects/ke-hoach.md')
dupes = [row for row in listing()['files'] if row['name'] == 'ke-hoach.md']
check('file vừa gắn tay vừa được dò ra chỉ hiện MỘT hàng', len(dupes) == 1, len(dupes))
check('và hàng đó là bản gắn tay (có nút gỡ)', dupes and dupes[0].get('manual') is True)
file_action(dupes[0]['id'], 'delete')

# ---- 4. Pictures, and files that moved away ----
add_file('06 - Sources/anh.png')
picture = next(row for row in listing()['files'] if row['name'] == 'anh.png')
check('ảnh gắn tay được đánh dấu là ảnh', picture['image'] is True)

brief = SOURCES / 'brief.md'
brief.write_text('x', encoding='utf-8')
add_file('06 - Sources/brief.md')
brief.unlink()
gone = [row for row in listing()['files'] if row['path'].endswith('brief.md')]
# Attaching is a DELIBERATE act. Dropping it silently makes people think their action was
# swallowed, when in fact the file was moved.
check('file gắn tay đã bị xoá vẫn Ở LẠI danh sách', len(gone) == 1)
check('và được đánh dấu là không còn', gone and gone[0]['exists'] is False)

# ---- 5. Pinning and removing ----
check('ghim được', file_action(FID, 'pin', pinned='1').json().get('ok'))
pinned_now = next(row for row in listing()['files'] if row.get('id') == FID)['pinned']
check('và trạng thái ghim đọc lại đúng', pinned_now is True)
check('bỏ ghim được', file_action(FID, 'pin', pinned='0').json().get('ok'))

check('gỡ link được', c.post(f'{API}/links/{LID}/delete').json().get('ok'))
check(
    'gỡ rồi thì không còn trong danh sách gắn tay',
    RIVAL not in [row['url'] for row in st.list_session_links(SID)],
)
# Removing from the chat must NOT touch the file on disk: it lives in the brain on its own terms.
file_action(FID, 'delete')
check('gỡ file khỏi cuộc KHÔNG xoá file trên đĩa', (SOURCES / 'bang-gia.md').is_file())

# An id from another chat cannot be removed through this chat's route.
new_session('cuoc-khac')
foreign = st.add_session_file('cuoc-khac', PRICE)
check(
    'id của cuộc khác không gỡ được qua route của cuộc này',
    file_action(foreign, 'delete').json().get('ok') is False
    and len(st.list_session_files('cuoc-khac')) == 1,
)

# ---- 6. Deleting a conversation takes its attachments with it (foreign key) ----
st.delete('cuoc-khac')
check(
    'xoá hội thoại thì tài liệu gắn tay đi theo, không để lại hàng mồ côi',
    not st.list_session_files('cuoc-khac'),
)

# ---- 7. Naota SEES what was attached: the point that makes the add button mean anything ----
new_session('cuoc-prompt')
check('chưa gắn gì thì không có khối nào chen vào prompt', main._session_block('cuoc-prompt') == '')
price_id = st.add_session_file('cuoc-prompt', PRICE, 'Bảng giá')
st.add_session_link('cuoc-prompt', RIVAL, 'Mẫu')
block = main._session_block('cuoc-prompt')
check('gắn rồi thì tên file có trong prompt', 'Bảng giá' in block, block[:200])
check('link cũng có trong prompt', RIVAL in block)
# Unpinned means only the NAME is known. Preloading every file's content would quietly burn
# tokens on every chat.
check('chưa ghim thì KHÔNG nạp nội dung', '120k' not in block)
st.set_session_file_pinned('cuoc-prompt', price_id, True)
block = main._session_block('cuoc-prompt')
# Once the price list is pinned, people expect Naota to KNOW the prices, not just the file name.
check('ghim thì nạp luôn nội dung', '120k' in block, block[:300])


def prompt(**extra):
    return main.build_system_prompt(BRAIN, include_memory=False, include_skills=False, **extra)


check('khối của cuộc được ghép vào system prompt', '120k' in prompt(session_id='cuoc-prompt'))
check('không truyền session_id thì không ghép gì', '120k' not in prompt())

# ---- 8. A count ceiling: a chat that runs for a month does not quietly balloon ----
CAP = sessions_mod.SESSION_ASSETS_MAX
new_session('cuoc-tran')
for i in range(CAP):
    st.add_session_link('cuoc-tran', f'https://vd.vn/{i}')
over = st.add_session_link('cuoc-tran', 'https://vd.vn/qua-tran')
check(
    'chạm trần thì thêm nữa bị từ chối',
    over is None and len(st.list_session_links('cuoc-tran')) == CAP,
)
check(
    'và route trả lỗi rõ ràng chứ không im lặng nuốt',
    add_link('https://vd.vn/qua-tran', api='/sessions/cuoc-tran/assets').status_code == 400,
)

# ---- 9. media_gc must not sweep away documents the user attached ----
check(
    'đường dẫn gắn tay nằm trong danh sách GIỮ của media_gc',
    PRICE in get_store().all_session_file_paths(),
)

print('')
if fails:
    print(f'ĐỎ {len(fails)} mục')
    sys.exit(1)
print('Tất cả xanh.')
