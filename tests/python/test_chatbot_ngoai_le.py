"""Per-chat exceptions on a bot (`ngoai_le`).

    python tests/run.py chatbot_ngoai_le      (no network; TestClient)

The owner of a personal Zalo nick runs ONE bot that answers about 90 parents at "Read only", and
wants that same bot to help his mother edit her Word and Excel files in her own chat. Raising the
whole bot would give those tools to every stranger who writes to the nick. An exception names one
private chat and gives just that chat its own level and wait time. Covered:

  1. Parsing. Empty means none (old records keep working); a broken list is refused on save and
     never half applied.
  2. The risk gate. An exception that RAISES a chat to "Can write" or "Full power" needs its own
     confirmation (`xac_nhan_ngoai_le`), both in the store and on the route (which replies with
     can_force so the form can ask). The bot-level flag `xac_nhan_rui_ro` never counts for an
     exception. Saving the same list again, or lowering, does not ask.
  3. The turn. `ap_ngoai_le` changes the level only for that private chat ON THE ACCOUNT the
     exception names, and only on a copy; a group with the same id, the same id on another
     account and every other chat keep the bot's level. A raised chat counts as a chosen person
     and its prompt says so; a lowered one gains nothing.
  4. End to end (review of #653): the live turn through `_make_answer_fn` and the inbox "Reply for
     me" / "Suggest a reply" (`manual_answer`) both hand `_deps["answer"]` the excepted level for
     that chat and the bot's level for everyone else.
  5. The known-chats list tags each private chat with its account, so the form offers a pick
     instead of a typed id.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile

STATE_DIR = tempfile.mkdtemp(prefix='naota-ngoaile-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(name, cond, more=''):
    shown = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


if STATE_DIR not in str(chatbot_store.STORE_PATH):
    print(f'FAIL store is not in the temp folder: {chatbot_store.STORE_PATH}. STOP.')
    sys.exit(1)

ZALO_ACC = 'zalo-acc-1'
TG_ACC = 'tg-acc-1'
MOTHER = {
    'account_id': ZALO_ACC,
    'chat_id': 'u_me',
    'ten': 'Mẹ',
    'muc_quyen': 'full',
    'cho_giay': 10,
}
MOTHER_JSON = json.dumps([MOTHER])
parse = chatbot_store.parse_ngoai_le

# --- 1. parsing
for empty in (None, '', []):
    check(f'empty value {empty!r} = no exception', parse(empty) == ([], ''))
parsed, problem = parse(MOTHER_JSON)
check('JSON text from the form', not problem and parsed == [MOTHER], (parsed, problem))
parsed, problem = parse(
    [
        {
            'account_id': f' {ZALO_ACC} ',
            'chat_id': ' u_me ',
            'ten': '  Mẹ   yêu ',
            'muc_quyen': 'AUTO',
            'cho_giay': '',
        }
    ]
)
check(
    'trimmed ids, collapsed label, level lower-cased, empty wait = channel default',
    parsed
    == [
        {
            'account_id': ZALO_ACC,
            'chat_id': 'u_me',
            'ten': 'Mẹ yêu',
            'muc_quyen': 'auto',
            'cho_giay': None,
        }
    ],
    (parsed, problem),
)
parsed, problem = parse([MOTHER, dict(MOTHER, account_id=TG_ACC)])
check(
    'the same chat id on two different accounts is two exceptions',
    parsed is not None and len(parsed) == 2,
    (parsed, problem),
)


def entry(**fields):
    return {'account_id': ZALO_ACC, 'chat_id': 'u_me', 'muc_quyen': 'auto', **fields}


REJECTED = (
    (['u_me'], 'not an object'),
    ([entry(chat_id='')], 'no id'),
    ([{'chat_id': 'u_me', 'muc_quyen': 'auto'}], 'no channel account (a raw typed id)'),
    ([entry(account_id='acc 1')], 'account with a space'),
    ([entry(chat_id='u me')], 'id with a space'),
    ([entry(muc_quyen='admin')], 'unknown level'),
    ([entry(cho_giay=61)], 'wait over 60 s'),
    ([entry(cho_giay='abc')], 'wait not a number'),
    ([MOTHER, dict(MOTHER, ten='Mẹ 2')], 'same chat on the same account twice'),
    ([entry(chat_id=f'u{n}', muc_quyen='suggest') for n in range(21)], 'more than 20'),
    ('{không phải json', 'broken JSON'),
    ({'chat_id': 'u_me'}, 'not a list'),
)
for value, why in REJECTED:
    parsed, problem = parse(value)
    check(f'rejected: {why}', parsed is None and problem, (parsed, problem))

# --- 2. the store's risk gate: the exception has its own flag
reader_bot, problem = chatbot_store.create_bot(
    {
        'name': 'Trợ lý Zalo',
        'agent_slug': 'tro-ly',
        'brain': 'brain',
        'audience': 'chon',
        'people': 'u_ph1',
    }
)
check('(setup) a read-only bot that answers chosen people', reader_bot and not problem, problem)


def exceptions_of(bot):
    return chatbot_store.get_bot(bot)['ngoai_le']


def save(bot, **patch):
    return chatbot_store.update_bot(bot, patch)


check('old records read as no exception', exceptions_of(reader_bot) == [])
saved, problem = save(reader_bot, ngoai_le=MOTHER_JSON)
check(
    'raising one chat to Full power WITHOUT confirmation is refused', not saved and problem, problem
)
check('and nothing was saved', exceptions_of(reader_bot) == [])
saved, problem = save(reader_bot, ngoai_le=MOTHER_JSON, xac_nhan_rui_ro=True)
check(
    'CANARY: the BOT-level confirmation does not acknowledge an exception',
    not saved and problem and exceptions_of(reader_bot) == [],
    problem,
)
check("the refusal names the exception's own flag", 'xac_nhan_ngoai_le' in str(problem), problem)
saved, problem = save(
    reader_bot,
    ngoai_le=json.dumps([{'chat_id': 'u_me', 'account_id': ZALO_ACC}]),
    xac_nhan_ngoai_le=True,
)
check('a broken list is refused even with the confirmation', not saved and problem, problem)
saved, problem = save(reader_bot, ngoai_le=MOTHER_JSON, xac_nhan_ngoai_le=True)
check(
    "with the exception's confirmation it is saved",
    saved and exceptions_of(reader_bot) == [MOTHER],
    problem,
)
check('the bot itself stays Read only', chatbot_store.get_bot(reader_bot)['muc_quyen'] == 'suggest')
saved, problem = save(reader_bot, ngoai_le=MOTHER_JSON, name='Trợ lý Zalo MTM')
check('saving the edit form again with the same exception does not ask again', saved, problem)
saved, problem = save(reader_bot, ngoai_le=json.dumps([MOTHER, dict(MOTHER, account_id=TG_ACC)]))
check('the same chat id raised on ANOTHER account asks again', not saved, problem)
saved, problem = save(reader_bot, ngoai_le=json.dumps([dict(MOTHER, muc_quyen='auto')]))
check(
    'lowering never asks',
    saved and exceptions_of(reader_bot)[0]['muc_quyen'] == 'auto',
    problem,
)
saved, problem = save(reader_bot, ngoai_le=MOTHER_JSON)
check('raising it back from Can write to Full power asks again', not saved, problem)
saved, problem = save(
    reader_bot,
    ngoai_le=json.dumps([{'account_id': ZALO_ACC, 'chat_id': 'u_x', 'muc_quyen': 'read_docs'}]),
)
check('an exception to a level without risk needs no confirmation', saved, problem)
second_bot, problem = chatbot_store.create_bot(
    {
        'name': 'Bot hai',
        'agent_slug': 'tro-ly',
        'brain': 'brain',
        'ngoai_le': MOTHER_JSON,
        'xac_nhan_rui_ro': True,
    }
)
check(
    'create: a raising exception with only the bot-level confirmation is refused',
    not second_bot and problem,
    problem,
)

# --- 3. the route replies with can_force so the form can ask
client = TestClient(main.app)
update_url = f'/chatbots/{reader_bot}/update'
reply = client.post(update_url, data={'ngoai_le': MOTHER_JSON})
body = reply.json()
check(
    'route: 400 with can_force, the level, its risk lines and the flag to resend',
    reply.status_code == 400
    and body.get('can_force')
    and body.get('muc_quyen') == 'full'
    and body.get('canh_bao')
    and body.get('co') == 'xac_nhan_ngoai_le',
    body,
)
reply = client.post(update_url, data={'ngoai_le': MOTHER_JSON, 'xac_nhan_rui_ro': '1'})
check(
    'CANARY route: the bot-level flag (what the form sends on every save) does not raise a chat',
    reply.status_code == 400
    and reply.json().get('can_force')
    and exceptions_of(reader_bot)[0]['chat_id'] == 'u_x',
    reply.text,
)
reply = client.post(update_url, data={'ngoai_le': MOTHER_JSON, 'xac_nhan_ngoai_le': '1'})
check(
    'route: confirmed with its own flag, saved',
    reply.status_code == 200 and exceptions_of(reader_bot) == [MOTHER],
    reply.text,
)
reply = client.post(update_url, data={'ngoai_le': '[1]'})
check(
    'route: a broken list is a plain 400 with the reason',
    reply.status_code == 400 and not reply.json().get('can_force'),
    reply.text,
)
reply = client.post(
    '/chatbots',
    data={
        'name': 'Bot ba',
        'agent_slug': 'tro-ly',
        'brain': 'brain',
        'ngoai_le': MOTHER_JSON,
        'xac_nhan_rui_ro': '1',
    },
)
check(
    'route create: asks too, even with the bot-level flag',
    reply.status_code == 400 and reply.json().get('can_force'),
    reply.text,
)

# --- 4. the turn
apply = chatbot_store.ap_ngoai_le
base_silence = chatbot_runtime._ly_do_im_co_ban
reader_cfg = chatbot_store.get_bot(reader_bot)
mother_chat = {'chat_id': 'u_me', 'chat_type': 'private', 'account_id': ZALO_ACC}
mother_cfg = apply(reader_cfg, mother_chat)
check(
    'her private chat runs at Full power',
    mother_cfg['muc_quyen'] == 'full' and mother_cfg['_ngoai_le']['ten'] == 'Mẹ',
)
check(
    'on a COPY: the bot record is untouched',
    reader_cfg['muc_quyen'] == 'suggest' and '_ngoai_le' not in reader_cfg,
)
check(
    "applying twice keeps the bot's own level",
    apply(mother_cfg, mother_chat) is mother_cfg and mother_cfg['_muc_bot'] == 'suggest',
)
UNCHANGED = (
    ("another private chat keeps the bot's level", dict(mother_chat, chat_id='u_ph1')),
    ('a GROUP with the same id is never an exception', dict(mother_chat, chat_type='group')),
    (
        "CANARY: the same id on ANOTHER account (e.g. the bot's Telegram) is never an exception",
        dict(mother_chat, account_id=TG_ACC),
    ),
    ('a turn with no account is never an exception', {'chat_id': 'u_me', 'chat_type': 'private'}),
    ('no meta, no exception', None),
)
for label, meta in UNCHANGED:
    check(label, apply(reader_cfg, meta) is reader_cfg)
check(
    "the raised chat counts as a chosen person (audience 'chon')",
    base_silence(reader_cfg, mother_chat) == '',
)
check(
    'a stranger is still not chosen',
    base_silence(reader_cfg, dict(mother_chat, chat_id='u_la')) == 'nguoi_chua_chon',
)


def read_agent(_brain, _slug):
    return {'name': 'Lan', 'role': 'Trợ lý'}, 'Trả lời ngắn.'


chatbot_runtime.wire(
    answer=lambda *_a, **_k: None, brain_root=lambda _b: STATE_DIR, read_agent=read_agent
)
mother_prompt = chatbot_runtime.build_bot_prompt(mother_cfg)
check(
    'her prompt states the level given to this chat',
    'QUYỀN CỦA CUỘC CHAT NÀY' in mother_prompt
    and 'Toàn quyền' in mother_prompt
    and '"Mẹ"' in mother_prompt,
    mother_prompt[-300:],
)
check(
    'other prompts say nothing about it',
    'QUYỀN CỦA CUỘC CHAT NÀY' not in chatbot_runtime.build_bot_prompt(reader_cfg),
)

# A LOWERED chat: a Full bot whose owner distrusts one chat and drops it to Read only.
full_bot, problem = chatbot_store.create_bot(
    {
        'name': 'Bot full',
        'agent_slug': 'tro-ly',
        'brain': 'brain',
        'muc_quyen': 'full',
        'xac_nhan_rui_ro': True,
        'audience': 'chon',
        'people': 'u_ph1',
        'ngoai_le': json.dumps(
            [
                {
                    'account_id': ZALO_ACC,
                    'chat_id': 'u_nghi',
                    'ten': 'Khách lạ',
                    'muc_quyen': 'suggest',
                }
            ]
        ),
    }
)
check(
    '(setup) a Full bot with one chat lowered to Read only, no exception confirmation needed',
    full_bot and not problem,
    problem,
)
full_cfg = chatbot_store.get_bot(full_bot)
doubtful_chat = {'chat_id': 'u_nghi', 'chat_type': 'private', 'account_id': ZALO_ACC}
lowered_cfg = apply(full_cfg, doubtful_chat)
check('the lowered chat runs at Read only', lowered_cfg['muc_quyen'] == 'suggest')
check(
    "CANARY: a lowered chat is NOT told 'this is not a stranger'",
    'QUYỀN CỦA CUỘC CHAT NÀY' not in chatbot_runtime.build_bot_prompt(lowered_cfg),
)
check(
    'CANARY: lowering a chat never makes it a chosen person',
    base_silence(full_cfg, doubtful_chat) == 'nguoi_chua_chon',
)

# --- 5. end to end: the live turn and the inbox both hand the engine the right level
engine_calls = []


async def recording_engine(text, meta, progress, *, channel='', bot=None, **_kw):
    engine_calls.append(
        {
            'chat': (meta or {}).get('chat_id'),
            'acc': (meta or {}).get('account_id'),
            'muc': (bot or {}).get('muc_quyen'),
            'prompt': chatbot_runtime.build_bot_prompt(bot),
        }
    )
    return {'text': 'Dạ', 'files': []}


chatbot_runtime.wire(
    answer=recording_engine, brain_root=lambda _b: STATE_DIR, read_agent=read_agent
)
for bot in (reader_bot, full_bot):
    saved, problem = save(bot, audience='nhom')
    check(
        '(setup) the bot answers every private chat, so every test turn reaches the engine',
        saved,
        problem,
    )


def private_meta(chat, account, message_id):
    return {
        'chat_id': chat,
        'chat_type': 'private',
        'account_id': account,
        'user_id': chat,
        'user_name': chat,
        'message_id': message_id,
        'platform': 'zalo_personal',
    }


async def live_turns():
    reader_answer = chatbot_runtime._make_answer_fn(reader_bot)
    for chat, account in (('u_me', ZALO_ACC), ('u_ph1', ZALO_ACC), ('u_me', TG_ACC)):
        await reader_answer('Con ơi', private_meta(chat, account, f'm-{chat}-{account}'))
    full_answer = chatbot_runtime._make_answer_fn(full_bot)
    for chat in ('u_ph1', 'u_nghi'):
        await full_answer('Cho hỏi', private_meta(chat, ZALO_ACC, f'm-f-{chat}'))


asyncio.run(live_turns())
reached = {(call['chat'], call['acc'], call['muc']) for call in engine_calls}
check(
    'live turn: her chat reaches the engine at Full power',
    ('u_me', ZALO_ACC, 'full') in reached,
    engine_calls,
)
check(
    'live turn: a parent on the same bot reaches it at Read only',
    ('u_ph1', ZALO_ACC, 'suggest') in reached,
    engine_calls,
)
check(
    'CANARY live turn: her id on another account reaches it at Read only',
    ('u_me', TG_ACC, 'suggest') in reached,
    engine_calls,
)
check(
    'live turn: the Full bot answers a parent at Full power',
    ('u_ph1', ZALO_ACC, 'full') in reached,
    engine_calls,
)
check(
    'CANARY live turn: the chat the owner lowered reaches the engine at Read only',
    ('u_nghi', ZALO_ACC, 'suggest') in reached and ('u_nghi', ZALO_ACC, 'full') not in reached,
    engine_calls,
)
check('live turn: five turns, none silenced', len(engine_calls) == 5, engine_calls)


async def inbox_turns():
    engine_calls.clear()
    doubtful_conv = {
        'id': 9001,
        'bot_id': full_bot,
        'channel_account_id': f'telegram:{ZALO_ACC}',
        'external_chat_id': 'u_nghi',
        'chat_type': 'private',
        'channel': 'telegram',
        'title': '',
    }
    waiting = [
        {
            'sender_type': 'customer',
            'text': 'Chuyển khoản giúp tôi',
            'sender_id': 'u_nghi',
            'external_message_id': 'x1',
            'created_at': 1,
        }
    ]
    return (
        await chatbot_runtime.manual_answer(doubtful_conv, waiting),
        await chatbot_runtime.manual_answer(doubtful_conv, waiting, draft=True),
        await chatbot_runtime.manual_answer(
            dict(doubtful_conv, id=9002, bot_id=reader_bot, external_chat_id='u_me'), waiting
        ),
        await chatbot_runtime.manual_answer(
            dict(doubtful_conv, id=9003, bot_id=reader_bot, external_chat_id='u_ph1'), waiting
        ),
    )


inbox_results = asyncio.run(inbox_turns())
check(
    '(setup) the inbox turns ran', all(result.get('ok') for result in inbox_results), inbox_results
)
levels = [call['muc'] for call in engine_calls]
check(
    "CANARY inbox 'Reply for me': the chat the owner lowered runs at Read only, not at the Full bot level",
    levels[:1] == ['suggest'],
    engine_calls,
)
check("CANARY inbox 'Suggest a reply': same", levels[1:2] == ['suggest'], engine_calls)
check(
    'inbox: a raised chat keeps its raised level there too', levels[2:3] == ['full'], engine_calls
)
check("inbox: every other chat runs at the bot's level", levels[3:4] == ['suggest'], engine_calls)

# --- 6. the known-chats list tags each private chat with its account
import chatbot_cuoc_chat  # noqa: E402
import conversations  # noqa: E402


def fake_account_chats(kenh, aid, q, n, **kwargs):
    if aid != ZALO_ACC:
        return []
    return [
        {
            'external_chat_id': 'u_me',
            'chat_type': 'private',
            'customer_name': 'Mẹ',
            'last_message_at': 5,
        }
    ]


real_account_chats = conversations.cuoc_chat_cua_tai_khoan
conversations.cuoc_chat_cua_tai_khoan = fake_account_chats
try:
    known = chatbot_cuoc_chat.danh_sach(
        [{'id': ZALO_ACC, 'channel': 'zalo_personal'}, {'id': TG_ACC, 'channel': 'telegram'}]
    )
finally:
    conversations.cuoc_chat_cua_tai_khoan = real_account_chats
check(
    'a known private chat carries the account it lives on, for the exception picker',
    [(row['id'], row['tk']) for row in known] == [('u_me', ZALO_ACC)],
    known,
)

# --- 7. Zalo Bot: a message that lacks its chat type is not trusted to be private
import zalo_bot  # noqa: E402

check(
    'Zalo Bot: missing type, chat id = sender id -> private',
    zalo_bot._chat_type(None, '123', '123') == 'private',
)
check(
    'CANARY Zalo Bot: missing type, chat id != sender id -> group, so a group id never matches an exception',
    zalo_bot._chat_type(None, 'g-999', '123') == 'group',
)
check(
    'Zalo Bot: an explicit PRIVATE stays private',
    zalo_bot._chat_type('PRIVATE', 'g-999', '123') == 'private',
)


class BareZaloBot:
    """Only what ZaloBot._build_meta reads from self."""

    bot_username = ''

    def _co_nhac_ten(self, _message):
        return False


typeless_meta = zalo_bot.ZaloBot._build_meta(
    BareZaloBot(), {'chat': {'id': 'g-999'}, 'from': {'id': '123'}, 'message_id': 'z1'}
)
check(
    'Zalo Bot: the meta of a typeless group message is a group',
    typeless_meta['chat_type'] == 'group',
    typeless_meta,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
