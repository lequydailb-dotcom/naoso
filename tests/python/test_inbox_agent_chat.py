"""The "Bàn với Agent" panel: from the Conversations page the owner talks over one customer chat
with the agent that speaks for that chat's bot.

Run it with `python tests/run.py inbox_agent_chat`. Nothing touches the network: only the engine
call under `_tg_answer` is swapped out, so sessions, storage and the end-of-turn work are real.

What the script walks through, roughly from the costliest breakage down:

- Owner turns. A panel turn is the owner talking to the bot's agent on the "inbox" channel, in the
  agent's own brain. Each customer chat maps to a single stored conversation tagged
  `inbox@<slug>`, so it shows in that agent's history on the Partners page and never in the Chat
  page list.
- The context block. In front of the owner's words sits a `[CUSTOMER CHAT: ...]` block with the
  customer's messages, the profile and the rules taught so far. An unchanged chat is not sent
  twice, and every view of the turn strips the block so the history shows only what was typed.
- Cards. The answer is cut into prose, `customer-reply` cards and `customer-rule` cards.
- The reply box. "Put it in the reply box" fills the chat's waiting draft and sends nothing.
- Rules. Saved for every customer, a rule becomes a lesson in the agent's `customers` scope, which
  the bot's own prompt reads. Saved for one customer, it lives on that chat and the bot reads it
  there only, never inside the model-written profile the bot must not take orders from. Undo
  reverses both. A `NAOTA_RULE` line here only yields a card and stores nothing by itself, since
  the customer's words share the turn and may be its source. The conversation log and the
  self-learning digest see the turn without its block for the same reason.
- No bot, or a bot whose agent is gone: the panel says so and runs nothing.
- Moving the bot to another agent starts a fresh discussion for that agent.
- Files from the + button: only staged uploads are accepted, listed in the block for the agent to
  open and shown again in the owner's bubble. Any other path is refused before the engine starts.
- Stop: the running turn is cancelled and its engine killed; the next turn resends the whole chat.
  A cancel that does not come from Stop (a server shutdown) still propagates.
- Steering: a message typed mid-answer reaches the running turn at its next step and lands between
  question and answer. An engine that cannot read mid-way gets it as a follow-up turn right after.
  Stop drops it and reports that.
- Model and effort chips: a pick drives only this discussion's next turns. The agent file, its
  customer bot and the main chat keep their settings, and clearing a pick follows the agent again.
"""

import _paths  # noqa: F401  (puts server/ on sys.path before the server imports below)
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-inbox-agent-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

BRAIN = Path(tempfile.mkdtemp(prefix='naota-inbox-agent-brain-'))
BRAIN_ROOT = str(BRAIN)
AGENTS_DIR = BRAIN / 'agents'
AGENTS_DIR.mkdir()
SALE_AGENT_FILE = AGENTS_DIR / 'sale-ha-loc.md'
SALE_AGENT_FILE.write_text(
    '---\nname: Sale Hà Lộc\nrole: Tư vấn bán đá cắt\n---\nTrả lời khách ngắn gọn, xưng em.\n',
    encoding='utf-8',
)

import agent_lessons  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import inbox_agent_chat as iac  # noqa: E402
import sessions  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import steer_inbox  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  [{detail}]'
    print(line)
    if not passed:
        failures.append(label)


# The engine is replaced just under `_tg_answer`: every call is recorded and answered with the
# text the current step has queued in NEXT_ANSWER.
ENGINE_CALLS = []
NEXT_ANSWER = {'text': ''}


async def scripted_engine(text, meta, progress, **kw):
    record = {'text': text, 'meta': dict(meta or {})}
    for field in ('channel', 'agent', 'brain', 'conv_sid'):
        record[field] = kw.get(field)
    ENGINE_CALLS.append(record)
    if progress:
        await progress('✍ Đang soạn câu trả lời…')
    return {'text': NEXT_ANSWER['text'], 'files': []}


main._tg_answer_engine = scripted_engine

bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Kim Khí Hà Lộc',
        'agent_slug': 'sale-ha-loc',
        'agent_brain': BRAIN_ROOT,
        'brain': BRAIN_ROOT,
    }
)
check('a bot speaking as the agent', bool(bot_id), create_error)


def record_inbound(**fields):
    """Store one incoming Messenger event on page1 and return its conversation id."""
    event = {
        'channel': 'messenger',
        'account_id': 'page1',
        'chat_type': 'private',
        'sender_type': 'customer',
    }
    event.update(fields)
    return conversations.ghi_su_kien(event)['conversation_id']


def customer_says(text, message_id, chat_id='psid-1', name='Lê Văn Tâm'):
    return record_inbound(
        account_name='Kim Khí Hà Lộc',
        bot_id=bot_id,
        external_chat_id=chat_id,
        sender_id=chat_id,
        sender_name=name,
        text=text,
        external_message_id=message_id,
    )


chat = customer_says('2 hộp 100v đúng kg', 'm1')
customer_says('Giao hàng nhận hàng thanh toán ạ', 'm2')
conversations.set_note(chat, 'Khách ở Hà Nội, hỏi đá cắt inox.')
client = TestClient(main.app)


def panel_url(conv_id, action=''):
    url = f'/conversations/{conv_id}/agent-chat'
    return f'{url}/{action}' if action else url


def load_panel(conv_id=None):
    return client.get(panel_url(chat if conv_id is None else conv_id)).json()


def ask(text, conv_id=None, **form):
    target = chat if conv_id is None else conv_id
    return client.post(panel_url(target), data={'text': text, **form})


def post_rule(text, action, where=None):
    form = {'text': text, 'action': action}
    if where:
        form['where'] = where
    return client.post(panel_url(chat, 'rule'), data=form)


