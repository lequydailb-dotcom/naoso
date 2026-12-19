"""Hòm thư tải từng phần: tin nhắn lấy theo con trỏ trước/sau, danh sách hội thoại lấy theo trang.

    python tests/run.py hoi_thoai_tai_dan      (KHÔNG mạng)

Lý do: khung tin cứ 5 giây lại kéo 200 tin và vẽ lại hết nên máy ì, còn danh sách thì dừng ở 60 dòng.
Server phải làm được:
  1. `GET /conversations/{id}/messages?limit=N` trả N tin MỚI NHẤT theo thứ tự cũ -> mới, có cờ
     `has_more` cho biết còn tin cũ hơn hay không.
  2. `?before=<id>` trả phần cũ hơn id đó, nối khít với trang trước (không hụt, không lặp) cho tới
     khi `has_more` tắt.
  3. `?after=<id>` chỉ trả tin MỚI hơn id đó (nhịp 5 giây); không có gì mới vẫn trả đủ
     `conversation` và `bot_silence`.
  4. Danh sách từ trang hai (`offset > 0`) chỉ trả các dòng, không đếm lại số liệu và bộ lọc.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-taidan-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

fails = []


def expect(label, passed, shown=''):
    tail = '  [' + str(shown) + ']' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        fails.append(label)


NOW = time.time()


def store(chat, n, from_customer=True, kind='group'):
    """Save message `tin n` in `chat` and return the conversation id."""
    event = {
        'channel': 'zalo_personal',
        'account_id': 'zp1',
        'account_name': 'Nick',
        'bot_id': '',
        'external_chat_id': chat,
        'chat_type': kind,
        'chat_title': 'Nhóm ' + chat if kind == 'group' else '',
        'sender_type': 'customer' if from_customer else 'ai',
        'sender_id': 'u1' if from_customer else '',
        'sender_name': 'Lan' if from_customer else 'Bot',
        'text': f'tin {n}',
        'external_message_id': f'{chat}-{n}',
        'created_at': NOW - 1000 + n,
    }
    return conversations.ghi_su_kien(event)['conversation_id']


long_chat = 0
for n in range(1, 101):
    long_chat = store('dai', n)
for k in range(1, 8):
    store(f'c{k}', 1, kind='private')

client = TestClient(main.app)


def page(**query):
    """(body, texts, ids) of one messages request on the long chat."""
    body = client.get(f'/conversations/{long_chat}/messages', params=query).json()
    rows = body['messages']
    return body, [row['text'] for row in rows], [row['id'] for row in rows]


def conversation_list(**query):
    return client.get('/conversations', params=query).json()


# 1. Newest page first.
body, texts, ids = page(limit=40)
expect(
    'mặc định lấy tin MỚI NHẤT, cũ trước mới sau',
    texts[0] == 'tin 61' and texts[-1] == 'tin 100' and ids == sorted(ids),
    (texts[0], texts[-1]),
)
expect('has_more: còn tin cũ hơn', body['has_more'] is True)
expect(
    'vẫn trả conversation, bot_silence và bot_running như cũ',
    all(key in body for key in ('conversation', 'bot_silence', 'bot_running')),
)

# 2. Walk backwards page by page; the pages must join without gaps.
collected = list(texts)
cursor = ids[0]
older_pages = 0
while True:
    body, older_texts, older_ids = page(limit=40, before=cursor)
    older_pages += 1
    if not older_texts:
        break
    expect(
        f'trang cũ {older_pages}: toàn tin CŨ hơn con trỏ',
        all(item < cursor for item in older_ids),
    )
    collected[:0] = older_texts
    cursor = older_ids[0]
    if not body['has_more']:
        break
expect(
    'kéo lùi qua 3 trang thì đủ 100 tin, không sót không trùng, đúng thứ tự',
    collected == ['tin ' + str(n) for n in range(1, 101)],
    (len(collected), collected[:3]),
)
expect(
    'trang cuối cùng báo hết tin cũ (has_more sai) và không lặp vô hạn',
    body['has_more'] is False and older_pages == 2,
    older_pages,
)
body, before_first, _ = page(limit=40, before=1)
expect(
    'con trỏ trước tin đầu tiên thì rỗng và has_more sai',
    before_first == [] and body['has_more'] is False,
)

# 3. The 5-second poll only asks for what is new.
newest_id = page(limit=40)[2][-1]
body, nothing_new, _ = page(after=newest_id, limit=200)
expect(
    'CANARY: không có tin mới thì `after` trả rỗng nhưng VẪN đủ conversation '
    '(khung còn cập nhật chế độ, lý do bot im)',
    nothing_new == []
    and body['conversation']['id'] == long_chat
    and 'bot_silence' in body
    and 'bot_running' in body,
)
store('dai', 101)
store('dai', 102, from_customer=False)
body, new_texts, new_ids = page(after=newest_id, limit=200)
expect(
    '`after` chỉ trả các tin MỚI hơn con trỏ, cũ trước mới sau',
    new_texts == ['tin 101', 'tin 102']
    and new_ids == sorted(new_ids)
    and all(item > newest_id for item in new_ids),
    new_texts,
)
expect('`after` không mang has_more (đây không phải trang lùi)', body['has_more'] is False)
expect('đã theo kịp thì lại rỗng', page(after=new_ids[-1], limit=200)[1] == [])
just_one = page(after=newest_id, limit=1)[1]
expect(
    '`after` tôn trọng limit và trả tin ngay SAU con trỏ trước', just_one == ['tin 101'], just_one
)

# 4. The conversation list in pages.
first_page = conversation_list(limit=3)
expect(
    'trang đầu có đủ số đếm, bộ lọc, danh sách bot',
    {'items', 'stats', 'facets', 'bots', 'channels'} <= set(first_page),
    sorted(first_page),
)
second_page = conversation_list(limit=3, offset=3)
expect(
    'CANARY: trang thứ hai (offset > 0) chỉ trả các dòng, không tính lại số đếm',
    set(second_page) == {'ok', 'items'},
    sorted(second_page),
)
expect(
    'các dòng của trang hai vẫn đủ trường để vẽ (tên bot, cần trả lời)',
    all('bot_name' in row and 'need_reply' in row for row in second_page['items']),
)
full_list = conversation_list(limit=50)['items']
stitched = (
    first_page['items'] + second_page['items'] + conversation_list(limit=3, offset=6)['items']
)
stitched_ids = [row['id'] for row in stitched]
full_ids = [row['id'] for row in full_list]
expect(
    'ghép các trang lại thì đúng danh sách đầy đủ, không sót không trùng',
    stitched_ids == full_ids[: len(stitched)] and len(full_list) == 8,
    (stitched_ids, full_ids),
)
expect('offset quá cuối thì rỗng', conversation_list(limit=3, offset=50)['items'] == [])

# 5. Opening a chat in a single request. It used to wait for POST /read before fetching messages;
# `read=1` now does both at once.
unread_before = conversations.chi_tiet(long_chat)['unread_count']
opened = client.get(f'/conversations/{long_chat}/messages', params={'limit': 40, 'read': 1}).json()
expect('có tin chưa đọc trước khi mở (dữ liệu thử đúng)', unread_before > 0, unread_before)
expect(
    'read=1 đánh dấu đã đọc TRƯỚC khi trả, nên trạng thái trả về đã là đã đọc',
    opened['conversation']['unread_count'] == 0
    and conversations.chi_tiet(long_chat)['unread_count'] == 0,
    opened['conversation']['unread_count'],
)
expect(
    'read=1 vẫn trả đúng 40 tin mới nhất',
    opened['messages'][-1]['text'] == 'tin 102' and len(opened['messages']) == 40,
)
store('dai', 103)
client.get(f'/conversations/{long_chat}/messages', params={'after': new_ids[-1]})
unread_after_poll = conversations.chi_tiet(long_chat)['unread_count']
expect(
    'không có read thì không đụng số chưa đọc (nhịp 5 giây giữ nguyên hành vi cũ)',
    unread_after_poll == 1,
    unread_after_poll,
)
expect(
    'read=1 với hội thoại không có thì 404',
    client.get('/conversations/999999/messages', params={'read': 1}).status_code == 404,
)

with open(__file__, encoding='utf-8') as own_source:
    expect('không dùng em dash trong file này', chr(0x2014) not in own_source.read())

if fails:
    print('\nFAIL - test_hoi_thoai_tai_dan: ' + str(len(fails)) + ' lỗi: ' + ', '.join(fails))
    sys.exit(1)
print('\nOK - test_hoi_thoai_tai_dan: tất cả pass')
