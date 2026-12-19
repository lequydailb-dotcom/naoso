"""Names for share links.

    python tests/run.py share_ten

The rule: a new link takes its name from the file's TITLE, the name can be edited right on the
Share page, and the search box finds links by name. Before this the Share page only showed the
file name, and since every small app lives in its own folder a whole batch of links read
"index.html" with no way to tell them apart.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-share-ten-')
_BRAINS = tempfile.mkdtemp(prefix='naota-share-ten-brains-')
os.environ['NAOTA_STATE_DIR'] = _STATE
os.environ['BRAINS_DIR'] = _BRAINS

BRAIN = os.path.join(_BRAINS, 'brain')
ROOT_DIR = Path(BRAIN)
REVENUE_TITLE = 'Bảng doanh thu & chi phí tháng 9'
PLAN_TITLE = 'Kế hoạch quý 4'


def ghi(rel, text):
    target = ROOT_DIR / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


_FIXTURES = {
    'apps/doanh-thu/index.html': (
        '<!doctype html><html><head><meta charset=utf-8>\n'
        '<TITLE>  Bảng doanh thu &amp; chi phí\n tháng 9 </TITLE></head><body>x</body></html>'
    ),
    'apps/lich/index.html': '<!doctype html><h1>Không có thẻ title</h1>',
    'notes/ke-hoach.md': '---\ntitle: "Kế hoạch quý 4"\ntags: [a]\n---\n# Tiêu đề phụ\n\nchữ',
    'notes/ghi-chu.md': '\n\n# Ghi chú họp sáng\n\nNội dung',
    'notes/thuan.md': 'chỉ có chữ, không có tiêu đề',
    'notes/so-lieu.txt': 'a,b,c',
}
for _rel, _body in _FIXTURES.items():
    ghi(_rel, _body)

import share_render  # noqa: E402
import share_store  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

cl = TestClient(main.app, base_url='http://127.0.0.1')
_loi = []


def check(name, cond, extra=None):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + ('' if extra is None else f'  [{extra}]'))
    _loi.append(name)


def title_of(rel):
    return share_render.tieu_de_file(ROOT_DIR / rel)


def stored_name(token):
    return share_store.get(token)['nhan']


def create_link(rel, **extra):
    return cl.post('/share/create', json={'brain': BRAIN, 'path': rel, **extra}).json()


def rename_link(token, name):
    return cl.post('/share/rename', json={'token': token, 'nhan': name}).json()


# ---- 1. Reading a title out of the file ----
got = title_of('apps/doanh-thu/index.html')
check('.html: lấy <title>, gỡ thực thể và gộp khoảng trắng', got == REVENUE_TITLE, got)
check(
    '.html không có <title>: rỗng (để rơi về tên thư mục/file)',
    title_of('apps/lich/index.html') == '',
)
check('.md: title trong frontmatter thắng tiêu đề #', title_of('notes/ke-hoach.md') == PLAN_TITLE)
check('.md: dòng # đầu tiên', title_of('notes/ghi-chu.md') == 'Ghi chú họp sáng')
for label, rel in (
    ('.md không tiêu đề: rỗng', 'notes/thuan.md'),
    ('đuôi khác: rỗng', 'notes/so-lieu.txt'),
    ('file không tồn tại: rỗng, không ném lỗi', 'khong-co.md'),
):
    check(label, title_of(rel) == '')
ghi('notes/dai.md', '# ' + 'x' * 500)
check('tiêu đề quá dài bị cắt còn 120 ký tự', len(title_of('notes/dai.md')) == 120)
fallback = share_render.ten_du_phong
check(
    'tên dự phòng: index.html lấy tên thư mục chứa nó',
    fallback('apps/lich/index.html') == 'lich' and fallback('notes/thuan.md') == 'thuan.md',
)

# ---- 2. The store: renaming ----
link = share_store.create(BRAIN, 'notes/thuan.md', 'Tên A')
tok = link['token']
check('tạo kèm tên thì giữ tên', link['nhan'] == 'Tên A')
renamed = share_store.rename(tok, '  Tên   mới  ')
check(
    'đổi tên: gọn khoảng trắng, lưu lại',
    bool(renamed) and renamed['nhan'] == 'Tên mới' and stored_name(tok) == 'Tên mới',
)
check(
    'đổi tên quá dài bị cắt còn 120 ký tự', len(share_store.rename(tok, 'y' * 300)['nhan']) == 120
)
check('tên rỗng: xoá tên tay, về tên tự động', share_store.rename(tok, '')['nhan'] == '')
check('token lạ: None', share_store.rename('khong-co', 'x') is None)

# ---- 3. Routes ----
html_tok = create_link('apps/doanh-thu/index.html')['token']
check('tạo link .html: tên tự lấy theo <title>', stored_name(html_tok) == REVENUE_TITLE)
bare_tok = create_link('apps/lich/index.html')['token']
check('không có tiêu đề: tên là thư mục chứa index.html', stored_name(bare_tok) == 'lich')
own_tok = create_link('notes/ghi-chu.md', nhan='Tên tự chọn')['token']
check('client gửi tên thì dùng tên đó', stored_name(own_tok) == 'Tên tự chọn')

# An older link with no name: the list works it out, without writing to the store.
old_tok = share_store.create(BRAIN, 'notes/ke-hoach.md', '')['token']
listed = {row['token']: row['ten'] for row in cl.get('/share/list').json()['items']}
check(
    'danh sách trả `ten` cho mọi link',
    listed[html_tok] == REVENUE_TITLE and listed[own_tok] == 'Tên tự chọn',
)
check(
    'link cũ không tên: danh sách tự lấy tiêu đề file',
    listed[old_tok] == PLAN_TITLE and stored_name(old_tok) == '',
)

reply = rename_link(html_tok, 'Báo cáo cho sếp')
check(
    'POST /share/rename đổi tên và trả tên mới',
    reply.get('ok') is True and reply.get('ten') == 'Báo cáo cho sếp',
)
check(
    'đổi về rỗng thì tên quay lại tiêu đề file',
    rename_link(html_tok, '').get('ten') == REVENUE_TITLE,
)
check('đổi tên token lạ: ok=false', rename_link('zz', 'x').get('ok') is False)

print()
if _loi:
    print(f'ĐỎ {len(_loi)} mục: ' + '; '.join(_loi[:6]))
    sys.exit(1)
print('Tất cả xanh.')
