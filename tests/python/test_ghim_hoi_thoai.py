"""Nút ghim có mặt ở mọi danh sách hội thoại.

    python tests/run.py ghim_hoi_thoai      (KHÔNG cần mạng)

Yêu cầu: màn nào có lịch sử hội thoại cũng phải ghim được, kể cả lúc tìm và chọn hội thoại. Danh
sách hội thoại thường đã ghim được từ trước, chỉ còn hai chỗ thiếu:
  1. Kết quả TÌM ở cột Lịch sử (trang Trò chuyện, lịch sử của trợ lý / Naota Core và trang Coding
     đều dùng chung cột `sessions-ui.js`) không có nút ghim, và server cũng không gửi kèm trạng
     thái ghim của từng kết quả.
  2. Hòm thư bot (trang Hội thoại) hoàn toàn chưa có ghim.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-ghim-'))
os.environ.update(
    {
        'NAOTA_STATE_DIR': str(STATE),
        'NAOTA_SESSIONS_DB': str(STATE / 'sessions.db'),
        'BRAINS_DIR': str(STATE / 'brains'),
        'NAOTA_ALLOWED_HOSTS': 'testserver',
    }
)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import sessions  # noqa: E402

failures = []


def check(name, cond, detail=''):
    extra = f'  [{detail}]' if detail and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{extra}")
    if not cond:
        failures.append(name)


def dashboard(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


if str(STATE) not in str(conversations.DB_PATH):
    print(f'FAIL kho hòm thư không nằm trong thư mục tạm: {conversations.DB_PATH}. DỪNG.')
    sys.exit(1)


# === 1. Tìm hội thoại: mỗi kết quả có trạng thái ghim, cuộc đã ghim xếp trước ===
store = sessions.SessionStore(os.environ['NAOTA_SESSIONS_DB'])
older = store.create_session(title='Đăng ký sở hữu trí tuệ')
store.append_message(older, 'user', 'hỏi về sở hữu trí tuệ')
newer = store.create_session(title='Zoom sở khoa học')
store.append_message(newer, 'user', 'sở khoa học công nghệ tỉnh')


def each_search_mode():
    """Chạy cùng một câu tìm qua cả hai đường: FTS và LIKE."""
    for use_fts in (True, False):
        store._fts_enabled = use_fts
        yield ('FTS' if use_fts else 'LIKE'), store.search('sở', brain='brain')


for mode, hits in each_search_mode():
    check(
        f'[{mode}] kết quả nào cũng có trường pinned',
        hits and all('pinned' in h for h in hits),
        hits,
    )
    check(f'[{mode}] khi chưa ghim thì pinned = 0', all(not h['pinned'] for h in hits), hits)

store.set_pinned(older, True)
for mode, hits in each_search_mode():
    check(
        f'[{mode}] cuộc đã ghim nằm đầu kết quả tìm',
        hits and hits[0]['session_id'] == older and hits[0]['pinned'] == 1,
        [(h['session_id'] == older, h['pinned']) for h in hits],
    )
    check(
        f'[{mode}] cuộc chưa ghim vẫn còn trong kết quả',
        any(h['session_id'] == newer and not h['pinned'] for h in hits),
    )

side_ui = dashboard('sessions-ui.js')
search_ui = side_ui[
    side_ui.index('function searchRowHtml(hit)') : side_ui.index('async function deleteChat(chat)')
]
# Ghim một kết quả tìm đi qua menu "..." của hàng, giống mọi hàng trong danh sách.
check(
    'hàng kết quả tìm có nút ... để mở menu',
    all(
        piece in search_ui
        for piece in (
            'moreButtonHtml(),',
            'mountRow(htmlToNode(searchRowHtml(hit)), chat,',
            'toggleRowMenu(rowEl, chat, false);',
        )
    ),
)
check(
    'kết quả đã ghim hiện dấu ghim như trong danh sách',
    "hit.pinned && 'ghim'" in search_ui
    and 'hit.pinned &&\n\t\t\t\t`<span class="ci-pin"' in search_ui,
)
check(
    'mở menu thì hội thoại không bị mở theo',
    'evt.stopPropagation();\n\t\t\ttoggleRowMenu(rowEl, chat, false);\n\t\t} else' in search_ui,
)
check(
    'ghim từ kết quả tìm xong thì tìm lại đúng câu cũ',
    'timKiem: query' in search_ui
    and 'const chat = hitAsChat(hit, query);' in search_ui
    and 'pin: (chat) => flipChatPin(chat, chat.timKiem),' in side_ui
    and 'if (query) searchChats(query);\n\t\telse reloadHistory();' in side_ui,
)
check(
    'trang Trò chuyện, lịch sử trợ lý và Coding đều dùng chung cột này',
    all(
        'NaotaChatSide.mount(' in dashboard(f) for f in ('console.js', 'workspace.js', 'coding.js')
    ),
)


# === 2. Hòm thư bot: kho đời cũ được bổ sung cột pinned ===
legacy_db = STATE / 'kho-cu.db'
raw = sqlite3.connect(str(legacy_db))
raw.executescript(conversations._SCHEMA)
raw.execute(
    'INSERT INTO conversations(channel_account_id, external_chat_id, title, created_at, updated_at)'
    " VALUES('x:1','c1','Cũ',1,1)"
)
raw.commit()
raw.close()
real_db = conversations.DB_PATH
conversations.DB_PATH = legacy_db
try:
    conn = conversations._conn()
    columns = {row[1] for row in conn.execute('PRAGMA table_info(conversations)').fetchall()}
    kept = conversations._conn().execute('SELECT title, pinned FROM conversations').fetchone()
    check('kho cũ đã có thêm cột pinned', 'pinned' in columns, columns)
    check(
        'dữ liệu cũ giữ nguyên và chưa ghim',
        kept and kept['title'] == 'Cũ' and kept['pinned'] == 0,
        kept and dict(kept),
    )
finally:
    conversations.close()
    conversations.DB_PATH = real_db


# === 3. Hòm thư bot: cuộc chat được ghim nhảy lên đầu ===
def incoming(chat_id, text, sender):
    event = {
        'channel': 'zalo_personal',
        'account_id': 'zp1',
        'account_name': 'Nick',
        'external_chat_id': chat_id,
        'chat_type': 'private',
        'sender_type': 'customer',
        'sender_id': chat_id,
        'sender_name': sender,
        'text': text,
    }
    return conversations.ghi_su_kien(event)['conversation_id']


def order(rows=None):
    return [row['id'] for row in (conversations.danh_sach() if rows is None else rows)]


first = incoming('uid_a', 'tin cũ', 'An')
second = incoming('uid_b', 'tin mới', 'Bình')
check('(chuẩn bị) cuộc mới nhất đứng đầu', order()[:2] == [second, first])
stamp = conversations.chi_tiet(first)['updated_at']
check('ghim thành công', conversations.dat_ghim(first, True))
listing = conversations.danh_sach()
check('cuộc đã ghim lên đầu dù cũ hơn', order(listing)[:2] == [first, second], order(listing))
check('mỗi hàng danh sách có pinned', listing[0]['pinned'] == 1 and listing[1]['pinned'] == 0)
check(
    'ghim không làm đổi giờ cập nhật (đây không phải tin mới)',
    conversations.chi_tiet(first)['updated_at'] == stamp,
)
check('ghim một cuộc không tồn tại thì báo không thấy', not conversations.dat_ghim(99999, True))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

api = TestClient(main.app)


def pin_via_api(conv_id, value):
    return api.post(f'/conversations/{conv_id}/pin', data={'pinned': value})


resp = pin_via_api(first, '0')
check(
    'endpoint bỏ ghim chạy được',
    resp.status_code == 200 and resp.json()['conversation']['pinned'] == 0,
    resp.text,
)
check('bỏ ghim thì thứ tự quay về theo thời gian', order()[:2] == [second, first])
resp = pin_via_api(first, '1')
check(
    'endpoint ghim chạy được',
    resp.status_code == 200 and resp.json()['conversation']['pinned'] == 1,
    resp.text,
)
check(
    'danh sách lấy qua API cũng đặt cuộc ghim lên trước',
    order(api.get('/conversations').json()['items'])[:1] == [first],
)
check('id không tồn tại thì endpoint trả 404', pin_via_api(99999, '1').status_code == 404)

inbox_js = dashboard('conversations.js')
check(
    'hàng hòm thư có nút ghim là span (không lồng button trong button)',
    '<span class="ht-pin' in inbox_js and 'role="button"' in inbox_js,
)
check(
    'bấm ghim gọi đúng endpoint rồi nạp lại danh sách',
    "'/conversations/' + convId + '/pin'" in inbox_js
    and 'load(true);' in inbox_js[inbox_js.index('async function togglePin') :],
)
check(
    'bấm ghim thì cuộc chat không bị mở ra',
    re.search(
        r"closest\('\.ht-pin'\)\) \{\s*evt\.stopPropagation\(\);\s*togglePin\(row\);\s*return;\s*\}",
        inbox_js,
    )
    is not None,
)
console_css = dashboard('console.css')
# Ghim giờ nằm trong menu "..." của hàng. Chỉ hàng ĐÃ ghim mới vẽ dấu ghim (bấm để bỏ ghim), nên
# hàng chưa ghim gọn như Zalo, và dấu ghim không còn ẩn đi chờ rê chuột.
check(
    'only pinned rows draw the pin, and it stays visible',
    re.search(r"\(conv\.pinned\s*\? '<span class=\"ht-pin on\"", inbox_js) is not None
    and '.ht-pin { flex: none;' in console_css
    and '.ht-item:hover .ht-pin' not in console_css,
)
check(
    'pin and unpin are both in the row menu',
    "'/conversations/' + convId + '/pin'"
    in inbox_js[inbox_js.index('async function runRowAction') :],
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_ghim_hoi_thoai: all pass')