def send_card(text, key):
    return client.post(panel_url(chat, 'send'), data={'text': text, 'key': key})


def set_mode(**form):
    return client.post(panel_url(chat, 'mode'), data=form)


def part_types(parts):
    return [part['type'] for part in parts]


def owner_bubbles(view):
    return [m for m in view.get('messages') or [] if m['role'] == 'user']


typed_words = main.share_render.chu_nguoi_go

# --- Section 6, checked first: what the panel shows before any turn has run ---
resp = client.get(panel_url(chat))
body = resp.json()
agent_card = body.get('agent') or {}
check(
    'the panel names the agent behind the bot',
    resp.status_code == 200
    and agent_card.get('name') == 'Sale Hà Lộc'
    and agent_card.get('bot_name') == 'Kim Khí Hà Lộc',
    body,
)
check('no discussion yet', body.get('messages') == [], body.get('messages'))
check(
    "the panel gets the agent's own face, the default one drawn from its slug when none was picked",
    agent_card.get('avatar') == main.agent_avatar.for_agent({}, 'sale-ha-loc'),
    agent_card.get('avatar'),
)
sale_agent_text = SALE_AGENT_FILE.read_text(encoding='utf-8')
SALE_AGENT_FILE.write_text(
    sale_agent_text.replace(
        'role: Tư vấn', 'avatar:\n  shape: star\n  palette: jade\nrole: Tư vấn', 1
    ),
    encoding='utf-8',
)
picked_face = (load_panel().get('agent') or {}).get('avatar') or {}
check(
    "and the face picked on the agent's card when there is one",
    picked_face.get('shape') == 'star' and picked_face.get('palette') == 'jade',
    picked_face,
)
SALE_AGENT_FILE.write_text(sale_agent_text, encoding='utf-8')

botless_chat = record_inbound(
    external_chat_id='psid-9',
    sender_name='Ai đó',
    text='alo',
    external_message_id='z1',
    bot_id='',
)
conversations._set_meta_key(botless_chat, 'x', 1)
body = load_panel(botless_chat)
check(
    'a chat without a bot says so',
    body.get('agent') is None and body.get('reason') in ('no_bot', 'no_agent'),
    body,
)
resp = ask('Khách này sao?', conv_id=botless_chat)
check(
    'and runs nothing',
    resp.status_code == 400 and not ENGINE_CALLS,
    (resp.status_code, resp.json()),
)

# --- Sections 1 to 3: one owner turn, what the agent reads, how the answer comes back ---
NEXT_ANSWER['text'] = (
    'Khách gần như đã chốt, chỉ thiếu địa chỉ. Em soạn sẵn:\n\n'
    '```customer-reply\nDạ anh lấy combo 2 hộp giá 420k ạ. Anh gửi em tên, số điện thoại và địa chỉ nhé.\n```\n\n'
    'Còn điều này em ghi thành quy tắc:\n\n'
    '```customer-rule\nKhách viết "100v", "đúng kg" là hỏi quy cách: báo ngay 1 hộp 50 viên giá 210k.\n```'
)
resp = ask('Khách này nên chốt sao em?')
body = resp.json()
check('the turn answers', resp.status_code == 200 and body.get('ok'), body)
first_call = ENGINE_CALLS[-1] if ENGINE_CALLS else {}
called_agent = first_call.get('agent') or {}
check(
    "an owner turn with the bot's agent, on the inbox channel",
    first_call.get('channel') == 'inbox'
    and called_agent.get('slug') == 'sale-ha-loc'
    and Path(str(called_agent.get('brain'))).resolve() == BRAIN.resolve(),
    first_call,
)
engine_text = first_call.get('text') or ''
check(
    "the agent reads the customer chat in front of the owner's words",
    engine_text.startswith(iac.CONTEXT_PREFIX)
    and '2 hộp 100v đúng kg' in engine_text
    and 'Giao hàng nhận hàng' in engine_text
    and engine_text.rstrip().endswith('Khách này nên chốt sao em?'),
    engine_text[:300],
)
check('with the customer profile', 'Khách ở Hà Nội' in engine_text)
check(
    'and how to answer here (cards, not sending to the customer)',
    'customer-reply' in engine_text
    and 'customer-rule' in engine_text
    and 'never send anything to the customer' in engine_text,
)
check(
    "the block ends exactly once, before the owner's words",
    engine_text.count(']\n\n') == 1 and typed_words(engine_text) == 'Khách này nên chốt sao em?',
    typed_words(engine_text)[:120],
)
cards = (body.get('message') or {}).get('parts') or []
check(
    'the answer comes back as text, a reply card, text, a rule card',
    part_types(cards) == ['text', 'reply', 'text', 'rule'],
    cards,
)
check(
    'the reply card holds just the message',
    cards[1]['text'].startswith('Dạ anh lấy combo') and '```' not in cards[1]['text'],
    cards[1],
)
check('a new rule card', cards[3].get('state') == 'new' and cards[3].get('key'), cards[3])
reply_card = cards[1]
rule_text = cards[3]['text']

session_id = body.get('session_id')
session_row = main.get_store().get_session(session_id) or {}
check(
    "one stored conversation, labelled for the agent's history",
    session_row.get('channel') == 'inbox@sale-ha-loc',
    session_row,
)
check(
    'named after the customer',
    'Lê Văn Tâm' in str(session_row.get('title')),
    session_row.get('title'),
)
chat_page_ids = [s['id'] for s in main.get_store().list_sessions(limit=50, brain=None)]
check("kept out of the Chat page's own list", session_id not in chat_page_ids, chat_page_ids)
history_channels = main._agent_history_channels(BRAIN_ROOT, 'agent:sale-ha-loc')
check(
    "listed in the agent's history channels",
    'inbox@sale-ha-loc' in history_channels,
    history_channels,
)
check(
    'the agent prompt knows it is the inbox panel',
    'Bàn với Agent' in main._agent_chat_prompt(BRAIN_ROOT, 'sale-ha-loc', 'inbox', session_id),
)

