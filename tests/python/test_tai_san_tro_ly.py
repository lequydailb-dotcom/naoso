"""Documents and links attached to ONE ASSISTANT.

    python tests/run.py tai_san_tro_ly

The request: an agent should also take files and links, the way a conversation's project
does. Projects and conversations had this; assistants did not, so keeping an assistant aware of
a price list meant pasting it into every conversation.

Four decisions are guarded, because each has a wrong version that looks more reasonable:

1. STORAGE is the assistant file's own frontmatter, not SQLite like projects. An assistant is a
   file in the brain: exported to someone else, copied to a new machine with the brain, or
   edited by hand, it must keep its list. Stored in a DB, an assistant handed to someone else
   becomes an empty shell.

2. KEEP EVERY OTHER KEY. Six routes here rewrite the assistant file; forgetting the body or the
   other frontmatter keys means attaching one file wipes the prompt or the skill list.

3. `brain` must travel with every call. Projects and conversations live in the DB so the server
   can look up their brain; an assistant cannot, and without it every action lands in the
   default brain, silently and wrongly.

4. Attached means the assistant SEES it. Not injected into its system prompt, the list is just
   for show: the user attaches a price list, asks straight away, and the assistant answers as if
   it had seen nothing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tsag-state-'))

from fastapi.testclient import TestClient  # noqa: E402
import agent_assets  # noqa: E402
import main  # noqa: E402

fails = []
PRICE_FILE = 'sources/bang-gia.md'
PRICE_LINK = 'https://noi-that-mau.vn/gia'
PRICE_TEXT = 'Nước mắm 500ml: 120k'


def check(name, cond, them=''):
    detail = f'  [{them}]' if not cond and them else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


# ---- 0. Pure functions: the store lives in the meta, no brain needed ----
meta = {'type': 'agent', 'name': 'Người viết', 'skills': ['viet-email']}
meta, price_id = agent_assets.them_file(meta, PRICE_FILE)
meta, link_id = agent_assets.them_link(meta, PRICE_LINK, 'Bảng giá')
listed_files = agent_assets.doc(meta)['files']
check('thêm file rồi thì đọc ra đúng một hàng', len(listed_files) == 1)
check('tên file tự suy từ đường dẫn', listed_files[0]['name'] == 'bang-gia.md')
check(
    'KHÔNG đụng vào các khoá khác của frontmatter',
    meta.get('skills') == ['viet-email'] and meta.get('name') == 'Người viết',
    meta,
)
again, again_id = agent_assets.them_file(meta, PRICE_FILE)
check(
    'thêm CÙNG file lần hai trả id cũ, không đẻ hàng trùng',
    again_id == price_id and len(agent_assets.doc(again)['files']) == 1,
)
meta, done = agent_assets.ghim_file(meta, price_id, True)
check('ghim được', done and agent_assets.doc(meta)['files'][0]['pinned'] is True)
meta, done = agent_assets.ghim_file(meta, 'khong-co-id', True)
check('ghim một id không có thì trả False, không ném', done is False)
meta, done = agent_assets.go_link(meta, link_id)
check('gỡ link được', done and agent_assets.doc(meta)['links'] == [])
meta, done = agent_assets.go_file(meta, price_id)
check(
    'gỡ hết thì XOÁ hẳn khoá assets (đừng để lại khoá rỗng trong frontmatter)',
    'assets' not in meta,
    meta,
)

# The cap: this list goes into the prompt on EVERY turn and lives in a file people read by eye.
full_meta = {}
for index in range(agent_assets.TRAN_MOI_LOAI):
    full_meta, _ = agent_assets.them_file(full_meta, f'sources/f{index}.md')
try:
    agent_assets.them_file(full_meta, 'sources/qua-tran.md')
    check('chạm trần thì từ chối', False, 'không ném ValueError')
except ValueError:
    check('chạm trần thì từ chối', True)

# A badly hand-edited file (missing id, wrong types) must not take the whole page down.
hand_edited = {
    'assets': {
        'files': ['chuỗi lạc', {'name': 'thiếu path'}, {'path': 'sources/ok.md'}],
        'links': None,
    }
}
salvaged = agent_assets.doc(hand_edited)
check(
    'frontmatter sửa tay hỏng thì bỏ hàng rác, giữ hàng đọc được',
    len(salvaged['files']) == 1 and salvaged['files'][0]['path'] == 'sources/ok.md',
    salvaged,
)
check('và hàng thiếu id vẫn được cấp id để gỡ được', bool(salvaged['files'][0]['id']))

# ---- 1. Routes: a private brain in a temp folder ----
BRAIN = tempfile.mkdtemp(prefix='naota-brain-tsag-')
brain_dir = Path(BRAIN)
os.environ['NAOTA_FILES_ROOT'] = BRAIN  # pin the browse ceiling to exactly this brain
(brain_dir / 'sources').mkdir(parents=True, exist_ok=True)
(brain_dir / PRICE_FILE).write_text(PRICE_TEXT, encoding='utf-8')
(brain_dir / 'sources' / 'anh.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'0' * 16)

main.cfgmod.gate_active = lambda: False
client = TestClient(main.app, base_url='http://127.0.0.1')
in_brain = {'brain': BRAIN}


def save_agent(**fields):
    return client.post('/agents', data={**fields, 'brain': BRAIN})


created = save_agent(
    name='Nguoi viet',
    role='Viết bài',
    group='Marketing',
    prompt='Bạn viết bài bán hàng.',
    skills='viet-email',
)
SLUG = created.json()['slug']
API = f'/agents/{SLUG}/assets'


def post_asset(route, **fields):
    return client.post(API + route, data={**fields, 'brain': BRAIN})


def assets():
    return client.get(API, params=in_brain).json()


def prompt_of(slug=SLUG):
    return main._agent_chat_prompt(BRAIN, slug)


added = post_asset('/files', path=PRICE_FILE)
check(
    'thêm được file có thật trong brain',
    added.status_code == 200 and added.json().get('ok'),
    added.text,
)
FID = added.json().get('id')
check(
    'file không có trong brain thì từ chối',
    post_asset('/files', path='sources/khong-co.md').status_code == 404,
)
# The path guard is the only thing stopping an assistant pointing outside the brain, and it must
# say NO at the write door rather than letting an error blow up while building the prompt.
check(
    'đường dẫn trèo ra ngoài trần bị chặn',
    post_asset('/files', path='../../etc/passwd').status_code == 400,
)
# 2026-11-12 (owner: "chọn được cả thư mục"): a real folder is accepted as ONE row whose path ends
# in "/". The full behaviour is measured in test_folder_documents.py; here it is added and removed
# again so the counts below stay as they were.
folder_row = post_asset('/files', path='sources')
check(
    'a folder is accepted and stored with a trailing slash',
    folder_row.status_code == 200
    and folder_row.json().get('dir') is True
    and 'sources/' in [row['path'] for row in assets()['files']],
    folder_row.text,
)
post_asset(f"/files/{folder_row.json().get('id')}/delete")
check(
    'trợ lý không tồn tại trả 404',
    client.post(
        '/agents/khong-co-that/assets/files', data={'path': PRICE_FILE, 'brain': BRAIN}
    ).status_code
    == 404,
)
# The slug goes straight from the URL into a file name, so it must pass valid_slug first.
check(
    'slug trèo thư mục bị chặn',
    client.get('/agents/..%2F..%2Fetc/assets', params=in_brain).status_code in (400, 404),
)

added_link = post_asset('/links', url=PRICE_LINK, label='Bảng giá')
check(
    'thêm được link',
    added_link.status_code == 200 and added_link.json().get('ok'),
    added_link.text,
)
LID = added_link.json().get('id')
check(
    'javascript: bị từ chối',
    post_asset('/links', url='javascript:alert(1)').status_code == 400,
)

listing = assets()
check(
    'GET trả về đủ file và link', len(listing['files']) == 1 and len(listing['links']) == 1, listing
)
check('GET kèm tên trợ lý để vẽ đầu khung', listing.get('name') == 'Nguoi viet', listing)

# ---- 2. Six routes rewrite the assistant file: nothing else may be lost ----
agent_meta, agent_body = main._read_md(brain_dir / 'agents' / f'{SLUG}.md')
check(
    'prompt (thân file) còn nguyên sau khi gắn tài liệu',
    agent_body.strip() == 'Bạn viết bài bán hàng.',
    agent_body,
)
check(
    'skill và nhóm còn nguyên',
    agent_meta.get('skills') == ['viet-email'] and agent_meta.get('group') == 'Marketing',
    agent_meta,
)

# Editing the assistant and pressing Save: POST /agents rebuilds the meta from `previous`, so the
# documents must survive. Forgetting this means changing one word of the prompt after attaching
# wipes the whole list.
save_agent(
    name='Nguoi viet',
    role='Viết bài hay hơn',
    prompt='Bạn viết bài bán hàng.',
    skills='viet-email',
    slug=SLUG,
)
listing = assets()
check(
    'lưu lại trợ lý từ trình sửa KHÔNG làm mất tài liệu đã gắn', len(listing['files']) == 1, listing
)

# ---- 3. Pinning = LOADING THE CONTENT into the assistant's prompt ----
system_prompt = prompt_of()
check('chưa ghim thì prompt chỉ có TÊN file', PRICE_FILE in system_prompt)
check('và CHƯA có nội dung file', 'Nước mắm 500ml' not in system_prompt, system_prompt[-600:])
check('link cũng được liệt kê', PRICE_LINK in system_prompt)

post_asset(f'/files/{FID}/pin', pinned='1')
check('ghim rồi thì NỘI DUNG file nằm sẵn trong prompt', PRICE_TEXT in prompt_of())
# The project's four token caps are shared by all three places (main._liet_ke_tai_lieu), so an
# assistant has no way to load more than a project can.
assets_block_source = (
    (ROOT / 'server' / 'main.py')
    .read_text(encoding='utf-8')
    .split('def _agent_assets_block')[1][:900]
)
check('dùng chung trần token với project', '_liet_ke_tai_lieu' in assets_block_source)

# A pinned binary file is reported PLAINLY as not loadable. Skipping it silently would let the
# user pin it and believe the assistant read it.
image_row = post_asset('/files', path='sources/anh.png')
post_asset(f"/files/{image_row.json()['id']}/pin", pinned='1')
system_prompt = prompt_of()
check(
    'file nhị phân ghim vào thì nói rõ không nạp được',
    'binary' in system_prompt,
    system_prompt[-800:],
)

# An assistant with nothing attached must have NO empty block in its prompt: every extra line
# repeats on every turn.
bare_agent = save_agent(name='Trong tron', role='x', prompt='y')
check(
    'trợ lý chưa gắn gì thì prompt không có khối tài liệu',
    'TÀI LIỆU & LINK CỦA BẠN' not in prompt_of(bare_agent.json()['slug']),
)

# ---- 4. Removing: off the assistant, NOT deleted from disk ----
post_asset(f'/files/{FID}/delete')
remaining = assets()['files']
check('gỡ khỏi trợ lý thì hàng biến mất', all(row['id'] != FID for row in remaining), remaining)
check('nhưng file vẫn còn trong brain', (brain_dir / PRICE_FILE).exists())
post_asset(f'/links/{LID}/delete')
check('gỡ link được', assets()['links'] == [])

if fails:
    print(f'\nFAIL {len(fails)} muc: ' + ', '.join(fails))
    raise SystemExit(1)
print('\nOK - test_tai_san_tro_ly: tat ca pass')
