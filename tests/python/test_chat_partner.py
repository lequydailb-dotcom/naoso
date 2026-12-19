"""From the inbox, the owner can give a single bot chat to a different partner.

    python tests/run.py chat_partner      (offline, fake engine)

On the Conversations page the "Bàn với Agent" panel has a Change button. The owner chooses another
partner from the bot's brain for this one chat; every other customer keeps talking to the bot's
own partner. Covered here:
  1. Storage: the choice is saved on the conversation together with the bot it was made for, and
     an empty choice gives the chat back.
  2. Live turns use the chosen partner: the bot record handed to the engine names it, and the
     bot's reply in the inbox shows its name. Other chats keep the bot's partner.
  3. A choice that cannot be honoured is silently ignored, never shown to a customer as an error:
     made for a different bot, a partner whose file was deleted, or a name escaping agents/.
  4. The panel shows both the chosen partner and the bot's own; its route only accepts partners
     from the bot's brain, and choosing the bot's own partner clears the choice.
  5. Wiring: inbox drafts and learning use the same choice, the doc tools receive it from the
     turn, the page has the button, and both dictionaries have the strings.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-chat-partner-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime as rt  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import inbox_agent_chat as iac  # noqa: E402
import chatbot_reply_policy  # noqa: E402

failures = []


def check(name, cond, detail=''):
    note = ''
    if detail and not cond:
        note = '  [' + str(detail)[:300] + ']'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


BRAIN = Path(tempfile.mkdtemp(prefix='naota-chat-partner-brain-'))
AGENTS_DIR = BRAIN / 'agents'
AGENT_FILES = {
    'lan': '---\nname: Lan\nrole: Chăm khách\n---\nTrả lời ngắn.\n',
    'minh': '---\nname: Minh Kỹ Thuật\nrole: Hỗ trợ kỹ thuật\n---\nGiải thích từng bước.\n',
}
AGENTS_DIR.mkdir()
for agent_slug, agent_text in AGENT_FILES.items():
    (AGENTS_DIR / f'{agent_slug}.md').write_text(agent_text, encoding='utf-8')


def agent_path(slug):
    return AGENTS_DIR / f'{slug}.md'


def read_agent(_brain, slug):
    """Minimal agent reader: front matter as a dict, then the body."""
    path = agent_path(slug)
    if not path.is_file():
        return {}, ''
    front, _, body = path.read_text(encoding='utf-8').partition('\n---\n')
    pairs = [row.split(': ', 1) for row in front.strip('-\n').splitlines() if ': ' in row]
    return dict(pairs), body.strip()


def agent_file(root, slug):
    return read_agent(root, slug) if agent_path(slug).is_file() else None


engine_bots = []


async def fake_engine(text, meta, progress, *, channel='', bot=None, **kw):
    engine_bots.append(dict(bot or {}))
    return {'text': 'Dạ em đây ạ.', 'files': []}


rt.wire(
    answer=fake_engine,
    brain_root=lambda _b: str(BRAIN),
    read_agent=read_agent,
    session_probe=lambda _key: ('sid', 0),
    session_undo=lambda _key, _keep: None,
)
iac.wire(
    iac.Deps(
        answer=None,
        brain_root=lambda _b: str(BRAIN),
        agent_file=agent_file,
        agent_key=lambda _root, _slug, _reg: '',
        lesson_store=lambda _create: None,
        sessions=lambda: None,
        turn_session=lambda _key, _agent: '',
    )
)

bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'agent_brain': str(BRAIN),
        'brain': str(BRAIN),
        'muc_quyen': 'suggest',
    }
)
check('(setup) a bot speaking as Lan', bool(bot_id) and not create_error, create_error)
bot_answer = rt._make_answer_fn(bot_id)


def telegram_meta(chat):
    return {
        'chat_id': chat,
        'chat_type': 'private',
        'user_id': chat,
        'user_name': 'Chị Hoa',
        'message_id': '',
        'account_id': '',
        'platform': 'telegram',
        '_kenh': 'telegram',
    }


def customer_says(chat, text):
    """Run one bot turn; return the reply and the bot record the engine received."""
    engine_bots.clear()
    reply = asyncio.run(bot_answer(text, telegram_meta(chat)))
    return reply, (engine_bots[-1] if engine_bots else {})


def speaking_slug(bot_record):
    return (bot_record.get('agent') or {}).get('slug')


def conversation_for(chat):
    for row in conversations.danh_sach(limit=50):
        if row.get('external_chat_id') == chat:
            return row
    return {}


def current_pick():
    return conversations.chat_partner(conversations.chi_tiet(conv_id))


def live_pick_slug():
    return rt.chat_partner_slug(chatbot_store.get_bot(bot_id), meta=telegram_meta('A'))


def last_bot_message():
    return [row for row in conversations.tin_nhan(conv_id) if row['sender_type'] == 'ai'][-1]


# --- 1-2. storage and the live turn
reply, engine_bot = customer_says('A', 'Máy em không lên nguồn')
conv_id = conversation_for('A').get('id') or 0
check(
    '(setup) the first turn made a conversation, answered by Lan',
    bool(conv_id) and speaking_slug(engine_bot) == 'lan',
    (conv_id, engine_bot.get('agent')),
)
check('no pick yet: the chat follows the bot', live_pick_slug() == '')

check('pick Minh for chat A', conversations.set_chat_partner(conv_id, 'minh', bot_id))
pick = current_pick()
check(
    'the pick is kept with the bot it was made under',
    pick.get('slug') == 'minh' and pick.get('bot_id') == bot_id,
    pick,
)

reply, engine_bot = customer_says('A', 'Em thử rồi vẫn không được')
speaking = engine_bot.get('agent') or {}
check(
    'the next turn speaks as Minh',
    speaking.get('slug') == 'minh' and speaking.get('brain') == str(BRAIN),
    engine_bot.get('agent'),
)
check(
    "...the bot's own partner is kept beside it",
    (engine_bot.get('_bot_agent') or {}).get('slug') == 'lan',
)
latest = last_bot_message()
check(
    "...and the reply in the inbox carries Minh's name",
    latest.get('sender_name') == 'Minh Kỹ Thuật',
    latest,
)

reply, engine_bot = customer_says('B', 'Shop còn hàng không?')
check(
    'another customer of the same bot stays with Lan',
    speaking_slug(engine_bot) == 'lan' and '_bot_agent' not in engine_bot,
    engine_bot.get('agent'),
)

check(
    'hand chat A back',
    conversations.set_chat_partner(conv_id, '', bot_id) and not current_pick(),
)
reply, engine_bot = customer_says('A', 'Cảm ơn em')
check(
    'handed back: Lan answers again',
    speaking_slug(engine_bot) == 'lan' and '_bot_agent' not in engine_bot,
)

# --- 3. choices that must be ignored
conversations.set_chat_partner(conv_id, 'minh', 'bot_other')
reply, engine_bot = customer_says('A', 'Alo')
check(
    'a pick made under another bot does not apply',
    speaking_slug(engine_bot) == 'lan',
    engine_bot.get('agent'),
)

conversations.set_chat_partner(conv_id, 'da-xoa', bot_id)
reply, engine_bot = customer_says('A', 'Alo')
check(
    "a picked partner whose file is gone: the bot's own partner answers",
    (reply or {}).get('text') and speaking_slug(engine_bot) == 'lan',
    (reply, engine_bot.get('agent')),
)

conversations.set_chat_partner(conv_id, '../../etc/passwd', bot_id)
bot_cfg = chatbot_store.get_bot(bot_id)
check(
    'a name that climbs out of the agents folder is never read',
    rt.apply_chat_partner(bot_cfg, telegram_meta('A')) is bot_cfg,
)
conversations.set_chat_partner(conv_id, '', bot_id)

twice = rt.with_partner(rt.with_partner(bot_cfg, 'minh'), 'lan')
check(
    'with_partner applies once (a second call keeps the first pick)',
    twice['agent']['slug'] == 'minh',
)

# --- 4. the panel and its route
panel = iac.agent_of(conversations.chi_tiet(conv_id))
check(
    "panel: the bot's own partner, not picked",
    panel.get('ok') and panel.get('slug') == 'lan' and panel.get('picked') is False,
    panel,
)
result = iac.set_partner(conv_id, 'minh')
shown = result.get('agent') or {}
check(
    'route: pick Minh',
    result.get('ok')
    and shown.get('slug') == 'minh'
    and shown.get('picked') is True
    and shown.get('bot_partner_name') == 'Lan',
    result,
)
check('...stored for the live bot', live_pick_slug() == 'minh')
result = iac.set_partner(conv_id, 'khong-co')
check(
    "route: a partner not in the bot's brain is refused, the pick stays",
    result.get('code') == 'no_agent' and live_pick_slug() == 'minh',
    result,
)
result = iac.set_partner(conv_id, '../lan')
check('route: a path-like name is refused', result.get('code') == 'no_agent', result)
result = iac.set_partner(conv_id, 'lan')
check(
    "route: picking the bot's own partner clears the pick",
    result.get('ok') and not current_pick() and (result.get('agent') or {}).get('picked') is False,
    result,
)
iac.set_partner(conv_id, 'minh')
result = iac.set_partner(conv_id, '')
check('route: empty hands the chat back', result.get('ok') and not current_pick(), result)
check(
    'route: unknown conversation',
    iac.set_partner(999999, 'minh').get('code') == 'not_found',
)

# --- 4b. what stays tied to the bot itself (review of 2026-12-04)
# The reply judge's role profile, its bootstrap cases and the "has documents" flag are saved once
# per bot and shared by all its chats, so a choice made in one group must never rebuild them from
# the chosen partner.
profile_jobs = []


async def record_profile_job(cfg, ask):
    profile_jobs.append(cfg)


async def schedule_profile_with_pick():
    rt._RP_CHECKED.pop(bot_id, None)
    rt._rp_schedule_profile(rt.with_partner(chatbot_store.get_bot(bot_id), 'minh'))
    await asyncio.sleep(0)


saved_hooks = (rt._rp_profile_job, chatbot_reply_policy.ask_fn)
rt._rp_profile_job = record_profile_job
chatbot_reply_policy.ask_fn = lambda: object()
asyncio.run(schedule_profile_with_pick())
rt._rp_profile_job, chatbot_reply_policy.ask_fn = saved_hooks
rt._RP_CHECKED.pop(bot_id, None)
profile_cfg = profile_jobs[-1] if profile_jobs else {}
check(
    "the bot-wide role profile is built from the bot's own partner, never a chat's pick",
    speaking_slug(profile_cfg) == 'lan'
    and '_bot_agent' not in profile_cfg
    and '_partner_name' not in profile_cfg,
    profile_cfg.get('agent'),
)

# Replies sent from the inbox ("Reply for me", or a draft the owner sends) were written as the
# chat's partner, so they carry that partner's name.
conversations.set_chat_partner(conv_id, 'minh', bot_id)
rt.manual_done(
    conversations.chi_tiet(conv_id), [], 'Dạ anh thử giữ nút nguồn 10 giây ạ.', telegram_meta('A')
)
latest = last_bot_message()
check(
    "a reply sent from the inbox carries the picked partner's name",
    latest.get('sender_name') == 'Minh Kỹ Thuật' and '10 giây' in (latest.get('text') or ''),
    latest,
)
conversations.set_chat_partner(conv_id, '', bot_id)


# --- 5. wiring in the sources
def source(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


runtime_src = source('server', 'chatbot_runtime.py')
check(
    'live turn and inbox drafts apply the pick right after the per-chat exception',
    runtime_src.count('cfg = apply_chat_partner(cfg, meta)') == 1
    and 'apply_chat_partner(chatbot_store.ap_ngoai_le(cfg, meta), meta)' in runtime_src,
)
check(
    "learning from the owner's reply goes to the chat's partner",
    'apply_chat_partner(cfg, conv=conv)' in runtime_src,
)
check(
    'the turn carries the partner for the doc tools',
    'turn["bot_partner"]' in source('server', 'main.py'),
)
check(
    "the doc tools list that partner's documents",
    "bound.get('bot_partner')" in source('server', 'chatbot_doc_tools.py'),
)
check(
    'the route exists',
    "@app.post('/conversations/{conv_id}/partner')" in source('server', 'inbox_agent_chat.py'),
)
panel_js = source('dashboard', 'inbox-agent-chat.js')
check(
    'panel: a Change button and a search list outside the redrawn head',
    'ag-swap' in panel_js
    and '<div class="ag-pick" hidden></div>' in panel_js
    and "'/partner'" in panel_js
    and 'picker.filterItems(others, query)' in panel_js,
)
check(
    'panel: the no-match line names what was typed',
    "tr('cb2.ag_none_q', { q: trimmed })" in panel_js,
)
PANEL_KEYS = (
    'ib.ag_sub_picked',
    'ib.ag_swap',
    'ib.ag_swap_aria',
    'ib.ag_pick_note',
    'ib.ag_pick_back',
    'ib.ag_pick_none',
    'ib.ag_pick_busy',
    'ib.ag_pick_fail',
    'ib.ag_pick_done',
    'ib.ag_pick_back_done',
)
for lang in ('vi', 'en'):
    words = json.loads(source('dashboard', 'i18n', f'{lang}.json'))
    check(f"i18n {lang}: the panel's words exist", all(words.get(key) for key in PANEL_KEYS))

check('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nPASS')
