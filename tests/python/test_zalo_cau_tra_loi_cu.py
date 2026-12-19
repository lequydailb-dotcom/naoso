"""Personal Zalo: a customer who keeps typing while the bot drafts gets ONE merged answer.

    python tests/run.py cau_tra_loi_cu      (offline, fake MCP)

Real case: a parent sent messages 8 to 15 seconds apart while each draft took the bot 8 to 18
seconds. The next message landed mid-draft, so the reply that went out was already stale ("please
send your phone number" right after they had sent it), and the later message then got a reply of
its own. Now a finished draft is dropped if the customer has typed more text in the meantime, and
their words are carried into the next turn alongside the new message.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpcu-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402,F401
import chatbot_runtime  # noqa: E402
import conversations  # noqa: E402,F401
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


ACCOUNT = {'id': 'zalo-1', 'label': 'Zalo của tôi', 'connector_id': 'zalo'}
KNOWN_THREADS = ('u1', 'u2', 'u3', 'u4')


class FakeZalo:
    """Everything the fake MCP and the fake answer engine record or are told to do."""

    def __init__(self):
        self.sent = []  # zalo_send_message payloads
        self.inbox = []  # messages the next zalo_get_messages call hands out
        self.turns = []  # (customer text, meta) for every answer turn started
        self.gates = []  # one Event per turn to hold, in order
        self.crash_when = []  # a turn whose text contains this raises
        self.message_seq = 0

    def reset(self):
        self.sent.clear()
        self.turns.clear()
        self.gates.clear()
        zc._BO_DO.clear()

    def hold_next_turn(self):
        gate = asyncio.Event()
        self.gates.append(gate)
        return gate

    def message(self, thread, text, seconds_ago, kind='text'):
        self.message_seq += 1
        return {
            'threadId': thread,
            'from': thread,
            'type': kind,
            'text': text,
            'id': f'm{self.message_seq}',
            'ts': int((time.time() - seconds_ago) * 1000),
            'threadType': 0,
        }


fake = FakeZalo()


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        fake.sent.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        threads = [{'threadId': t, 'name': 'Khách ' + t, 'type': 'user'} for t in KNOWN_THREADS]
        return {'threads': threads}
    if tool == 'zalo_get_messages':
        batch = list(fake.inbox)
        fake.inbox.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
zc.start = lambda: True


async def fake_answer(text, meta, progress):
    """Mirror `chatbot_runtime._answer` where it matters: ask `_luot_cu` once the draft is done."""
    fake.turns.append((text, dict(meta)))
    if fake.gates:
        await fake.gates.pop(0).wait()
    if fake.crash_when and fake.crash_when[0] in text:
        fake.crash_when.pop()
        raise RuntimeError('engine gãy')
    if chatbot_runtime._luot_cu(meta):
        return {'text': '', 'files': [], 'im_lang': True, 'khach_nhan_them': True}
    return {'text': 'Dạ em trả lời: ' + text[-30:], 'files': []}


async def receive(*messages):
    fake.inbox.extend(messages)
    await zc.doc_mot_lan(dict(ACCOUNT))
    await asyncio.sleep(0.2)


async def flush_queue(seconds_ahead=30):
    released = zc.xa_hang_cho('zalo-1', time.time() + seconds_ahead)
    await asyncio.sleep(0.2)
    return released


async def release(gate):
    gate.set()
    await asyncio.sleep(0.5)


def stale_meta(**fields):
    return {'account_id': 'zalo-1', 'chat_id': 'u1', **fields}


async def second_message_mid_draft():
    """The reported case: message two arrives while turn one is still drafting."""
    fake.reset()
    gate = fake.hold_next_turn()
    await receive(fake.message('u1', 'Con sinh ngày 15/05/2012', 20))
    await flush_queue()
    check(
        'turn one is drafting, nothing sent yet',
        len(fake.turns) == 1 and not fake.sent,
        (fake.turns, fake.sent),
    )
    check('turn one carries seq_cuoi = 1', fake.turns[0][1].get('seq_cuoi') == 1, fake.turns[0][1])
    await receive(fake.message('u1', 'Hiền 0900000000', 2))
    released = await flush_queue()
    check(
        'message two waited its 5 s: turn two is handed out and queues for the chat lock',
        released == 1 and len(fake.turns) == 1,
        (released, fake.turns),
    )
    await release(gate)
    check(
        'turn one finished after more text arrived: the stale reply is NOT sent',
        len(fake.sent) == 1,
        fake.sent,
    )
    check(
        'turn two runs afterwards and exactly ONE reply goes out',
        len(fake.turns) == 2 and len(fake.sent) == 1,
        (fake.turns, fake.sent),
    )
    second_text, second_meta = fake.turns[1]
    lead_note = second_meta.get('ghi_chu_dau') or ''
    check(
        "turn two gets a note: the earlier reply was unsent, plus turn one's customer text",
        'CHƯA được gửi' in lead_note and 'Con sinh ngày 15/05/2012' in lead_note,
        lead_note,
    )
    check(
        "turn two's customer text is untouched by the note (clean Inbox)",
        second_text == 'Hiền 0900000000',
        second_text,
    )
    check(
        'the drop count is tracked so there can be a ceiling',
        second_meta.get('bo_do_n') == 1,
        second_meta,
    )
    check('the carried text is cleared once used', ('zalo-1', 'u1') not in zc._BO_DO)


async def quiet_customer_sends_normally():
    fake.reset()
    await receive(fake.message('u2', 'Cho em hỏi lịch học', 20))
    await flush_queue()
    check(
        'nobody typed more: a normal reply, no note',
        len(fake.sent) == 1 and not fake.turns[0][1].get('ghi_chu_dau'),
        (fake.sent, fake.turns),
    )


async def sticker_does_not_make_reply_stale():
    fake.reset()
    gate = fake.hold_next_turn()
    await receive(fake.message('u3', 'Thầy ơi cho em hỏi học phí', 20))
    await flush_queue()
    seq_before = zc._SEQ.get(('zalo-1', 'u3'), 0)
    await receive(fake.message('u3', '[Zalo cá nhân: khách gửi sticker]', 2, kind='sticker'))
    check('a sticker does not bump the counter', zc._SEQ.get(('zalo-1', 'u3'), 0) == seq_before)
    await release(gate)
    check('a sticker mid-draft still lets the reply go out', len(fake.sent) == 1, fake.sent)


def drop_ceiling():
    """After MAX_BO_DO drops in a row the next draft is sent even if the customer keeps typing."""
    check(
        'below the ceiling a draft may be dropped',
        chatbot_runtime._luot_cu(stale_meta(seq_cuoi=0, bo_do_n=zc.MAX_BO_DO - 1)),
    )
    check(
        'at the ceiling it is sent',
        not chatbot_runtime._luot_cu(stale_meta(seq_cuoi=0, bo_do_n=zc.MAX_BO_DO)),
    )
    check(
        'a turn without seq_cuoi (groups, Telegram, wait off) is never dropped',
        not chatbot_runtime._luot_cu(stale_meta()),
    )


async def carried_text_lifetime():
    """Carried text expires when it goes cold, and comes back if the next turn crashes."""
    zc._BO_DO.clear()
    zc.bo_do_gui('zalo-1', 'u4', ['a', 'b'], 2)
    carried = zc.lay_bo_do('zalo-1', 'u4')
    check(
        'carried text comes back in order with its count, then is cleared',
        carried.get('texts') == ['a', 'b']
        and carried.get('n') == 2
        and zc.lay_bo_do('zalo-1', 'u4') == {},
        carried,
    )
    zc.bo_do_gui('zalo-1', 'u4', ['cũ'], 1)
    check(
        'text held too long is discarded, not mixed into a chat that went cold',
        zc.lay_bo_do('zalo-1', 'u4', now=time.time() + zc.BO_DO_TUOI + 5) == {},
    )

    fake.reset()
    gate = fake.hold_next_turn()
    await receive(fake.message('u4', 'Cho em hỏi một chút', 20))
    await flush_queue()
    await receive(fake.message('u4', 'về lớp 9 ạ', 2))
    await flush_queue()
    fake.crash_when.append('về lớp 9')  # turn two, waiting on the lock, will crash
    await release(gate)
    check(
        "if the next turn crashes the dropped turn's customer text is put back, not lost",
        ('zalo-1', 'u4') in zc._BO_DO
        and 'Cho em hỏi một chút' in zc._BO_DO[('zalo-1', 'u4')]['texts'],
        zc._BO_DO,
    )


async def main():
    transport = zp.Transport(
        'zalo-1', [], fake_answer, cfg_fn=lambda: {'id': 'bot-x', 'reply_when': 'mention'}
    )
    transport.start()
    await second_message_mid_draft()
    await quiet_customer_sends_normally()
    await sticker_does_not_make_reply_stale()
    drop_ceiling()
    await carried_text_lifetime()
    transport.stop()


asyncio.run(main())
print()
print('TẤT CẢ XANH' if not failures else 'ĐỎ: ' + ', '.join(failures))
sys.exit(1 if failures else 0)