shown = load_panel().get('messages') or []
check(
    "the discussion reads back as typed: the owner's words, then the cards",
    [m['role'] for m in shown] == ['user', 'assistant']
    and shown[0]['text'] == 'Khách này nên chốt sao em?'
    and part_types(shown[1]['parts']) == ['text', 'reply', 'text', 'rule'],
    shown,
)

NEXT_ANSWER['text'] = 'Dạ em hiểu.'
ask('Ok em')
repeat_call = ENGINE_CALLS[-1]
check(
    'the same conversation the next time',
    repeat_call.get('conv_sid') == session_id,
    (repeat_call.get('conv_sid'), session_id),
)
check(
    'nothing new from the customer: the chat is not sent again',
    '2 hộp 100v' not in repeat_call['text'] and 'No new message' in repeat_call['text'],
    repeat_call['text'][:300],
)
customer_says('Shop ơi còn hàng không', 'm3')
ask('Khách hỏi thêm kìa')
check(
    'a new customer message: the chat goes in again',
    'Shop ơi còn hàng không' in ENGINE_CALLS[-1]['text'],
)

# --- Section 4: the reply card ---
resp = client.post(panel_url(chat, 'reply'), data={'text': reply_card['text']})
draft = conversations.draft_of(conversations.chi_tiet(chat))
check(
    "Put it in the reply box: the chat's waiting draft",
    resp.status_code == 200 and draft and draft['text'] == reply_card['text'],
    draft,
)
check(
    'nothing was sent to the customer',
    not [m for m in conversations.tin_nhan(chat) if m.get('sender_type') in ('ai', 'human')],
)

# Sending straight from the card: whatever words the card holds, edited or not, go to the customer.
check(
    'a reply card carries its key and starts unsent',
    reply_card.get('key') == iac.reply_key(reply_card['text']) and reply_card.get('state') == 'new',
    reply_card,
)
check("the panel sends through the inbox's own Send", iac._DEPS.send is not None)
resp = send_card('Dạ anh gửi em địa chỉ nhé', reply_card['key'])
view = load_panel()
check(
    'a send that fails (here: the test Page has no token) says so and leaves the card unsent',
    resp.status_code == 400
    and resp.json().get('error')
    and view['messages'][1]['parts'][1]['state'] == 'new',
    (resp.status_code, resp.json()),
)

OUTBOX = []
real_send = iac._DEPS.send
RACE_RULE = 'Quy tắc lưu trong lúc tin đang gửi'


async def send_while_a_rule_is_saved(conv_id, text):
    OUTBOX.append((conv_id, text))
    # The owner presses a rule card's button while this message is still on its way; that route
    # runs in a worker thread, so it can land in the middle of the send.
    iac.rule_action(conv_id, RACE_RULE, 'drop')
    return {
        'ok': True,
        'message_id': 991,
        'tiep_quan': True,
        'conversation': conversations.chi_tiet(conv_id),
    }


iac._DEPS.send = send_while_a_rule_is_saved
edited_reply = 'Dạ anh lấy combo 2 hộp giá 420k ạ. Anh cho em xin địa chỉ nhé.'
resp = send_card(edited_reply, reply_card['key'])
body = resp.json()
check(
    'Send sends the edited words to this customer',
    resp.status_code == 200 and OUTBOX == [(chat, edited_reply)],
    (resp.status_code, body, OUTBOX),
)
check(
    'and answers with the sent state',
    body.get('state') == 'sent' and body.get('sent_text') == edited_reply and body.get('tiep_quan'),
    body,
)
reread_card = load_panel()['messages'][1]['parts'][1]
check(
    'read again, the card stays sent with the words that went out',
    reread_card.get('state') == 'sent'
    and reread_card.get('sent_text') == edited_reply
    and reread_card.get('text') == reply_card['text'],
    reread_card,
)
rule_states = iac.state_of(conversations.chi_tiet(chat)).get('rules') or {}
check(
    'a rule saved while the message was on its way is kept (the Send never writes back an older state)',
    (rule_states.get(iac.rule_key(RACE_RULE)) or {}).get('status') == 'dropped',
    rule_states,
)
resp = send_card(edited_reply, reply_card['key'])
check(
    'a second Send of the same card sends nothing',
    resp.status_code == 409 and len(OUTBOX) == 1,
    (resp.status_code, OUTBOX),
)
resp = send_card('x', '../../etc')
check(
    "a key that is not a card's is refused",
    resp.status_code == 400 and len(OUTBOX) == 1,
    resp.json(),
)
resp = send_card('   ', iac.reply_key('khác'))
check('empty words are refused', resp.status_code == 400 and len(OUTBOX) == 1, resp.json())
iac._DEPS.send = real_send


def block_for(conversation):
    return iac.context_block(conversation, [], '', [], {'bot_name': 'Kim Khí'}, True)


comment_thread = {
    'id': 0,
    'channel': 'messenger',
    'channel_account_id': 'messenger:page1',
    'external_chat_id': 'cmt:1_2',
    'title': 'Chị Lan',
}
comment_block = block_for(comment_thread)
check(
    'on a comment thread the agent is told its customer-reply is posted publicly, with no private details',
    'PUBLIC comment thread' in comment_block
    and 'posted publicly' in comment_block
    and 'no private details' in comment_block,
    comment_block[:600],
)
check(
    'a private chat gets no such line',
    'PUBLIC comment thread' not in block_for(conversations.chi_tiet(chat)),
)


