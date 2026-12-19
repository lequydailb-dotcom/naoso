"""Hòm thư: hai nút "Trả lời giúp tin này" và "Gợi ý câu trả lời", POST /conversations/{id}/ai-reply.

    python tests/run.py hoi_thoai_tra_loi_giup      (KHÔNG mạng: engine và kênh gửi đều giả)

Chủ cần bảo bot trả lời ngay trong hòm thư khi cuộc chat đang ở đúng chế độ. Đây là thao tác bấm
tay, chạy Agent thật của bot bên ngoài vòng poller, nên các chỗ DỄ HỎNG được canh như sau:
  1. gửi: bot đáp đúng tin cuối của khách, gửi qua kênh với đúng kiểu nhóm, Hộp thư ghi là lời của
     BOT, cuộc chat VẪN ở Tự động, tin khách KHÔNG bị ghi lần hai.
  2. nháp: không gửi, không ghi Hộp thư, chạy với ghi_kho=False, luôn dọn dấu vết phiên (kể cả
     khi engine ném lỗi).
  3. chỉ gửi khi đúng chế độ: người thật đang tiếp quản, bot tắt, tin cuối không phải của khách,
     hay đang có lượt khác thì từ chối và nêu mã lý do.
  4. lỗi không bị nuốt: Agent chọn im, engine hỏng, gửi hỏng (trả lại chữ đã soạn để chủ gửi tay),
     và khoá "đang soạn" không bao giờ kẹt.
  5. dạy bot: tin bộ phán xử đã cho im mà chủ vẫn nhờ gửi thì quyết định đó bị gắn nhãn "im nhầm"
     nặng nhất.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time

STATE_DIR = tempfile.mkdtemp(prefix='naota-httlg-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402
import chatbot_reply_policy_store as rps  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import routes.conversations as cr  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

failed = []


def expect(label, passed, shown=''):
    tail = '  [' + str(shown) + ']' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


# Doubles for the engine, the channel sender and the session hooks. Each list records calls.
engine_calls = []  # (text, meta, kwargs) per engine run
sent = []  # one dict per message pushed to a channel
probes = []  # session keys the draft path read
undos = []  # (session key, length kept) per draft cleanup
echoes = []  # (account, thread, text) remembered as our own Zalo echo
behaviour = {'engine': 'ok', 'gui': 'ok'}
bot_running = {'on': True}
AGENT_TEXT = 'Dạ gói tháng bên em là 490.000đ ạ'


async def fake_answer(text, meta=None, progress=None, **kw):
    engine_calls.append((text, dict(meta or {}), dict(kw)))
    mode = behaviour['engine']
    if mode == 'boom':
        raise RuntimeError('engine ném lỗi')
    if mode == 'str':
        return 'Lượt hỏng: hết hạn mức'
    reply = '[IM_LANG]' if mode == 'silent' else AGENT_TEXT
    return {'text': reply, 'files': []}


async def fake_send(kenh, tk, chat_id, text, chat_type='private', **extra):
    sent.append(
        dict(kenh=kenh, tk=dict(tk), chat=chat_id, text=text, type=chat_type, extra=dict(extra))
    )
    if behaviour['gui'] == 'fail':
        return False, 'Zalo từ chối: phiên hết hạn'
    return True, ''


def fake_probe(key):
    probes.append(key)
    return 'sid-nhap', 5


channels.gui = fake_send
import zalo_personal_channel as _zc  # noqa: E402

_zc.ghi_da_gui = lambda conn, thread, text: echoes.append((conn, thread, text))
chatbot_runtime.wire(
    answer=fake_answer,
    brain_root=lambda b: STATE_DIR,
    read_agent=lambda b, s: ({}, ''),
    session_probe=fake_probe,
    session_undo=lambda key, keep: undos.append((key, keep)),
)
cr._DEPS.bot_status = lambda bid: {'running': bot_running['on']}

bot_id, _ = chatbot_store.create_bot(
    {'name': 'Nhi Mai', 'agent_slug': 'a', 'brain': 'brain', 'reply_when': 'auto'}
)
NOW = time.time()


def add_message(chat, sender, text, kind='group', bot=None, ext='', age=0):
    from_customer = sender == 'customer'
    event = {
        'channel': 'zalo_personal',
        'account_id': 'zp1',
        'account_name': 'Nick',
        'bot_id': bot_id if bot is None else bot,
        'external_chat_id': chat,
        'chat_type': kind,
        'chat_title': 'Nhóm ' + chat if kind == 'group' else '',
        'sender_type': sender,
        'sender_id': 'u' + chat if from_customer else '',
        'sender_name': 'Lan' if from_customer else 'Nhi Mai',
        'text': text,
        'external_message_id': ext,
        'created_at': NOW - age,
    }
    return conversations.ghi_su_kien(event)['conversation_id']


def count_by(conversation_id, sender):
    history = conversations.tin_nhan(conversation_id)
    return len([row for row in history if row['sender_type'] == sender])


def fresh_round():
    """Forget every recorded call and put all doubles back to their happy path."""
    for log in (engine_calls, sent, probes, undos, echoes):
        log.clear()
    behaviour.update(engine='ok', gui='ok')
    bot_running['on'] = True
    chatbot_runtime._MANUAL_BUSY.clear()


client = TestClient(main.app)


def ai_reply(conversation_id, mode='send', **form):
    form['mode'] = mode
    return client.post(f'/conversations/{conversation_id}/ai-reply', data=form)


def refusal(response, status, code):
    return response.status_code == status and response.json()['code'] == code


# 1. Sending.
fresh_round()
group_chat = add_message('g1', 'customer', 'Chị ơi cho em hỏi giá gói tháng', ext='m1', age=30)
response = ai_reply(group_chat)
body = response.json()
expect(
    'gửi: 200, bot trả lời đúng câu Agent soạn',
    response.status_code == 200 and body['ok'] and body['text'].startswith('Dạ gói tháng'),
    response.text,
)
expect(
    'Agent chạy MỘT lần trên đúng tin khách cuối, lượt thật (không phải nháp): '
    'ghi_kho không bị tắt',
    len(engine_calls) == 1
    and 'giá gói tháng' in engine_calls[0][0]
    and 'ghi_kho' not in engine_calls[0][2],
    engine_calls,
)
prompt, meta, _ = engine_calls[0]
expect(
    'meta dựng đúng như poller cấp: nhóm, tên nhóm, người hỏi, id tin, tài khoản; '
    'đánh dấu được gọi',
    {key: meta[key] for key in ('chat_type', 'chat_title', 'user_name', 'message_id', 'account_id')}
    == {
        'chat_type': 'group',
        'chat_title': 'Nhóm g1',
        'user_name': 'Lan',
        'message_id': 'm1',
        'account_id': 'zp1',
    }
    and meta['mentioned'] is True
    and meta['chat_id'] == 'g1',
    meta,
)
expect(
    'gửi qua kênh đúng kiểu nhóm, đúng cuộc chat',
    len(sent) == 1
    and sent[0]['type'] == 'group'
    and sent[0]['chat'] == 'g1'
    and sent[0]['text'].startswith('Dạ gói tháng'),
    sent,
)
expect(
    'nhóm Zalo cá nhân: Agent được báo ai đang nói (cả nhóm chung một mạch)',
    prompt.startswith('[Lan] '),
    prompt,
)
expect(
    'nhóm Zalo cá nhân: câu của bot tag đúng người gửi tin khách cuối (giống bot tự trả lời)',
    sent[0]['extra'] == {'mention': {'uid': 'ug1', 'name': 'Lan'}},
    sent[0]['extra'],
)
expect(
    'Zalo cá nhân: nhớ tiếng vọng của câu bot vừa gửi TRƯỚC khi gửi (không thì vòng đọc tưởng '
    'chủ nhắn tay hay khách nói, bot tự đáp chính mình)',
    echoes == [('zp1', 'g1', sent[0]['text'])],
    echoes,
)
expect(
    'câu bot vào Hộp thư như lời của BOT (không phải người thật)',
    count_by(group_chat, 'ai') == 1 and count_by(group_chat, 'human') == 0,
)
expect('tin khách KHÔNG bị ghi trùng', count_by(group_chat, 'customer') == 1)
expect(
    'cuộc chat VẪN ở Tự động (khác gửi tay là tiếp quản)',
    conversations.chi_tiet(group_chat)['mode'] == 'ai',
)
expect('và bản nháp không hề bị gọi', probes == [] and undos == [])

fresh_round()
private_chat = add_message(
    'p1', 'customer', 'Chị ơi cho em hỏi giá', kind='private', ext='pm1', age=30
)
response = ai_reply(private_chat)
expect(
    'chat riêng: gửi được và KHÔNG tag ai (chỉ nhóm mới cần tag)',
    response.status_code == 200 and len(sent) == 1 and sent[0]['extra'] == {},
    sent,
)

# 2. Drafts.
fresh_round()
draft_chat = add_message('g2', 'customer', 'ai biết đặt lịch không', age=20)
response = ai_reply(draft_chat, 'draft')
body = response.json()
expect(
    'nháp: 200, trả chữ để đổ vào ô nhập',
    response.status_code == 200
    and body['ok']
    and body.get('draft') is True
    and body['text'].startswith('Dạ gói tháng'),
)
expect(
    'nháp KHÔNG gửi gì và KHÔNG ghi Hộp thư',
    sent == []
    and count_by(draft_chat, 'ai') == 0
    and count_by(draft_chat, 'human') == 0
    and echoes == [],
)
draft_kwargs = engine_calls[0][2]
expect(
    'nháp chạy với ghi_kho=False và đọc phiên đang nói làm ngữ cảnh (chỉ đọc)',
    draft_kwargs.get('ghi_kho') is False and draft_kwargs.get('phien_kho') == 'sid-nhap',
    draft_kwargs,
)
draft_session = f'bot:{bot_id}:g2'
expect(
    'nháp dọn dấu vết phiên về đúng độ dài lịch sử trước đó',
    undos == [(draft_session, 5)],
    undos,
)

fresh_round()
behaviour['engine'] = 'boom'
response = ai_reply(draft_chat, 'draft')
expect('nháp mà engine ném lỗi: 502 có mã engine', refusal(response, 502, 'engine'), response.text)
expect(
    'và VẪN dọn dấu vết phiên, VẪN nhả khoá đang soạn',
    undos == [(draft_session, 5)] and not chatbot_runtime._MANUAL_BUSY,
)

# 3. Sending is only allowed in the right state.
fresh_round()
human_chat = add_message('g3', 'customer', 'ai đó giúp mình', age=10)
conversations.dat_che_do(human_chat, 'human')
response = ai_reply(human_chat)
expect(
    'đang tiếp quản: gửi bị từ chối, mã human, không chạy Agent',
    refusal(response, 409, 'human') and engine_calls == [] and sent == [],
)
response = ai_reply(human_chat, 'draft')
expect(
    'nhưng gợi ý câu trả lời vẫn dùng được khi đang tiếp quản (đó là lúc cần nhất)',
    response.status_code == 200 and response.json()['ok'],
    response.text,
)

fresh_round()
bot_running['on'] = False
response = ai_reply(add_message('g4', 'customer', 'bot tắt thì sao', age=10))
expect(
    'bot đang tắt: từ chối, mã bot_off', refusal(response, 409, 'bot_off') and engine_calls == []
)

fresh_round()
answered_chat = add_message('g5', 'customer', 'hỏi', age=20)
add_message('g5', 'ai', 'dạ đây ạ', age=10)
response = ai_reply(answered_chat)
expect(
    'tin cuối là của bot: từ chối, mã already_answered (khỏi nói lần hai)',
    refusal(response, 409, 'already_answered') and engine_calls == [],
)

fresh_round()
busy_chat = add_message('g6', 'customer', 'đang có lượt khác', age=10)
chatbot_runtime._MANUAL_BUSY.add(busy_chat)
response = ai_reply(busy_chat)
expect(
    'đang có lượt nhờ-bot chạy dở cho cuộc chat này: từ chối, mã busy (không chạy chồng)',
    refusal(response, 409, 'busy'),
)
chatbot_runtime._MANUAL_BUSY.clear()

fresh_round()
botless_chat = add_message('g7', 'customer', 'không có bot', bot='', age=10)
expect(
    'cuộc chat không có bot: 400 no_bot',
    ai_reply(botless_chat).status_code == 400 and ai_reply(botless_chat).json()['code'] == 'no_bot',
)
expect('cuộc chat không tồn tại: 404', ai_reply(999999).status_code == 404)
expect('mode lạ: 400', ai_reply(group_chat, 'xoa').status_code == 400)

# 4. Failures are surfaced, never swallowed.
fresh_round()
behaviour['engine'] = 'silent'
quiet_chat = add_message('g8', 'customer', 'chuyện của thành viên', age=10)
response = ai_reply(quiet_chat)
expect(
    'Agent chọn im: ok, silent, không gửi và không ghi gì',
    response.status_code == 200
    and response.json()['silent'] is True
    and sent == []
    and count_by(quiet_chat, 'ai') == 0,
)

fresh_round()
behaviour['engine'] = 'str'
broken_chat = add_message('g9', 'customer', 'lượt hỏng', age=10)
response = ai_reply(broken_chat)
expect(
    'lõi trả chuỗi lỗi: 502, lý do nguyên văn cho chủ, KHÔNG gửi cho khách',
    response.status_code == 502
    and 'hết hạn mức' in response.json()['error']
    and sent == []
    and count_by(broken_chat, 'ai') == 0,
)

fresh_round()
behaviour['gui'] = 'fail'
undelivered_chat = add_message('g10', 'customer', 'gửi hỏng', age=10)
response = ai_reply(undelivered_chat)
body = response.json()
expect(
    'gửi hỏng: 400 mã send_failed, TRẢ CHỮ đã soạn để chủ gửi tay',
    response.status_code == 400
    and body['code'] == 'send_failed'
    and body['text'].startswith('Dạ gói tháng')
    and 'phiên hết hạn' in body['error'],
    body,
)
expect(
    'và KHÔNG ghi thành lời bot đã nói (khách chưa hề nhận)',
    count_by(undelivered_chat, 'ai') == 0 and not chatbot_runtime._MANUAL_BUSY,
)

# 5. Teaching the reply judge.
fresh_round()
taught_chat = add_message('g11', 'customer', 'Chị ơi cho em hỏi giá gói tháng', age=40)
silent_decision = {
    'bot_id': bot_id,
    'chat_id': 'g11',
    'ts': NOW - 39,
    'text': 'giá gói tháng',
    'verdict': 'silent',
    'candidate': True,
    'silence_code': 'below_threshold',
    'mode': 'on',
    'score': 0.5,
    'threshold': 0.6,
}
decision_id = rps.log_decision(silent_decision, NOW - 39)
response = ai_reply(taught_chat)
expect(
    'tin mà bộ phán xử đã chọn im: gửi xong báo taught',
    response.status_code == 200 and response.json()['taught'] is True,
    response.text,
)
expect(
    "quyết định im được gắn nhãn 'im nhầm' nặng nhất",
    rps.get_decision(decision_id)['label'] == 'missed'
    and rps.get_decision(decision_id)['label_weight'] == 1.5,
    rps.get_decision(decision_id),
)

fresh_round()
response = ai_reply(add_message('g12', 'customer', 'tin không có quyết định im nào', age=40))
expect(
    'không có quyết định im thì không dạy (taught false) nhưng vẫn gửi bình thường',
    response.status_code == 200 and response.json()['taught'] is False and len(sent) == 1,
)


# 6. The page needs to know whether the bot is running.
def running_flag(conversation_id):
    return client.get(f'/conversations/{conversation_id}/messages').json()['bot_running']


fresh_round()
expect(
    'GET messages trả bot_running theo trạng thái thật của bot', running_flag(group_chat) is True
)
bot_running['on'] = False
expect('bot tắt thì bot_running là false', running_flag(group_chat) is False)
expect('cuộc chat không bot thì bot_running là false', running_flag(botless_chat) is False)

# 7. The owner's own typed reply keeps working as before.
fresh_round()
typed_chat = add_message('g13', 'customer', 'gõ tay', age=10)
response = client.post(f'/conversations/{typed_chat}/reply', data={'text': 'Dạ em xin lỗi ạ'})
# Deliberate change: naota-zalo 1.3.0 feeds the account's own messages back into the poll with
# `isSelf`, so what the owner typed here (and Naota already stored) has to be remembered as an
# echo, or the inbox would show it twice. The bot still steps back because the chat switches to
# the human-takeover mode (next check), no "owner typed by hand" marker needed.
expect(
    'chủ gõ tay được nhớ là tiếng vọng (không hiện hai lần trong Hộp thư)',
    [echo[2] for echo in echoes] == ['Dạ em xin lỗi ạ'],
    echoes,
)
expect(
    'chủ gõ tay vẫn tiếp quản như cũ (refactor gom đường gửi không đổi hành vi)',
    response.status_code == 200
    and response.json()['tiep_quan'] is True
    and sent[0]['text'] == 'Dạ em xin lỗi ạ'
    and sent[0]['type'] == 'group'
    and conversations.chi_tiet(typed_chat)['mode'] == 'human'
    and count_by(typed_chat, 'human') == 1,
)

# 8. Drafting a PRIVATE message for one comment (the "Message privately" box had lost its A.I.
# button).
fresh_round()


def comment_event(message_id, sender, text, chat='cmt:900_1', name='Lan Anh'):
    from_customer = sender == 'customer'
    event = {
        'channel': 'messenger',
        'account_id': 'pg1',
        'account_name': 'Trang',
        'bot_id': bot_id,
        'external_chat_id': chat,
        'chat_type': 'private',
        'chat_title': 'Bình luận',
        'sender_type': sender,
        'sender_id': 'u900' if from_customer else '',
        'sender_name': name if from_customer else 'Nhi Mai',
        'text': text,
        'external_message_id': message_id,
    }
    return conversations.ghi_su_kien(event)['conversation_id']


comment_thread = comment_event('900_1', 'customer', 'Naota')
comment_event('900_2', 'ai', 'Em cảm ơn bác, em gửi thông tin qua Messenger ạ')
comment_event('900_3', 'customer', 'Còn chỗ không?', name='Lan')
response = ai_reply(comment_thread, 'draft', private_to='900_1', instruction='gửi link khoá học')
body = response.json()
expect(
    'private: 200, the suggested text comes back marked private',
    response.status_code == 200
    and body.get('ok')
    and body.get('private') is True
    and body['text'].startswith('Dạ gói tháng'),
    response.text,
)
expect(
    "private: NOT kept as the comment thread's draft (its Send would answer publicly)",
    not (conversations.chi_tiet(comment_thread) or {}).get('draft') and 'draft' not in body,
    conversations.chi_tiet(comment_thread),
)
expect(
    'private: nothing sent, nothing written to the inbox',
    sent == [] and count_by(comment_thread, 'ai') == 1 and count_by(comment_thread, 'human') == 0,
)
expect(
    "private: the Agent answers the comment being messaged, not someone else's newer comment",
    len(engine_calls) == 1
    and '\nNaota' in engine_calls[0][0]
    and 'Còn chỗ' not in engine_calls[0][0]
    and engine_calls[0][1]['message_id'] == '900_1'
    and engine_calls[0][1]['user_name'] == 'Lan Anh',
    engine_calls,
)
private_prompt = engine_calls[0][0]
expect(
    'private: the Agent is told it writes a private Messenger message to that person, with the '
    "owner's order",
    all(
        piece in private_prompt
        for piece in ('TIN NHẮN RIÊNG', 'Messenger', 'Lan Anh', 'gửi link khoá học')
    ),
    private_prompt,
)
expect(
    "private: the 'public comment' note is gone (it would make the A.I. write a public answer)",
    'PUBLIC COMMENT' not in private_prompt,
    private_prompt,
)
expect(
    'private: runs as a draft (no session write, trace undone)',
    engine_calls[0][2].get('ghi_kho') is False and len(undos) == 1,
    (engine_calls[0][2], undos),
)

fresh_round()
response = ai_reply(comment_thread, 'draft', private_to='khong_co')
expect(
    'private: a comment not in the thread is 400 no_comment, the Agent does not run',
    response.status_code == 400
    and response.json().get('code') == 'no_comment'
    and engine_calls == [],
    response.text,
)
response = ai_reply(group_chat, 'draft', private_to='m1')
expect(
    'private: a chat that is not a comment thread is refused, the Agent does not run',
    response.status_code == 400
    and response.json().get('code') == 'no_comment'
    and engine_calls == [],
    response.text,
)

print()
if failed:
    print(f'{len(failed)} FAIL')
    sys.exit(1)
print('ALL PASS')
