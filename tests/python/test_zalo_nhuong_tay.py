"""Zalo cá nhân: mỗi bot tự chọn số phút im lặng nhường chủ sau khi chủ nhắn tay; 0 là không nhường.

    python tests/run.py nhuong_tay      (offline, MCP là bản giả)

Vì sao có file này: chủ nick nhắn một tin lúc 22:26 là bot câm cả nhóm 10 phút, kể cả khi bị tag
thẳng, do `TAY_IM = 600` viết cứng. Anh muốn bỏ cái chặn 10 phút đó, nên giờ bot có `nhuong_tay_phut`.

Những điểm review được giữ chặt ở đây:
  1. 0 nghĩa là "không im", không có nghĩa "nói lại điều chủ vừa nói": tin chủ vẫn xoá hàng đang gom,
     và tin riêng chủ đã tự trả lời thì bot không trả lời thêm lần nữa.
  2. "Chưa đặt" khác "đặt 10". Bot chưa từng lưu cài đặt (mọi bot cũ) giữ cách cũ ở nhóm: im suốt
     quãng nhường, tag cũng im, không giữ tin. Chỉ khi đặt rõ một con số thì nhóm mới theo luật mới
     (tag trả lời ngay, tin khác được giữ rồi thả ra theo từng người).
  3. Trong lúc nhường, tin nhóm có tag hoặc trả lời tin của bot mà kèm file thì được tải về và xử lý
     (chỉ với bot đã đặt rõ).
  4. Ghi chú gửi Agent nói đúng đã bao lâu kể từ tin nhắn tay CUỐI của chủ, bằng số phút thật.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpnhuong-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402,F401
import chatbot_store  # noqa: E402
import conversations  # noqa: E402,F401
import zalo_attachments  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

ACCOUNT = 'zalo-1'
NICK_NAME = 'Lớp Toán Mẫu'
failed = []


def verify(label, passed, detail=''):
    tail = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


def stored_minutes(bot_id):
    return chatbot_store.get_bot(bot_id)['nhuong_tay_phut']


# ---- 1. kho bot: "chưa đặt" và "đặt 10" là hai trạng thái ----
verify(
    'số phút hợp lệ từ 0 tới 240',
    chatbot_store.clean_nhuong_tay('0') == 0
    and chatbot_store.clean_nhuong_tay(10) == 10
    and chatbot_store.clean_nhuong_tay('240') == 240,
)
verify(
    'giá trị không hợp lệ cho ra None',
    all(
        chatbot_store.clean_nhuong_tay(raw) is None for raw in ('', 'abc', '-1', '241', None, '2.5')
    ),
)

BOT_FIELDS = {'agent_slug': 'tro-ly', 'brain': 'b', 'channel': 'zalo_personal'}
first_bot, error = chatbot_store.create_bot(dict(BOT_FIELDS, name='Bot thử'))
verify(
    'CANARY: tạo bot không ghi số phút thì lưu là CHƯA ĐẶT (None), không phải 10',
    not error and (chatbot_store.get_bot(first_bot) or {}).get('nhuong_tay_phut') is None,
    error,
)
saved, error = chatbot_store.update_bot(first_bot, {'nhuong_tay_phut': '0'})
verify('đổi sang 0 (không nhường) thì lưu được', saved and stored_minutes(first_bot) == 0, error)

for junk in ('abc', '999'):
    chatbot_store.update_bot(first_bot, {'nhuong_tay_phut': junk})
verify(
    'CANARY: giá trị bậy thì GIỮ số cũ, không bật lại chế độ nhường mà chủ đã tắt',
    stored_minutes(first_bot) == 0,
)
chatbot_store.update_bot(first_bot, {'nhuong_tay_phut': ''})
verify('bỏ trống thì trở về CHƯA ĐẶT (theo mặc định của kênh)', stored_minutes(first_bot) is None)
chatbot_store.update_bot(first_bot, {'name': 'Bot thử 2'})
verify('sửa ô khác không làm đổi cài đặt nhường', stored_minutes(first_bot) is None)

second_bot, _ = chatbot_store.create_bot(dict(BOT_FIELDS, name='Bot hai', nhuong_tay_phut='5'))
verify('tạo bot có kèm số phút thì lưu đúng số đó', stored_minutes(second_bot) == 5)

# ---- 1b. đi qua đúng API mà form bot gọi tới ----
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)
FORM_BASE = dict(BOT_FIELDS, name='Bot form')

response = client.post('/chatbots', data=dict(FORM_BASE, nhuong_tay_phut=''))
blank_bot = (response.json() or {}).get('id')
verify(
    'POST /chatbots với ô trống: bot ở trạng thái CHƯA ĐẶT',
    response.status_code == 200
    and blank_bot
    and chatbot_store.get_bot(blank_bot).get('nhuong_tay_phut') is None,
    response.text,
)
response = client.post('/chatbots', data=dict(FORM_BASE, name='Bot form 7', nhuong_tay_phut='7'))
seven_bot = (response.json() or {}).get('id')
verify(
    'POST /chatbots nhuong_tay_phut=7 thì lưu 7',
    response.status_code == 200
    and seven_bot
    and chatbot_store.get_bot(seven_bot).get('nhuong_tay_phut') == 7,
    response.text,
)

update_url = '/chatbots/' + seven_bot + '/update'
response = client.post(update_url, data={'nhuong_tay_phut': '3'})
verify(
    'POST /update đổi được sang 3',
    response.status_code == 200 and stored_minutes(seven_bot) == 3,
    response.text,
)
client.post(update_url, data={'nhuong_tay_phut': 'abc'})
verify('POST /update gửi giá trị bậy thì vẫn là 3', stored_minutes(seven_bot) == 3)
client.post(update_url, data={'nhuong_tay_phut': ''})
verify('POST /update ô trống thì trở về CHƯA ĐẶT', stored_minutes(seven_bot) is None)
client.post(update_url, data={'name': 'Bot form đổi tên'})
verify('POST /update không có ô nhường thì giữ nguyên', stored_minutes(seven_bot) is None)

# ---- 2. Transport đọc cài đặt tại thời điểm chạy ----
BASE_CFG = {'id': 'bot-x', 'reply_when': 'mention'}
answered = []


async def record_answer(text, meta, progress):
    answered.append((text, dict(meta)))
    return {'text': 'Dạ em đây ạ', 'files': []}


def make_transport(cfg, **extra):
    return zp.Transport(ACCOUNT, [], record_answer, cfg_fn=lambda: cfg, **extra)


def yield_profile(cfg):
    """(số giây nhường, có đặt rõ hay không) mà Transport đọc từ cfg."""
    return make_transport(cfg).tay_im(), make_transport(cfg).yield_explicit()


verify('bot cũ không ghi gì: 600 giây, chưa đặt', yield_profile({}) == (600, False))
verify(
    'lưu None (chưa đặt): giống bot cũ', yield_profile({'nhuong_tay_phut': None}) == (600, False)
)
verify('0 phút: không nhường, đã đặt', yield_profile({'nhuong_tay_phut': 0}) == (0, True))
verify('5 phút: 300 giây, đã đặt', yield_profile({'nhuong_tay_phut': 5}) == (300, True))
verify(
    'đặt đúng 10: vẫn 600 giây nhưng tính là ĐÃ ĐẶT',
    yield_profile({'nhuong_tay_phut': 10}) == (600, True),
)

# ---- 3. hành vi với MCP giả ----
CONNECTION = {'id': ACCOUNT, 'label': NICK_NAME, 'connector_id': 'zalo'}
sent_messages = []
incoming_queue = []
message_counter = [0]


def thread_list():
    people = [
        {'threadId': t, 'name': 'Khách ' + t, 'type': 'user'} for t in ('u1', 'u2', 'u3', 'u4')
    ]
    groups = [{'threadId': t, 'name': 'Nhóm ' + t, 'type': 'group'} for t in ('g1', 'g2', 'g3')]
    return people + groups


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        sent_messages.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {'threads': thread_list()}
    if tool == 'zalo_get_messages':
        batch = list(incoming_queue)
        incoming_queue.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(CONNECTION)]
zc._goi = fake_mcp
zc.start = lambda: True
zc._ID_MINH[ACCOUNT] = {'uid': 'me', 'ten': NICK_NAME}


def zalo_msg(thread, text, seconds_ago, *, by_owner=False, group=False, **extra):
    """Một tin Zalo thô như MCP trả về, gửi cách đây `seconds_ago` giây."""
    message_counter[0] += 1
    sender = 'me' if by_owner else (extra.pop('from', None) or thread)
    msg = {
        'id': f'm{message_counter[0]}',
        'threadId': thread,
        'threadType': 1 if group else 0,
        'from': sender,
        'type': 'text',
        'text': text,
        'ts': int((time.time() - seconds_ago) * 1000),
    }
    if by_owner:
        msg['isSelf'] = True
    msg.update(extra)
    return msg


async def deliver(*messages):
    incoming_queue.extend(messages)
    await zc.doc_mot_lan(dict(CONNECTION))
    await asyncio.sleep(0.2)


def rewind(seconds):
    """Giả như đã qua `seconds` giây: lùi mốc chủ nhắn tay và mốc của mọi tin đang giữ."""
    for key in list(zc._TAY):
        zc._TAY[key] -= seconds
    for held in zc._CHO_CHU.values():
        held['dau'] -= seconds
        for event in held['evs']:
            event['created_at'] = float(event.get('created_at') or time.time()) - seconds


def reset_state():
    for store in (sent_messages, answered, zc._TAY, zc._GOM, zc._CHO_CHU):
        store.clear()


def group_event(thread, text, seq, sender='u9', **metadata):
    return {
        'account_id': ACCOUNT,
        'chat_type': 'group',
        'external_chat_id': thread,
        'external_message_id': f'{thread}-{seq}',
        'message_type': 'text',
        'text': text,
        'sender_id': sender,
        'sender_name': 'Phụ huynh ' + sender,
        'sender_type': 'customer',
        'created_at': time.time(),
        'metadata': dict(metadata),
    }


async def release_gathered_and_settle():
    zc.xa_hang_cho(ACCOUNT, time.time() + zc.CHO_KHACH_IM + 1)
    await asyncio.sleep(0.3)


async def release_held_and_settle():
    released = zc.xa_cho_chu(ACCOUNT, time.time())
    await asyncio.sleep(0.3)
    return released


def start_bot(cfg, **extra):
    reset_state()
    transport = make_transport(cfg, **extra)
    transport.start()
    return transport


async def zero_minute_bot():
    """Bot đặt 0 phút: chủ nhắn tay không làm bot im."""
    bot = start_bot(dict(BASE_CFG, nhuong_tay_phut=0))
    verify('tay_im_cua lấy đúng cài đặt của bot đang trực', zc.tay_im_cua(ACCOUNT) == 0)
    await deliver(zalo_msg('u1', 'Để thầy xem', 30, by_owner=True))
    verify(
        'CANARY: nhường 0: chủ vừa nhắn tay nhưng chat riêng KHÔNG bị tính là đang nhường',
        not zc.chu_vua_nhan_tay(ACCOUNT, 'u1'),
    )
    await deliver(zalo_msg('g1', 'Cả nhà ơi', 30, group=True, by_owner=True))
    verify(
        'CANARY: nhóm cũng không bị chặn (vụ 22:26: bị tag thẳng mà bot câm 10 phút)',
        not zc.chu_vua_nhan_tay(ACCOUNT, 'g1'),
    )
    await deliver(zalo_msg('u1', 'Thầy ơi cho em hỏi lịch học', 8))
    verify(
        'tin khách đến SAU tin nhắn tay được trả lời bình thường, không bị giữ 10 phút',
        len(answered) == 1 and (ACCOUNT, 'u1') not in zc._CHO_CHU,
        (answered, list(zc._CHO_CHU)),
    )

    # Điểm review 1: khách hỏi, chủ đáp trong lúc gom (CHO_KHACH_IM), bot không được đáp lại lần nữa.
    answered.clear()
    sent_messages.clear()
    await deliver(zalo_msg('u2', 'Học phí bao nhiêu ạ', 3))
    verify('tin đang được gom chờ khách nhắn hết ý', (ACCOUNT, 'u2') in zc._GOM)
    await deliver(zalo_msg('u2', '200k nhé', 1, by_owner=True))
    verify(
        'CANARY: nhường 0: chủ tự trả lời thì hàng gom bị huỷ',
        (ACCOUNT, 'u2') not in zc._GOM,
    )
    await release_gathered_and_settle()
    verify(
        'CANARY: nhường 0: bot KHÔNG trả lời lại câu chủ đã đáp (không gửi gì dưới tên chủ)',
        not answered and not sent_messages,
        (answered, sent_messages),
    )

    # Cùng tình huống nhưng tin khách đi thẳng tới bot (không gom): chủ đáp ngay trong cùng lượt đọc.
    answered.clear()
    saved_wait = zc.CHO_KHACH_IM
    zc.CHO_KHACH_IM = 0
    try:
        await deliver(
            zalo_msg('u3', 'Mai có học không ạ', 3),
            zalo_msg('u3', 'Mai nghỉ em nhé', 1, by_owner=True),
        )
    finally:
        zc.CHO_KHACH_IM = saved_wait
    verify(
        'nhường 0, không gom: chủ đáp ngay sau trong cùng lượt đọc thì bot bỏ qua tin đó',
        not answered,
        answered,
    )
    await deliver(zalo_msg('u3', 'Dạ vâng ạ, cảm ơn thầy', 0))
    await release_gathered_and_settle()
    verify(
        'tin khách mới đến SAU câu chủ đáp vẫn được bot trả lời',
        len(answered) == 1 and 'cảm ơn thầy' in answered[0][0],
        answered,
    )
    bot.stop()


async def unset_bot_private():
    """Bot chưa khai số phút: giữ nguyên chế độ nhường 10 phút."""
    bot = start_bot(dict(BASE_CFG))
    verify(
        'bot chưa khai: 600 giây',
        zc.tay_im_cua(ACCOUNT) == 600 and not zc.yield_explicit(ACCOUNT),
    )
    await deliver(zalo_msg('u3', 'Chào chị', 30, by_owner=True))
    verify('bot chưa khai: vẫn nhường như cũ', zc.chu_vua_nhan_tay(ACCOUNT, 'u3'))
    bot.stop()


async def five_minute_bot():
    """Bot 5 phút: nhường đúng 5 phút rồi trả lời thay chủ."""
    from datetime import datetime
    import localefmt

    bot = start_bot(dict(BASE_CFG, nhuong_tay_phut=5))
    await deliver(zalo_msg('u3', 'Chào chị', 30, by_owner=True))
    await deliver(zalo_msg('u3', 'Học phí lớp 9 bao nhiêu ạ', 2))
    verify('5 phút: tin của khách đang được giữ', (ACCOUNT, 'u3') in zc._CHO_CHU)
    rewind(240)
    verify(
        '4 phút sau tin nhắn tay: chưa đến lượt bot',
        zc.xa_cho_chu(ACCOUNT, time.time()) == 0,
    )
    rewind(70)
    owner_typed_at = zc._TAY[(ACCOUNT, 'u3')]
    await release_held_and_settle()

    clock = datetime.fromtimestamp(owner_typed_at, localefmt.tz()).strftime('%H:%M')
    expected_note = f'chủ nick nhắn tay lần cuối lúc {clock} rồi 5 phút không nhắn thêm gì'
    verify(
        '5 phút: chủ im đủ 5 phút thì bot trả lời thay (không đợi tới 10)',
        len(answered) == 1,
        answered,
    )
    verify(
        'ghi chú nêu đúng giờ tin nhắn tay cuối và số phút đã cài (điểm review 4)',
        answered and expected_note in answered[0][0],
        answered,
    )
    verify(
        "ghi chú không còn câu cũ 'chưa trả lời sau 10 phút'",
        answered and 'sau 10 phút' not in answered[0][0],
        answered,
    )
    bot.stop()


async def unset_bot_group():
    """Nhóm, bot CHƯA ĐẶT (điểm review 2): y như cách làm trước đây.

    reply_when=always để chắc rằng bot im là do đang nhường, không phải do luật "chỉ khi được tag".
    """
    bot = start_bot(dict(BASE_CFG, reply_when='always'))
    await deliver(zalo_msg('g2', 'Cả nhà ơi', 30, group=True, by_owner=True))
    await deliver(
        zalo_msg('g2', 'Mai lớp học mấy giờ vậy mọi người', 2, group=True, **{'from': 'u9'})
    )
    verify(
        "chưa đặt, nhóm 'luôn trả lời': tin không gọi ai trong lúc nhường bị bỏ, KHÔNG giữ lại",
        not answered and (ACCOUNT, 'g2') not in zc._CHO_CHU,
        (answered, list(zc._CHO_CHU)),
    )
    await deliver(
        zalo_msg('g2', '@Lớp Toán Mẫu mai lớp học mấy giờ ạ', 1, group=True, **{'from': 'u7'})
    )
    verify(
        'CANARY: chưa đặt: bị TAG thẳng trong lúc nhường vẫn im như trước',
        not answered,
        answered,
    )
    rewind(610)
    released = await release_held_and_settle()
    verify(
        'chưa đặt: hết quãng nhường thì không có loạt trả lời bù tin cũ',
        released == 0 and not answered,
        (released, answered),
    )
    await deliver(zalo_msg('g2', 'Mai lớp học mấy giờ ạ', 1, group=True, **{'from': 'u9'}))
    verify('qua quãng nhường thì nhóm được trả lời bình thường', len(answered) == 1, answered)
    bot.stop()


async def ten_minute_group_bot():
    """Nhóm, bot ĐẶT 10 phút (cùng con số với mặc định): theo luật nhóm mới."""
    bot = start_bot(dict(BASE_CFG, reply_when='always', nhuong_tay_phut=10))
    await deliver(zalo_msg('g3', 'Cả nhà ơi', 30, group=True, by_owner=True))
    await deliver(
        zalo_msg('g3', 'Mai lớp học mấy giờ vậy mọi người', 2, group=True, **{'from': 'u9'})
    )
    verify(
        "đặt 10, nhóm 'luôn trả lời': tin không gọi ai được GIỮ, chưa trả lời",
        not answered and (ACCOUNT, 'g3') in zc._CHO_CHU,
        (answered, list(zc._CHO_CHU)),
    )
    await deliver(
        zalo_msg('g3', '@Lớp Toán Mẫu mai lớp học mấy giờ ạ', 1, group=True, **{'from': 'u7'})
    )
    verify(
        'CANARY: đặt 10: bị TAG thẳng thì trả lời liền',
        len(answered) == 1 and 'mai lớp học mấy giờ ạ' in answered[0][0],
        answered,
    )
    answered.clear()
    rewind(610)
    released = await release_held_and_settle()
    verify(
        'đặt 10: hết quãng nhường thì các tin đang giữ được trả lời một lượt',
        released == 1 and len(answered) == 1,
        (released, answered),
    )
    bot.stop()


async def direct_xu_ly_calls():
    """Gọi thẳng xu_ly: nhóm 'luôn trả lời', nhường 3 phút."""
    bot = start_bot(dict(BASE_CFG, nhuong_tay_phut=3, reply_when='always'))
    zc._TAY[(ACCOUNT, 'g1')] = time.time() - 30
    verify('nhóm đang nằm trong 3 phút nhường', zc.chu_vua_nhan_tay(ACCOUNT, 'g1'))
    await bot.xu_ly(group_event('g1', 'Mai lớp học mấy giờ vậy mọi người', 1))
    verify(
        "CANARY: tin nhóm không gọi ai trong lúc nhường: bot im dù nhóm để 'luôn trả lời'",
        not answered,
        answered,
    )
    await bot.xu_ly(group_event('g1', '@Lớp Toán Mẫu mai lớp học mấy giờ ạ', 2))
    verify('CANARY: bị TAG thẳng trong lúc nhường: bot trả lời ngay', len(answered) == 1, answered)

    answered.clear()
    zc._TAY[(ACCOUNT, 'u1')] = time.time() - 30
    private_event = {
        'chat_type': 'private',
        'external_chat_id': 'u1',
        'external_message_id': 'p1',
        'message_type': 'text',
        'text': 'Thầy ơi',
        'sender_id': 'u1',
        'created_at': time.time(),
        'metadata': {},
    }
    await bot.xu_ly(private_event)
    verify(
        'chat riêng trong lúc nhường: vẫn im (đợi đủ 3 phút rồi trả lời thay)',
        not answered,
        answered,
    )
    bot.stop()


async def file_reply_during_yield():
    """Điểm review 3: tin trả lời tin của nick, kèm FILE, gửi trong lúc nhường."""
    inbox = Path(tempfile.mkdtemp(prefix='naota-zpfile-')) / 'inbox' / 'khach'
    inbox.mkdir(parents=True)
    downloads = []

    async def fake_fetch(att, folder):
        downloads.append(att.get('name'))
        target = Path(folder) / str(att.get('name'))
        target.write_text('lop,diem\n9A,8.5', encoding='utf-8')
        return target, ''

    async def no_precheck(text, meta):
        return None

    def file_event(seq):
        event = group_event(
            'g1',
            'Bang-diem.csv',
            seq,
            sender='u5',
            replyTo={'senderId': 'me', 'text': 'Gửi bảng điểm nhé'},
            attachment={'url': 'https://files.zdn.vn/x', 'name': 'Bang-diem.csv', 'size': 20},
        )
        event['message_type'] = 'file'
        return event

    original_fetch = zalo_attachments.fetch_file
    zalo_attachments.fetch_file = fake_fetch
    try:
        for minutes, should_handle in ((None, False), (3, True)):
            downloads.clear()
            cfg = dict(BASE_CFG, reply_when='mention', muc_quyen='auto')
            if minutes is not None:
                cfg['nhuong_tay_phut'] = minutes
            bot = start_bot(cfg, precheck_fn=no_precheck, download_dir=lambda chat: str(inbox))
            zc._TAY[(ACCOUNT, 'g1')] = time.time() - 30
            await bot.xu_ly(file_event(10 + (minutes or 0)))
            if should_handle:
                verify(
                    'CANARY: đặt 3 phút: file trả lời tin của nick trong lúc nhường được TẢI rồi giao cho bot',
                    downloads == ['Bang-diem.csv']
                    and len(answered) == 1
                    and '9A,8.5' in answered[0][0],
                    (downloads, answered),
                )
            else:
                verify(
                    'chưa đặt: file gửi trong lúc nhường vẫn bị bỏ như cũ (không tải, không trả lời)',
                    not downloads and not answered,
                    (downloads, answered),
                )
            bot.stop()
    finally:
        zalo_attachments.fetch_file = original_fetch


async def run_scenarios():
    await zero_minute_bot()
    await unset_bot_private()
    await five_minute_bot()
    verify(
        'không có bot nào trực: dùng TAY_IM mặc định, chưa đặt',
        zc.tay_im_cua('zalo-khac') == zc.TAY_IM and not zc.yield_explicit('zalo-khac'),
    )
    await unset_bot_group()
    await ten_minute_group_bot()
    await direct_xu_ly_calls()
    await file_reply_during_yield()


asyncio.run(run_scenarios())

verify('file không chứa dấu gạch dài', chr(0x2014) not in open(__file__, encoding='utf-8').read())
print()
if failed:
    print(f'{len(failed)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