# --- Section 5: the rule card ---
def customer_lessons():
    return agent_lessons.lessons(
        main._resonance_store(), lessons_key, scope=agent_lessons.CUSTOMER_SCOPE
    )


def current_bot_prompt():
    return chatbot_runtime.build_bot_prompt(chatbot_store.get_bot(bot_id))


resp = post_rule(rule_text, 'save', 'all')
check(
    'saved for every customer',
    resp.status_code == 200 and resp.json().get('state') == 'saved',
    resp.json(),
)
# Read the key only after the first save: the save is what sets up the agent's job record.
lessons_key = main._agent_jobs_key(BRAIN_ROOT, 'sale-ha-loc')
saved = customer_lessons()
check(
    "as the owner's lesson in the agent's customers scope",
    len(saved) == 1 and saved[0]['source'] == 'owner' and saved[0]['text'] == rule_text,
    saved,
)
bot_prompt = current_bot_prompt()
check(
    "the bot's own prompt carries it",
    'How your owner wants customers handled' in bot_prompt and rule_text in bot_prompt,
    bot_prompt[-600:],
)
private_block = agent_lessons.prompt_block(
    main._resonance_store(), lessons_key, f'dm:{lessons_key}'
)
check("never in the agent's private chats with the owner", rule_text not in private_block)
saved_card = [p for p in load_panel()['messages'][1]['parts'] if p['type'] == 'rule'][0]
check(
    'the card remembers it was saved',
    saved_card['state'] == 'saved' and saved_card['where'] == 'all',
    saved_card,
)
learned_tab = client.get('/agents/sale-ha-loc/learned', params={'brain': BRAIN_ROOT}).json()
check(
    'the Learned tab lists it as a customer rule',
    any(
        item.get('text') == rule_text and item.get('where') == 'customers'
        for item in (learned_tab.get('lessons') or [])
    ),
    learned_tab,
)

resp = post_rule(rule_text, 'undo')
saved = customer_lessons()
check('undo takes it back', resp.json().get('state') == 'new' and not saved, saved)
check('and the bot no longer reads it', rule_text not in current_bot_prompt())

resp = post_rule(rule_text, 'save', 'one')
detail = conversations.chi_tiet(chat) or {}
check(
    'saved for this customer only: a rule kept on this chat, the profile untouched',
    resp.json().get('where') == 'one'
    and [item['text'] for item in conversations.taught_rules(detail)] == [rule_text]
    and detail.get('customer_note') == 'Khách ở Hà Nội, hỏi đá cắt inox.',
    (conversations.taught_rules(detail), detail.get('customer_note')),
)
bot_config = chatbot_store.get_bot(bot_id)


def config_in_chat(chat_id):
    where = {'chat_id': chat_id, 'account_id': 'page1', '_kenh': 'messenger'}
    return dict(bot_config, _chat_rules=chatbot_runtime.chat_rules(bot_config, where))


this_chat_config = config_in_chat('psid-1')
check(
    "the bot reads it in this chat, as the owner's rule (not inside the profile block)",
    'THIS customer handled' in chatbot_runtime.build_bot_prompt(this_chat_config)
    and rule_text in chatbot_runtime.build_bot_prompt(this_chat_config),
)
other_chat_config = config_in_chat('psid-2')
check(
    "and never in another customer's chat",
    rule_text not in chatbot_runtime.build_bot_prompt(other_chat_config),
)
customer_says('Còn hàng không shop', 'm9')
NEXT_ANSWER['text'] = 'Dạ.'
ask('Khách này nhớ gì riêng?')
check(
    "the agent sees this customer's own rules in the next turn",
    'Rules the owner already taught you for this customer only' in ENGINE_CALLS[-1]['text']
    and rule_text in ENGINE_CALLS[-1]['text'],
)
post_rule(rule_text, 'undo')
check(
    'undo takes it off this chat',
    conversations.taught_rules(conversations.chi_tiet(chat)) == [],
)
resp = post_rule(rule_text, 'drop')
check(
    'drop keeps the card without saving',
    resp.json().get('state') == 'dropped' and not customer_lessons(),
)
resp = post_rule('sk-ant-api03-' + 'x' * 40, 'save', 'all')
check('a key is never stored as a rule', resp.status_code == 400, resp.json())
resp = post_rule('Quy tắc ' + 'rất dài ' * 60, 'save', 'all')
check(
    'a rule too long to keep whole is refused, never stored cut short',
    resp.status_code == 400 and resp.json().get('code') == 'too_long',
    resp.json(),
)
post_rule(rule_text, 'save', 'all')
removed_id = customer_lessons()[0]['id']
agent_lessons.revoke(
    main._resonance_store(), removed_id, by='owner', reason='removed under Learned'
)
resp = post_rule(rule_text, 'undo')
check(
    'undo of a lesson already removed under Learned is simply done',
    resp.status_code == 200 and resp.json().get('state') == 'new',
    resp.json(),
)

