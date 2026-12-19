"""Hộp thư hiện dòng "Bot im: lý do": GET /conversations/{id}/messages trả `bot_silence` và `bot_name`.

    python tests/run.py hoi_thoai_bot_im      (KHÔNG mạng)

Chủ shop hay hỏi vì sao bot không đáp một tin. Lý do đã nằm trong nhật ký bộ phán xử, chỉ là phải
mở menu mới xem được. Ở đây canh lúc nào dòng đó ĐƯỢC hiện, vì hiện nhầm còn gây hiểu lầm hơn:
  - cuộc chat đang để AI trực, tin cuối do khách gửi, và quyết định mới nhất là `silent` cho chính tin đó;
  - bot đã trả lời, người thật đã nhận tiếp, quyết định thuộc tin cũ, hay quyết định là `reply` thì ẩn;
  - chưa có kho bộ phán xử thì ẩn và KHÔNG sinh file; kho hỏng cũng không làm hỏng việc đọc hội thoại.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-htim-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_reply_policy_store as rps  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402

failed = []


def expect(label, passed, shown=''):
    tail = '  [' + str(shown) + ']' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


bot_id, _ = chatbot_store.create_bot({'name': 'Nhi Mai', 'agent_slug': 'a', 'brain': 'brain'})
NOW = time.time()


def post(chat, sender, text, bot=None, age=0):
    """Record one group message `age` seconds ago and return its conversation id."""
    from_customer = sender == 'customer'
    event = {
        'channel': 'zalo_personal',
        'account_id': 'zp1',
        'bot_id': bot_id if bot is None else bot,
        'external_chat_id': chat,
        'chat_type': 'group',
        'chat_title': 'Nhóm ' + chat,
        'sender_type': sender,
        'sender_id': 'u' + chat if from_customer else '',
        'sender_name': 'Lan',
        'text': text,
        'created_at': NOW - age,
    }
    return conversations.ghi_su_kien(event)['conversation_id']


def judge(chat, verdict='silent', code='below_threshold', age=0, **extra):
    """Write a reply-policy decision for `chat`; a negative age puts it just after the message."""
    stamp = NOW - age
    decision = dict(
        bot_id=bot_id,
        chat_id=chat,
        ts=stamp,
        text='x',
        verdict=verdict,
        candidate=True,
        silence_code=code,
        mode='on',
        score=0.52,
        threshold=0.6,
    )
    decision.update(extra)
    return rps.log_decision(decision, stamp)


from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)


def thread(conversation_id):
    return client.get(f'/conversations/{conversation_id}/messages').json()


def silence_of(conversation_id):
    return thread(conversation_id)['bot_silence']


untouched = post('g0', 'customer', 'hỏi giá')
expect(
    'kho bộ phán xử chưa có: không có dòng bot im và KHÔNG tạo file',
    silence_of(untouched) is None and not rps.db_path().exists(),
)
expect('nhưng vẫn trả tên bot', thread(untouched)['conversation']['bot_name'] == 'Nhi Mai')

quiet = post('g1', 'customer', 'gói tháng bao nhiêu')
judge('g1', age=-1)
line = silence_of(quiet)
expect(
    'tin khách cuối + quyết định im cho đúng tin đó: có dòng bot im, kèm mã, điểm và ngưỡng',
    line
    and line['code'] == 'below_threshold'
    and abs(line['score'] - 0.52) < 1e-9
    and abs(line['threshold'] - 0.6) < 1e-9,
    line,
)

answered = post('g2', 'customer', 'chào')
judge('g2', age=-1)
post('g2', 'ai', 'dạ chào chị')
expect('bot đã đáp (tin cuối là của bot): không có dòng bot im', silence_of(answered) is None)

taken_over = post('g3', 'customer', 'ai biết đặt lịch')
judge('g3', age=-1)
conversations.dat_che_do(taken_over, 'human')
expect(
    'người thật đang tiếp quản: không có dòng bot im (im là hiển nhiên)',
    silence_of(taken_over) is None,
)

stale = post('g4', 'customer', 'tin mới hơn quyết định', age=0)
judge('g4', age=300)
expect(
    'quyết định cũ hơn tin cuối hơn 60 giây (thuộc tin trước): không hiện',
    silence_of(stale) is None,
)

replied = post('g5', 'customer', 'được gọi tên')
judge('g5', verdict='reply', code='', age=-1)
expect('quyết định là reply: không hiện', silence_of(replied) is None)

botless = post('g6', 'customer', 'không bot trực', bot='')
expect(
    'cuộc chat không có bot: không hiện',
    silence_of(botless) is None and thread(botless)['conversation']['bot_name'] == '',
)

hard_rule = post('g7', 'customer', 'chuyện phiếm')
judge('g7', code='no_signal', age=-1, score=None, threshold=None)
rule_line = silence_of(hard_rule)
expect(
    'im vì luật cứng (no_signal, không có điểm): vẫn hiện, điểm là null',
    rule_line and rule_line['code'] == 'no_signal' and rule_line['score'] is None,
    rule_line,
)

neighbour = post('g8', 'customer', 'cuộc chat khác không bị lẫn')
expect('quyết định của cuộc chat khác không lẫn sang', silence_of(neighbour) is None)


def broken_store(*args, **kwargs):
    raise RuntimeError('kho hỏng')


# A store that throws must cost only the silence line, never the thread itself.
real_last_decision = rps.last_decision
rps.last_decision = broken_store
try:
    body = thread(quiet)
finally:
    rps.last_decision = real_last_decision
expect(
    'kho lỗi: hội thoại vẫn đọc được, chỉ mất dòng bot im',
    body['ok'] and body['bot_silence'] is None and len(body['messages']) == 1,
)

page_script = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
expect(
    'giao diện đọc bot_silence từ server và vẽ dưới tin cuối',
    'data.bot_silence' in page_script and 'renderSilenceLine(conv)' in page_script,
)

print()
if failed:
    print(f'{len(failed)} FAIL')
    sys.exit(1)
print('ALL PASS')
