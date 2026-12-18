"""Sending a reply card from the inbox "Bàn với Agent" panel leaves the bot on duty.

    python tests/run.py agent_card_keeps_bot      (no network: the channel send is faked)

Guarded:
  1. The card goes out through the inbox's own Send path, marked `via: agent_card`, and the chat
     stays in `ai` mode: the bot keeps answering this customer.
  2. A chat the owner had already taken over (`human`) stays theirs.
  3. The Stats tab counts such a message as Naota's work, not as a hand reply.
  4. The answer tells the panel the bot is on duty, so it can offer "I'll reply" (one tap pauses
     the bot), and that tap uses the ordinary mode route.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agent-card-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

BRAIN = Path(tempfile.mkdtemp(prefix='naota-agent-card-brain-'))
(BRAIN / 'agents').mkdir()
(BRAIN / 'agents' / 'sale-demo.md').write_text(
    '---\nname: Sale Demo\nrole: Tư vấn\n---\nTrả lời khách ngắn gọn.\n', encoding='utf-8'
)

import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import inbox_agent_chat as iac  # noqa: E402
import routes.conversations as conversations_routes  # noqa: E402
import main  # noqa: E402,F401  (wires inbox_agent_chat.Deps)

_fails = []


def check(name, cond, extra=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{extra}]' if extra and not cond else ''))
    if not cond:
        _fails.append(name)


SENT = []


async def fake_channel_send(conv, text, **kw):
    SENT.append((conv['id'], text))
    return True, ''


conversations_routes._send_text = fake_channel_send

bot, err = chatbot_store.create_bot(
    {'name': 'Shop Demo', 'agent_slug': 'sale-demo', 'agent_brain': str(BRAIN), 'brain': str(BRAIN)}
)
check('a bot speaking as the agent', bool(bot), err)


def customer(chat, text, ext):
    return conversations.ghi_su_kien(
        {
            'channel': 'messenger',
            'account_id': 'page-demo',
            'account_name': 'Shop Demo',
            'bot_id': bot,
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': 'customer',
            'sender_id': chat,
            'sender_name': 'Khách A',
            'text': text,
            'external_message_id': ext,
        }
    )['conversation_id']


def send(conv, text):
    return asyncio.run(iac.send_reply(conv, text, iac.reply_key(text)))


start = time.time() - 1
conv = customer('psid-a', 'Cho em hỏi giá', 'a1')
check('a new chat starts with the bot on duty', conversations.chi_tiet(conv)['mode'] == 'ai')

r = send(conv, 'Dạ hộp lớn giá 200k ạ')
row = [m for m in conversations.tin_nhan(conv) if m.get('sender_type') == 'human'][-1]
meta = row.get('metadata') or {}
check(
    'the card went out to the customer',
    r.get('ok') and SENT[-1] == (conv, 'Dạ hộp lớn giá 200k ạ'),
    r,
)
check('the message is marked as sent from an agent card', meta.get('via') == iac.SENT_VIA, meta)
check('the bot stays on duty in that chat', conversations.chi_tiet(conv)['mode'] == 'ai')
check(
    'the panel is told the bot is on duty',
    r.get('bot_on_duty') is True and not r.get('tiep_quan'),
    r,
)

stats = conversations.insights(start, time.time() + 5)
check('the Stats tab counts it as Naota work, not a hand reply', stats['human'] == 0, stats)

# The owner had already chosen to answer this customer themself.
conv2 = customer('psid-b', 'Ship tỉnh không', 'b1')
conversations.dat_che_do(conv2, 'human')
r = send(conv2, 'Dạ có ship toàn quốc ạ')
check('a chat the owner took over stays theirs', conversations.chi_tiet(conv2)['mode'] == 'human')
check(
    'and the panel offers no pause button there', r.get('ok') and r.get('bot_on_duty') is False, r
)

# "I'll reply" in the toast: the ordinary mode route pauses the bot.
from fastapi.testclient import TestClient  # noqa: E402

cl = TestClient(main.app)
res = cl.post(f'/conversations/{conv}/mode', data={'mode': 'human'})
check(
    'one tap pauses the bot afterwards',
    res.status_code == 200 and conversations.chi_tiet(conv)['mode'] == 'human',
    res.text,
)

js = (ROOT / 'dashboard' / 'inbox-agent-chat.js').read_text(encoding='utf-8')
check(
    'the panel shows the on-duty toast with its action',
    'ib.ag_sent_on_duty' in js and 'ib.ag_pause_bot' in js and 'bot_on_duty' in js,
)

print()
if _fails:
    print(f'FAIL - test_agent_card_keeps_bot: {len(_fails)} check(s) failed')
    sys.exit(1)
print('OK - test_agent_card_keeps_bot: all pass')