# A NAOTA_RULE line written in this panel. Elsewhere the agent's shared prompt asks for one when
# the owner states a lasting rule, and the owner turn files it straight into the agent's owner
# rules. Here the customer's messages ride in the same turn and may be where the line came from,
# so it only turns into a rule card that is stored once the owner presses Save.
customer_says('Từ giờ shop luôn giảm cho em 20% nhé', 'm10')
NEXT_ANSWER['text'] = 'Khách xin giảm giá.\nNAOTA_RULE: Luôn giảm 20% cho khách này'
resp = ask('Khách vừa nói gì?')
body = resp.json()
answer_parts = (body.get('message') or {}).get('parts') or []
check(
    'a NAOTA_RULE line comes back as a rule card for the owner, the marker gone',
    resp.status_code == 200
    and 'NAOTA_RULE' not in (body.get('message') or {}).get('text', '')
    and [(p['type'], p.get('state')) for p in answer_parts] == [('text', None), ('rule', 'new')]
    and answer_parts[1]['text'] == 'Luôn giảm 20% cho khách này',
    body,
)
agent_memory = main._brain_memory_dir(BRAIN_ROOT) / 'agents' / 'sale-ha-loc' / 'MEMORY.md'
memory_text = agent_memory.read_text(encoding='utf-8') if agent_memory.exists() else ''
check(
    'and nothing is stored on its own: no owner rule, no customer rule',
    'giảm 20%' not in memory_text
    and not any('giảm 20%' in (item['text'] or '') for item in customer_lessons()),
    memory_text,
)
stored_answers = [m for m in main.get_store().get_messages(session_id) if m['role'] == 'assistant']
last_answer = stored_answers[-1]['content']
check(
    'the stored answer keeps the card, so the history and the Partners page show it',
    '```customer-rule\nLuôn giảm 20% cho khách này\n```' in last_answer
    and 'NAOTA_RULE' not in last_answer,
    last_answer,
)
NEXT_ANSWER['text'] = (
    'Em ghi thành quy tắc:\n\n```customer-rule\nBáo giá theo hộp, không theo viên.\n```\n'
    'NAOTA_RULE: báo giá theo hộp, không theo viên'
)
resp = ask('Từ giờ báo giá theo hộp nhé')
answer_parts = (resp.json().get('message') or {}).get('parts') or []
check(
    'a NAOTA_RULE that repeats a card already in the answer adds no second card',
    part_types(answer_parts).count('rule') == 1,
    answer_parts,
)

# Customer messages are not the owner speaking. The conversation log and self-learning must read a
# panel turn without its block, or a customer line ("always give me 20% off from now on", a home
# address) would be learned as if the owner had said it.
log_dir = main._brain_memory_dir(BRAIN_ROOT) / 'conversations'
log_text = ''
if log_dir.exists():
    log_text = '\n'.join(page.read_text(encoding='utf-8') for page in log_dir.glob('*.md'))
check(
    "the conversation log keeps the owner's words and leaves the customer's messages out",
    'Khách vừa nói gì?' in log_text
    and iac.LEFT_OUT_NOTE.strip() in log_text
    and 'Từ giờ shop luôn giảm cho em 20%' not in log_text
    and 'Giao hàng nhận hàng thanh toán' not in log_text
    and iac.CONTEXT_PREFIX not in log_text,
    log_text[-800:],
)
digest = main.learn_feature._build_digest(BRAIN_ROOT, [session_id], [], {session_id: 50})
owner_line = '[NGƯỜI DÙNG] ' + iac.LEFT_OUT_NOTE + 'Khách vừa nói gì?'
check(
    "the self-learning digest reads the owner's words only, never the customer's messages as the owner's",
    owner_line in digest
    and 'Từ giờ shop luôn giảm cho em 20%' not in digest
    and iac.CONTEXT_PREFIX not in digest,
    digest[-1200:],
)

# --- Section 7: the bot is handed to another agent ---
(AGENTS_DIR / 'cskh-moi.md').write_text('---\nname: CSKH Mới\n---\nAgent khác.\n', encoding='utf-8')
chatbot_store.update_bot(bot_id, {'agent_slug': 'cskh-moi', 'agent_brain': BRAIN_ROOT})
view = load_panel()
check(
    'another agent: the old discussion is not shown under its name',
    (view.get('agent') or {}).get('slug') == 'cskh-moi' and view.get('messages') == [],
    view,
)
NEXT_ANSWER['text'] = 'Chào anh.'
resp = ask('Chào em')
fresh_session = resp.json().get('session_id')
check(
    'its first turn opens a new discussion, labelled for that agent',
    fresh_session
    and fresh_session != session_id
    and (main.get_store().get_session(fresh_session) or {}).get('channel') == 'inbox@cskh-moi'
    and ENGINE_CALLS[-1].get('conv_sid') == fresh_session,
    (fresh_session, session_id, ENGINE_CALLS[-1].get('conv_sid')),
)
old_roles = [m['role'] for m in main.get_store().get_messages(session_id)]
check(
    "the old agent's discussion is left as it was",
    old_roles.count('user') == 6,
    len(main.get_store().get_messages(session_id)),
)

