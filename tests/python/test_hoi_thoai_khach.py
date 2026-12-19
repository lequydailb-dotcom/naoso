"""Hộp thư khách (Chatbot V2, đợt V1): kho lưu, nhánh bot chuyên trách, nhánh Zalo cá nhân.

    python tests/run.py hoi_thoai_khach      (KHÔNG mạng)

Toàn bộ tính năng xoay quanh một lời hứa: tin Telegram hay Zalo vào Naota thì được cất theo thứ tự
Khách -> Hội thoại -> Tin, và trang Hội thoại mở ra đọc lại được. Ba phần dưới canh lời hứa đó:

1. **Kho** (`conversations.py`): một sự kiện chuẩn tạo đủ tài khoản kênh, khách, hội thoại và tin;
   cùng id tin thì không thành hai dòng; số chưa đọc chỉ tính tin của KHÁCH; thống kê khớp; tên
   file kho KHÁC kho phiên (`conversations.db` thuộc sessions.py).
2. **Bot chuyên trách** (`chatbot_runtime`): mỗi lượt cất CẢ tin khách và câu bot; engine hỏng thì
   bot im nhưng tin khách vẫn được cất. Khi người thật nhận tiếp, bot IM mà tin khách vẫn vào kho.
   Lượt bị chặn ở tầng nhóm thì KHÔNG cất gì.
3. **Zalo cá nhân** (`zalo_personal_channel`): tin từ MCP được đưa về khuôn chung, chat riêng lấy
   tên ở bảng thread, tin chính chủ gửi là tin người thật, con trỏ được nhớ và gửi lại.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - đưa server/ vào sys.path
import asyncio
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-hoithoai-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import zalo_personal_channel as zp  # noqa: E402

failed = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


if STATE_DIR not in str(conversations.DB_PATH):
    print(f'FAIL kho không nằm trong thư mục tạm: {conversations.DB_PATH}. DỪNG.')
    sys.exit(1)


def senders(messages):
    return [message['sender_type'] for message in messages]


# Part 1: the store itself.
expect(
    'tên file kho KHÔNG phải conversations.db (tên đó là của kho phiên)',
    Path(conversations.DB_PATH).name != 'conversations.db',
)

TG_CHAT = {
    'channel': 'telegram',
    'account_id': 'bot_1',
    'bot_id': 'bot_1',
    'external_chat_id': '1001',
}
CUSTOMER_QUESTION = {
    **TG_CHAT,
    'sender_type': 'customer',
    'sender_id': '1001',
    'text': 'còn size 42 không?',
    'external_message_id': 'm1',
}

first = conversations.ghi_su_kien(
    {
        **CUSTOMER_QUESTION,
        'account_name': 'Bot Bán Hàng',
        'chat_type': 'private',
        'sender_name': 'Nguyễn A',
    }
)
expect(
    'ghi tin khách: ok, có id hội thoại và id khách',
    first.get('ok') and first.get('conversation_id') and first.get('customer_id'),
)
thread_id = first['conversation_id']

bot_reply = conversations.ghi_su_kien(
    {**TG_CHAT, 'sender_type': 'ai', 'sender_name': 'Bot Bán Hàng', 'text': 'Dạ còn anh ạ.'}
)
expect(
    'câu bot vào CÙNG hội thoại', bot_reply.get('ok') and bot_reply['conversation_id'] == thread_id
)

repeat = conversations.ghi_su_kien(dict(CUSTOMER_QUESTION))
expect(
    'tin trùng id kênh KHÔNG sinh dòng thứ hai', repeat.get('ok') and repeat.get('trung') is True
)

listing = conversations.danh_sach()
expect('danh sách có đúng một hội thoại', len(listing) == 1)
row = listing[0]
expect(
    'hội thoại mang tên khách, kênh, tin cuối là câu bot',
    (row['title'], row['channel'], row['last_message'], row['last_sender_type'])
    == ('Nguyễn A', 'telegram', 'Dạ còn anh ạ.', 'ai'),
)
expect(
    'chưa đọc chỉ đếm tin KHÁCH (1), tổng tin là 2',
    row['unread_count'] == 1 and row['message_count'] == 2,
)
expect(
    'lịch sử tin cũ trước mới sau, đủ hai tin',
    senders(conversations.tin_nhan(thread_id)) == ['customer', 'ai'],
)
expect(
    'đánh dấu đã đọc về 0',
    conversations.danh_dau_da_doc(thread_id)
    and conversations.chi_tiet(thread_id)['unread_count'] == 0,
)

# In a group the customer is the sender, not the chat.
group_event = conversations.ghi_su_kien(
    {
        **TG_CHAT,
        'external_chat_id': '-500',
        'chat_type': 'supergroup',
        'chat_title': 'Nhóm khách sỉ',
        'sender_type': 'customer',
        'sender_id': '2002',
        'sender_name': 'Minh B',
        'text': 'giá sỉ?',
    }
)
group_detail = conversations.chi_tiet(group_event['conversation_id'])
expect(
    'nhóm: tiêu đề là tên nhóm, loại group, khách là người gửi',
    (group_detail['title'], group_detail['chat_type'], group_detail['customer_name'])
    == ('Nhóm khách sỉ', 'group', 'Minh B'),
)

bot_stats = conversations.thong_ke(bot_id='bot_1')
expect(
    'thống kê theo bot: 2 hội thoại, 1 chưa đọc, theo kênh telegram=2',
    bot_stats['tong'] == 2
    and bot_stats['chua_doc'] == 1
    and bot_stats['theo_kenh'].get('telegram') == 2,
)
expect('thống kê bot lạ trả 0', conversations.thong_ke(bot_id='khong_co')['tong'] == 0)
expect(
    'sự kiện thiếu kênh hợp lệ bị từ chối, KHÔNG ném',
    conversations.ghi_su_kien({'channel': 'viber', 'external_chat_id': 'x'}).get('ok') is False,
)


def current_mode():
    return conversations.che_do('telegram', 'bot_1', '1001')


expect(
    'chế độ mặc định là ai; đặt human rồi đọc lại đúng',
    current_mode() == 'ai'
    and conversations.dat_che_do(thread_id, 'human')[0]
    and current_mode() == 'human',
)
expect('chế độ lạ bị từ chối', conversations.dat_che_do(thread_id, 'bay')[0] is False)
conversations.dat_che_do(thread_id, 'ai')
expect('tìm theo tên khách', len(conversations.danh_sach(q='nguyễn')) == 1)
gateway_photo = '[Người dùng gửi ảnh qua Telegram, gateway đã tải về: /x.jpg]'
expect(
    'loại tin đoán từ dòng gateway: ảnh -> image, chữ thường -> text',
    conversations.loai_tin_tu_chu(gateway_photo) == 'image'
    and conversations.loai_tin_tu_chu('xin chào') == 'text',
)

# Part 2: a dedicated bot writing into the store.
brain_dir = Path(tempfile.mkdtemp(prefix='naota-hoithoai-brain-'))
(brain_dir / 'inbox' / 'khach').mkdir(parents=True)
engine_output = {'text': 'Dạ shop còn size 42 ạ.', 'files': []}


async def scripted_answer(text, meta=None, progress=None, channel='telegram', bot=None):
    """Engine double: hands back whatever `engine_output` holds right now."""
    if isinstance(engine_output, dict):
        return dict(engine_output)
    return engine_output


chatbot_runtime.wire(
    answer=scripted_answer,
    brain_root=lambda b: str(brain_dir),
    read_agent=lambda b, s: ({'name': 'Hoa'}, ''),
)
bot_id, create_error = chatbot_store.create_bot(
    {'name': 'Bot Giày', 'agent_slug': 'cskh', 'brain': 'b', 'token': '1:x', 'channel': 'zalo'}
)
expect('tạo được bot test', bool(bot_id) and not create_error)
answer_turn = chatbot_runtime._make_answer_fn(bot_id)
dm_meta = {
    'chat_id': '77',
    'chat_type': 'private',
    'user_name': 'Lan C',
    'user_id': '77',
    'message_id': 501,
    'platform': 'zalo',
}


def ask(text, message_id=None, meta=None):
    turn_meta = dict(meta if meta is not None else dm_meta)
    if message_id is not None:
        turn_meta['message_id'] = message_id
    return asyncio.run(answer_turn(text, turn_meta))


result = ask('còn size 42?')
expect('lượt chạy bình thường trả câu bot', result.get('text') == engine_output['text'])
bot_threads = conversations.danh_sach(bot_id=bot_id)
expect(
    'CANARY: lượt bot ghi thành MỘT hội thoại kênh Zalo Bot, có tên khách',
    len(bot_threads) == 1
    and bot_threads[0]['channel'] == 'zalo'
    and bot_threads[0]['customer_name'] == 'Lan C',
)
bot_thread_id = bot_threads[0]['id']
history = conversations.tin_nhan(bot_thread_id)
expect(
    'hội thoại có đủ tin khách rồi tin bot, đúng nội dung',
    senders(history) == ['customer', 'ai']
    and history[0]['text'] == 'còn size 42?'
    and history[1]['text'] == engine_output['text']
    and history[0]['external_message_id'] == '501',
)

# A broken engine: the customer gets nothing back, but their message is kept for a person to answer.
engine_output = "⚠ Model 'x' không chạy được"
result = ask('hỏi nữa', 502)
history = conversations.tin_nhan(bot_thread_id)
expect(
    'lượt gãy: bot im, tin khách vẫn vào kho, không có tin bot giả nào',
    result.get('im_lang') is True
    and not result.get('text')
    and len(history) == 3
    and history[2]['sender_type'] == 'customer'
    and history[2]['text'] == 'hỏi nữa',
)
engine_output = {'text': 'Dạ có ạ.', 'files': []}

# A person takes over: the bot stays quiet, the customer message still lands.
conversations.dat_che_do(bot_thread_id, 'human')
result = ask('có ship COD không?', 503)
last = conversations.tin_nhan(bot_thread_id)[-1]
expect(
    'CANARY: người thật tiếp quản -> bot im (im_lang), tin khách vẫn vào kho',
    result.get('im_lang') is True
    and not result.get('text')
    and last['sender_type'] == 'customer'
    and last['text'] == 'có ship COD không?',
)
conversations.dat_che_do(bot_thread_id, 'ai')
expect('trả lại AI -> bot trả lời lại', ask('còn không?', 504).get('text') == 'Dạ có ạ.')

# A group the bot is not allowed in: the second gate inside answer_fn drops it without writing.
messages_before = conversations.thong_ke(bot_id=bot_id)['tin']
blocked_group = {
    'chat_id': '-9',
    'chat_type': 'group',
    'user_name': 'X',
    'message_id': 9,
    'mentioned': True,
}
result = ask('bot ơi', meta=blocked_group)
expect(
    'nhóm chưa cho phép: bot im và KHÔNG ghi vào kho',
    result.get('im_lang') is True
    and conversations.thong_ke(bot_id=bot_id)['tin'] == messages_before,
)

# Commands are conversation too.
run_command = chatbot_runtime._make_command_fn(chatbot_store.get_bot(bot_id))
command_result = asyncio.run(run_command('help', '', '77', {**dm_meta, 'message_id': 505}))
history = conversations.tin_nhan(bot_thread_id)
expect(
    'lệnh /help ghi cả câu lệnh lẫn câu bot đáp',
    command_result
    and command_result.get('reply')
    and history[-2]['text'] == '/help'
    and history[-1]['text'] == command_result['reply'],
)

card_stats = conversations.thong_ke(bot_id=bot_id)
expect(
    'thống kê cho thẻ bot: 1 hội thoại, có tin hôm nay',
    card_stats['tong'] == 1 and card_stats['hom_nay'] == 1,
)

# Part 3: personal Zalo, shaping MCP messages and the polling pass.
account = {'id': 'zl_1', 'label': 'Zalo Vương', 'connector_id': 'zalo'}
thread_names = {
    'u456': {'name': 'Phúc', 'type': 'user'},
    'g789': {'name': 'Nhóm dự án', 'type': 'group'},
}


def shape(raw):
    return zp.chuan_hoa_tin(account, raw, thread_names)


direct = shape(
    {'id': 'msg123', 'threadId': 'u456', 'text': 'Xin chào', 'from': 'u456', 'ts': 1710000000}
)
expect(
    'tin DM Zalo: kênh zalo_personal, khách lấy tên từ bảng thread, ts giây',
    direct['channel'] == 'zalo_personal'
    and direct['chat_type'] == 'private'
    and direct['sender_name'] == 'Phúc'
    and direct['created_at'] == 1710000000
    and direct['external_message_id'] == 'msg123'
    and direct['account_id'] == 'zl_1',
)
in_group = shape(
    {
        'msgId': 'm2',
        'threadId': 'g789',
        'threadType': 1,
        'senderName': 'Minh',
        'text': 'ok anh',
        'timestamp': 1710000000000,
        'type': 'text',
    }
)
expect(
    'tin nhóm Zalo: group, tiêu đề nhóm, tên người gửi, ts mili về giây',
    in_group['chat_type'] == 'group'
    and in_group['chat_title'] == 'Nhóm dự án'
    and in_group['sender_name'] == 'Minh'
    and in_group['created_at'] == 1710000000,
)
from_owner = shape({'id': 'm3', 'threadId': 'u456', 'text': 'em gửi rồi', 'isSelf': True})
expect(
    'tin chính chủ gửi từ điện thoại là tin NGƯỜI THẬT, không phải khách',
    from_owner['sender_type'] == 'human' and from_owner['sender_id'] == '',
)
photo = shape({'id': 'm4', 'threadId': 'u456', 'type': 'image'})
expect(
    'tin ảnh không chữ vẫn có mô tả và loại image',
    photo['message_type'] == 'image' and 'image' in photo['text'],
)
expect('tin không thread bị bỏ', shape({'id': 'x', 'text': '?'}) is None)

# Polling against a fake MCP, checking that the integer `since` comes back on the next call. The
# real MCP 1.6.2 takes `since` (NOT `cursor`) and answers with a numeric `cursor`; see
# test_zalo_mcp_khuon.py.
mcp_calls = []


async def fake_mcp(conn, tool, args):
    mcp_calls.append((tool, dict(args or {})))
    if tool == 'zalo_list_threads':
        return {'threads': [{'threadId': 'u456', 'name': 'Phúc', 'threadType': 'dm'}]}
    fresh = {'id': 'z1', 'threadId': 'u456', 'text': 'Shop ơi', 'from': 'u456', 'ts': 1710000001}
    return {'messages': [fresh], 'cursor': 7, 'hasMore': False}


zp._goi = fake_mcp
zp._epoch = lambda c: 1  # pretend one MCP session is alive
poll = asyncio.run(zp.doc_mot_lan(account))
first_tool, first_args = mcp_calls[0]
expect(
    'vòng đọc ghi 1 tin mới, lần đầu KHÔNG gửi since',
    poll['moi'] == 1 and first_tool == 'zalo_get_messages' and 'since' not in first_args,
)
expect(
    'con trỏ giữ trong RAM theo phiên MCP (không ghi xuống kho: số thứ tự đếm lại từ 1 '
    'mỗi lần MCP khởi động)',
    zp._TT['zl_1']['since'] == 7
    and zp._TT['zl_1']['ep'] == 1
    and conversations.doc_trang_thai('zalo_personal:zl_1:cursor') == '',
)
poll = asyncio.run(zp.doc_mot_lan(account))
latest_args = mcp_calls[-1][1]
expect(
    'lần hai gửi since=7 (số nguyên), tin cũ tính là trùng',
    latest_args.get('since') == 7
    and 'cursor' not in latest_args
    and poll['trung'] == 1
    and poll['moi'] == 0,
)
zalo_threads = conversations.danh_sach(channel='zalo_personal')
expect(
    'hội thoại Zalo cá nhân hiện trong danh sách với tên Phúc',
    len(zalo_threads) == 1
    and zalo_threads[0]['customer_name'] == 'Phúc'
    and zalo_threads[0]['account_name'] == 'Zalo Vương',
)

# Watching is per account and starts OFF: keeping a Zalo session up all day is the owner's call.
expect('mặc định KHÔNG ghi tài khoản Zalo nào', zp.dang_bat('zl_1') is False)
expect('bật một id không tồn tại bị từ chối', zp.bat('khong_co', True).get('ok') is False)

# Part 4: how the page is reached (page list, aliases, routes).
import ui_targets  # noqa: E402

expect('trang conversations có trong PAGES', 'conversations' in ui_targets.PAGES)
expect(
    "bí danh 'hộp thư khách' về trang conversations, 'hội thoại' trần vẫn là chat",
    ui_targets.ALIASES.get('hop thu khach') == 'conversations'
    and ui_targets.ALIASES.get('hoi thoai') == 'chat',
)


def dashboard_file(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


actions_js = dashboard_file('ui-actions.js')
console_js = dashboard_file('console.js')
index_html = dashboard_file('index.html')
expect(
    'ui-actions.js và console.js cùng biết trang conversations',
    ('"conversations"' in actions_js or "'conversations'" in actions_js)
    and "conversations: 'messages-square'" in console_js
    and 'renderConversations' in console_js,
)
page_script_at = index_html.find('/static/conversations.js')
expect(
    'index.html nạp conversations.js TRƯỚC console.js',
    page_script_at > 0 and page_script_at < index_html.find('/static/console.js?v='),
)
import routes.conversations as rc  # noqa: E402

router_source = (SERVER / 'routes' / 'conversations.py').read_text(encoding='utf-8')
REQUIRED_PATHS = (
    "'/conversations'",
    "'/conversations/{conv_id}/messages'",
    "'/conversations/{conv_id}/read'",
    "'/conversations/{conv_id}/mode'",
    "'/conversations/channels'",
    "'/conversations/zalo/{conn_id}/watch'",
)
expect(
    'router có đủ đường: danh sách, tin, đã đọc, chế độ, kênh, bật Zalo',
    all(path in router_source for path in REQUIRED_PATHS) and not hasattr(rc, 'main'),
)
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
expect(
    'main.py đăng ký router, bật vòng Zalo lúc khởi động và dừng lúc tắt',
    all(
        hook in main_source
        for hook in (
            'conversations_routes.register(app',
            'zalo_personal_channel.start()',
            'zalo_personal_channel.stop()',
        )
    ),
)

print()
if failed:
    print(f'ĐỎ {len(failed)} mục: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả xanh.')