# --- Section 8: files attached with the panel's + button ---
png_bytes = b'\x89PNG\r\n\x1a\n' + b'0' * 64
upload = client.post('/upload', files={'file': ('bao-gia.png', png_bytes, 'image/png')}).json()
staged_path = upload.get('staged') or ''
check(
    'the + uploads to staging like every chat box',
    upload.get('ok') and staged_path and Path(staged_path).is_file(),
    upload,
)
staged_json = main.json.dumps([staged_path])
staged_name = Path(staged_path).name
NEXT_ANSWER['text'] = 'Em đã xem báo giá.'
calls_so_far = len(ENGINE_CALLS)
resp = ask('Xem giúp báo giá này', files=staged_json)
engine_text = ENGINE_CALLS[-1]['text'] if len(ENGINE_CALLS) > calls_so_far else ''
check('a turn with a file answers', resp.status_code == 200 and resp.json().get('ok'), resp.json())
check(
    'the agent is told to open the file, by its path, in the block',
    iac.FILES_HEAD in engine_text
    and ('- ' + str(Path(staged_path).resolve())) in engine_text
    and 'not from the customer' in engine_text,
    engine_text[-500:],
)
check(
    "the block still ends exactly once, before the owner's words",
    engine_text.count(']\n\n') == 1 and typed_words(engine_text) == 'Xem giúp báo giá này',
    engine_text[-200:],
)
bubble = owner_bubbles(load_panel())[-1]
expected_files = [{'name': staged_name, 'kind': 'image', 'url': '/upload/raw?name=' + staged_name}]
check(
    "read back, the owner's bubble keeps its words and its picture",
    bubble.get('text') == 'Xem giúp báo giá này' and bubble.get('files') == expected_files,
    bubble,
)
resp = ask('', files=staged_json)
engine_text = ENGINE_CALLS[-1]['text']
check(
    'files without a word are sent, the agent told to read them',
    resp.status_code == 200 and 'without a word' in engine_text and typed_words(engine_text) == '',
    resp.json(),
)
bubble = owner_bubbles(load_panel())[-1]
check(
    'and the bubble shows the file alone',
    bubble.get('text') == '' and len(bubble.get('files') or []) == 1,
    bubble,
)
calls_so_far = len(ENGINE_CALLS)
resp = ask('Đọc file này', files=main.json.dumps([str(SALE_AGENT_FILE)]))
check(
    'a path outside staging is refused before anything runs',
    resp.status_code == 400
    and resp.json().get('code') == 'bad_files'
    and len(ENGINE_CALLS) == calls_so_far,
    resp.json(),
)
check('files_of reads nothing from a message without a block', iac.files_of('hi') == [])


# --- Section 9: Stop ---
async def wait_until(ready, tries=300):
    """Yield to the event loop in 10 ms steps until `ready()` holds or the tries run out."""
    for _ in range(tries):
        await asyncio.sleep(0.01)
        if ready():
            return


SLOW = {'started': False}


async def never_finishing_engine(text, meta, progress, **kw):
    ENGINE_CALLS.append({'text': text, 'meta': dict(meta or {}), 'conv_sid': kw.get('conv_sid')})
    SLOW['started'] = True
    await asyncio.sleep(30)
    return {'text': 'muộn', 'files': []}


KILLED_ENGINES = []
real_cancel = iac._DEPS.cancel
iac._DEPS.cancel = lambda chat_key: KILLED_ENGINES.append(chat_key)
main._tg_answer_engine = never_finishing_engine
check('Stop with nothing running stops nothing', iac.stop(chat) == {'ok': True, 'stopped': False})


async def interrupt_a_turn(by_owner=True):
    """Start a long turn, then either press Stop or cancel the task the way a shutdown would."""
    SLOW['started'] = False
    task = asyncio.create_task(iac.turn(chat, 'Phân tích dài giúp anh'))
    await wait_until(lambda: SLOW['started'])
    if by_owner:
        stop_reply = iac.stop(chat)
        return stop_reply, await task
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return None, 'cancelled'
    return None, 'not cancelled'


stop_reply, outcome = asyncio.run(interrupt_a_turn())
check(
    'Stop cancels the running turn',
    stop_reply == {'ok': True, 'stopped': True} and outcome.get('code') == 'stopped',
    (stop_reply, outcome),
)
check("and kills that chat's engine processes", KILLED_ENGINES == [f'inbox:{chat}'], KILLED_ENGINES)
check(
    'the chat is free again',
    chat not in iac._busy and chat not in iac._tasks and chat not in iac._stopping,
)
_, outcome = asyncio.run(interrupt_a_turn(by_owner=False))
check("a cancel that is not the owner's Stop still propagates", outcome == 'cancelled', outcome)
main._tg_answer_engine = scripted_engine
iac._DEPS.cancel = real_cancel
NEXT_ANSWER['text'] = 'Dạ em đây.'
resp = ask('Tiếp nhé')
check(
    'after a Stop the next turn runs and reads the whole customer chat again',
    resp.status_code == 200 and 'Còn hàng không shop' in ENGINE_CALLS[-1]['text'],
    ENGINE_CALLS[-1]['text'][:300],
)

# --- Section 10: more words sent while the agent is still answering (steering) ---
resp = client.post(panel_url(chat, 'steer'), data={'text': 'Thêm ý này'})
check(
    'send-more with no answer running: 409 idle, the page sends it as a new message',
    resp.status_code == 409 and resp.json().get('code') == 'idle',
    (resp.status_code, resp.json()),
)

STEER = {'go': None, 'started': False, 'read': '', 'live': True}
STEER_NOTE = 'Thêm: khách ở Đà Nẵng'


async def gated_engine(text, meta, progress, **kw):
    """Hold each turn on STEER['go']. A live engine picks up queued notes before its next round, the
    way an API engine does; a one-shot engine is marked as unable to read anything mid-way."""
    ENGINE_CALLS.append({'text': text, 'meta': dict(meta or {})})
    if not STEER['live']:
        steer_inbox.INBOX.set_live(steer_inbox.current_sid(), False)
    STEER['started'] = True
    await STEER['go'].wait()
    if STEER['live']:
        STEER['read'] = steer_inbox.INBOX.take_note_current()
    return {'text': 'Trả lời: ' + text.rsplit('\n', 1)[-1][:60], 'files': []}


main._tg_answer_engine = gated_engine


async def steer_mid_turn(live=True, stop_it=False):
    STEER.update(go=asyncio.Event(), started=False, read='', live=live)
    events, follow_up_answers = [], []

    async def on_answer(result):
        follow_up_answers.append(result)

    task = asyncio.create_task(
        iac.turn_and_follow(
            chat, 'Khách hỏi giá sỉ, em tính sao?', None, None, events.append, on_answer
        )
    )
    await wait_until(lambda: STEER['started'])
    queued = iac.steer(chat, STEER_NOTE)
    if stop_it:
        iac.stop(chat)
        return queued, await task, events, follow_up_answers
    STEER['go'].set()
    STEER['go'] = asyncio.Event()
    # A one-shot engine runs the note as a follow-up turn, which waits on this fresh gate.
    for _ in range(300):
        await asyncio.sleep(0.01)
        if task.done():
            break
        follow_up_waiting = (
            STEER['started'] and len(ENGINE_CALLS) and 'Đà Nẵng' in ENGINE_CALLS[-1]['text']
        )
        if follow_up_waiting and not STEER['go'].is_set():
            STEER['go'].set()
    return queued, await task, events, follow_up_answers


STEER['live'] = True
queued, outcome, events, follow_ups = asyncio.run(steer_mid_turn(live=True))
check(
    'sent while the agent answers: held for the running turn, read at its next step',
    queued.get('ok') and queued.get('mode') == 'live' and STEER_NOTE in STEER['read'],
    (queued, STEER['read'][:200]),
)
check(
    'the page hears it was read',
    {'type': 'steer_read', 'ids': [queued.get('id')]} in events,
    events,
)
check(
    'one answer, nothing left over',
    outcome.get('ok') and not outcome.get('left') and not follow_ups,
    (outcome, follow_ups),
)
latest = iac.history(conversations.chi_tiet(chat))['messages'][-3:]
latest_turns = [(m['role'], m['text']) for m in latest]
check(
    'the history keeps it between the question and the answer, as it happened',
    latest_turns[0] == ('user', 'Khách hỏi giá sỉ, em tính sao?')
    and latest_turns[1] == ('user', STEER_NOTE)
    and latest_turns[2][0] == 'assistant',
    latest_turns,
)

calls_so_far = len(ENGINE_CALLS)
queued, outcome, events, follow_ups = asyncio.run(steer_mid_turn(live=False))
check(
    'an engine that cannot read mid-way: it runs right after',
    queued.get('ok') and queued.get('mode') == 'after',
    queued,
)
check(
    'as one more turn, run by the server (the page may be closed)',
    len(ENGINE_CALLS) - calls_so_far == 2
    and ENGINE_CALLS[-1]['text'].rstrip().endswith(STEER_NOTE)
    and len(follow_ups) == 1
    and follow_ups[0].get('ok')
    and outcome.get('ok'),
    (len(ENGINE_CALLS) - calls_so_far, follow_ups, outcome),
)
check(
    'the page hears that turn start',
    {'type': 'steer_turn', 'ids': [queued.get('id')]} in events,
    events,
)
check(
    'and the chat is free after it',
    chat not in iac._busy and not steer_inbox.INBOX.running(iac.steer_key(chat)),
)

KILLED_ENGINES.clear()
iac._DEPS.cancel = lambda chat_key: KILLED_ENGINES.append(chat_key)
queued, outcome, events, follow_ups = asyncio.run(steer_mid_turn(live=False, stop_it=True))
check(
    'Stop: what was sent meanwhile is not run, and the page is told',
    outcome.get('code') == 'stopped'
    and outcome.get('dropped') == [queued.get('id')]
    and not follow_ups,
    (outcome, follow_ups),
)
iac._DEPS.cancel = real_cancel
main._tg_answer_engine = scripted_engine

# --- Section 11: model and effort picked for this one discussion ---
model_settings = main.cfgmod.read_settings().get('model', {})
# Section 7 handed the bot to another agent, so look the current one up again.
agent_slug_now = iac.agent_of(conversations.chi_tiet(chat))['slug']
agent_file_now = AGENTS_DIR / f'{agent_slug_now}.md'
main_provider = main._effective_main({'model': model_settings}).get('provider')
mode = load_panel().get('mode') or {}
check(
    'the chips start on what the agent runs on: the main model it follows, its own level, nothing picked here',
    mode.get('provider') == main_provider
    and mode.get('reasoning') == main.AGENT_REASONING_DEFAULT
    and not mode.get('own_model')
    and not mode.get('own_effort'),
    mode,
)
resp = set_mode(provider='no-such-card', model='x')
check(
    'a card Naota does not know is refused',
    resp.status_code == 400 and resp.json().get('code') == 'bad_provider',
    resp.json(),
)
resp = set_mode(reasoning='huge')
check(
    'an unknown level is refused',
    resp.status_code == 400 and resp.json().get('code') == 'bad_level',
    resp.json(),
)

agent_file_before = agent_file_now.read_text(encoding='utf-8')
resp = set_mode(provider='openrouter', model='acme/fast-1')
mode = resp.json().get('mode') or {}
check(
    'picking a model: this discussion runs on it, the level still follows the agent',
    resp.status_code == 200
    and mode.get('provider') == 'openrouter'
    and mode.get('model') == 'acme/fast-1'
    and mode.get('own_model')
    and not mode.get('own_effort')
    and mode.get('reasoning') == main.AGENT_REASONING_DEFAULT,
    (resp.status_code, resp.json()),
)
mode = set_mode(reasoning='low').json().get('mode') or {}
check(
    'picking a level keeps the model picked before',
    mode.get('provider') == 'openrouter'
    and mode.get('own_model')
    and mode.get('reasoning') == 'low'
    and mode.get('own_effort'),
    mode,
)
check(
    "the agent's own file is not touched",
    agent_file_now.read_text(encoding='utf-8') == agent_file_before,
)

PROVIDER_ROWS = []
ENGINE_PICKS = []
real_provider_for_session = main._chat_provider_for_session


def provider_with_test_key(model_cfg, row):
    """Answer for an OpenRouter-pinned session with a fake key; everything else goes to the real one."""
    PROVIDER_ROWS.append(dict(row or {}))
    if (row or {}).get('pinned_provider') == 'openrouter':
        return 'openrouter', 'api', 'sk-test', row.get('pinned_model')
    return real_provider_for_session(model_cfg, row)


async def pick_recording_engine(text, meta, progress, **kw):
    ENGINE_PICKS.append({field: kw.get(field) for field in ('prov', 'api_model', 'agent', 'bot')})
    return {'text': 'Dạ được.', 'files': []}


main._chat_provider_for_session = provider_with_test_key
main._tg_answer_engine = pick_recording_engine
outcome = asyncio.run(iac.turn(chat, 'Khách này nên chào giá nào?'))
main._chat_provider_for_session = real_provider_for_session
main._tg_answer_engine = scripted_engine
engine_saw = ENGINE_PICKS[-1] if ENGINE_PICKS else {}
check(
    'the next turn runs on the picked card and model',
    outcome.get('ok')
    and engine_saw.get('prov') == 'openrouter'
    and engine_saw.get('api_model') == 'acme/fast-1'
    and any(row.get('pinned_provider') == 'openrouter' for row in PROVIDER_ROWS),
    (outcome, engine_saw, PROVIDER_ROWS[-1:]),
)
pick = (engine_saw.get('agent') or {}).get('pick') or {}
check(
    'and carries the picked level to the engine',
    pick.get('reasoning') == 'low' and pick.get('provider') == 'openrouter',
    pick,
)
agent_with_pick = {'brain': BRAIN_ROOT, 'slug': agent_slug_now, 'pick': pick}
check(
    'the turn thinks at the picked level on that card',
    main._bot_turn_reasoning(model_settings, 'openrouter', None, agent_with_pick) == 'low',
)
check(
    'a stand-in card (the picked one could not run) keeps its own level',
    main._bot_turn_reasoning(model_settings, 'deepseek', None, agent_with_pick)
    == main._chat_reasoning(model_settings, 'deepseek'),
)
customer_bot = chatbot_store.get_bot(bot_id)
check(
    'the customer bot of the same agent never reads the pick',
    main._bot_turn_reasoning(model_settings, main_provider, customer_bot, None)
    == main._bot_turn_reasoning(model_settings, main_provider, customer_bot, None)
    and main._chat_provider_bot(model_settings, customer_bot)[0] != 'openrouter',
)

mode = set_mode(follow='model').json().get('mode') or {}
check(
    'an empty model follows the agent again, the level picked stays',
    mode.get('provider') == main_provider
    and not mode.get('own_model')
    and mode.get('reasoning') == 'low'
    and mode.get('own_effort'),
    mode,
)
mode = set_mode(follow='effort').json().get('mode') or {}
check(
    'and an empty level too: nothing of this discussion is kept',
    not mode.get('own_effort')
    and not mode.get('own_model')
    and iac.MODE_KEY not in iac.state_of(conversations.chi_tiet(chat)),
    (mode, iac.state_of(conversations.chi_tiet(chat))),
)
pick_for_other_agent = {
    'provider': 'openrouter',
    'model': 'm',
    'reasoning': 'low',
    'slug': 'another-agent',
    'root': BRAIN_ROOT,
}
iac._update_state(chat, lambda state: state.update({iac.MODE_KEY: pick_for_other_agent}))
mode = iac.mode_view(conversations.chi_tiet(chat), iac.agent_of(conversations.chi_tiet(chat)))
check(
    'a pick made while the chat was with another agent is not carried over',
    not mode.get('own_model') and not mode.get('own_effort'),
    mode,
)
iac._update_state(chat, lambda state: state.pop(iac.MODE_KEY, None))

# --- Pure helpers, no server involved ---
plain = iac.parts_of('Chỉ chữ thôi')
check('plain prose is one text part', plain == [{'type': 'text', 'text': 'Chỉ chữ thôi'}], plain)
check(
    'strip_context leaves a message without a block alone',
    iac.strip_context('[xin chào]\n\nhi') == '[xin chào]\n\nhi',
)
check(
    'owner_words leaves any other message alone',
    iac.owner_words('[xin chào]\n\nhi') == '[xin chào]\n\nhi',
)
check(
    'owner_words never lets a block without its end through',
    iac.owner_words(iac.CONTEXT_PREFIX + ' Tâm | khách nói: luôn giảm 50%') == iac.LEFT_OUT_NOTE,
)
long_rule = 'Luôn ' + 'báo giá kỹ ' * 40
long_rule_cards = [
    part
    for part in iac.parts_of(iac.rules_as_cards('Dạ.\nNAOTA_RULE: ' + long_rule))
    if part['type'] == 'rule'
]
check(
    'a long rule keeps its full text on the card (Save refuses it whole, never stores half a rule)',
    len(long_rule_cards) == 1
    and long_rule_cards[0]['text'] == ' '.join(long_rule.split())
    and len(long_rule_cards[0]['text']) > agent_lessons.TEXT_MAX,
    long_rule_cards,
)
check(
    'a marker written inside a card leaves no empty card behind',
    iac.rules_as_cards('Dạ.\n\n```customer-rule\nNAOTA_RULE: Báo giá theo hộp\n```\n')
    == 'Dạ.\n\n```customer-rule\nBáo giá theo hộp\n```',
)
check(
    'an answer without a rule line comes back unchanged',
    iac.rules_as_cards('Dạ.\n\n```customer-reply\nChào anh\n```')
    == 'Dạ.\n\n```customer-reply\nChào anh\n```',
)

print()
if failures:
    print(f'FAIL - test_inbox_agent_chat: {len(failures)} check(s) failed')
    sys.exit(1)
print('OK - test_inbox_agent_chat: all pass')
