"""A dedicated bot: "who the bot answers" (`audience` plus `people`).

    python tests/run.py bot_doi_tuong      (no network, a fake MCP)

The request: choose whom a bot answers. Every chat on the channel; anyone writing privately but
only the chosen groups; or only the chosen people and groups. Before this, private chats always
answered everyone and groups had a single box to paste ids into. See
form-bot-va-doi-tuong-tra-loi.

What this file guards:

  1. THE MODEL. `nhom` (the default) is the behaviour so far, so old records do not change. Any
     error falls on the SILENT side: a broken value reads as `chon` (the narrowest), and setting
     an unknown value keeps the previous one.
  2. THE GATE. The table of 3 audiences x (private chat, group) matches the design, and
     `reply_when` still decides "when to speak" in a group.
  3. SILENT BUT NOT GONE. A person or group not chosen gets total silence from the bot, yet shows
     up on the waiting list with its kind (person or group) so the owner can press Cho phép.
  4. PICKING FROM THE INBOX. The list of known chats feeds the picker; nobody has to paste ids.
"""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import contextlib
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-doituong-')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import chatbot_cuoc_chat  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


CHOSEN_GROUP, STRANGE_GROUP = '5550001', '5550009'
CHOSEN_PERSON, STRANGER = '5550002', '5550003'
ACCOUNT_ONE = {'id': 'dt-1', 'label': 'Naota An', 'connector_id': 'zalo'}
# One bot per account, so the end-to-end bot gets an account of its own.
ACCOUNT_TWO = {'id': 'dt-2', 'label': 'Nick hai', 'connector_id': 'zalo'}
zalo_personal_channel._ket_noi = lambda: [dict(ACCOUNT_ONE), dict(ACCOUNT_TWO)]


def audience_of(bot_id):
    return chatbot_store.get_bot(bot_id)['audience']


# ---- 1. the data model ----
check('AUDIENCE has exactly three values', chatbot_store.AUDIENCE == ('all', 'nhom', 'chon'))
first_bot, error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'account_ids': ['dt-1'],
        'groups': CHOSEN_GROUP,
    }
)
check(
    'a bot created without an audience gets `nhom` (the behaviour so far)',
    not error and audience_of(first_bot) == 'nhom',
    error,
)
check('`people` defaults to an empty list', chatbot_store.get_bot(first_bot)['people'] == [])
check(
    'CANARY: an OLD record with no `audience` key reads as `nhom`, behaviour unchanged',
    chatbot_store._public({'id': 'x', 'groups': []}).get('audience') == 'nhom',
)
check(
    'CANARY fail-closed: a record whose `audience` is broken reads as `chon` (the narrowest)',
    chatbot_store._public({'id': 'x', 'audience': 'tuy-y'}).get('audience') == 'chon',
)

narrow_bot, error = chatbot_store.create_bot(
    {
        'name': 'Hai',
        'agent_slug': 'hai',
        'brain': 'b',
        'audience': 'chon',
        'people': f'{CHOSEN_PERSON}\n{STRANGER}\nlinh tinh {CHOSEN_PERSON}',
    }
)
check('created with audience=chon and people as a multi-line string', not error, error)
narrow_record = chatbot_store.get_bot(narrow_bot)
check(
    'people are stored right, stray words and duplicates dropped',
    narrow_record['audience'] == 'chon' and narrow_record['people'] == [CHOSEN_PERSON, STRANGER],
    narrow_record['people'],
)

chatbot_store.update_bot(narrow_bot, {'audience': 'khong-ro'})
check(
    'an unknown audience KEEPS the previous value (no fall back to the default)',
    audience_of(narrow_bot) == 'chon',
)
saved, error = chatbot_store.update_bot(narrow_bot, {'audience': 'all'})
check(
    'widening to `all` without confirming is refused',
    not saved and error == chatbot_store.LOI_CHUA_XAC_NHAN_DOI_TUONG,
    (saved, error),
)
check('and the bot stays on `chon`', audience_of(narrow_bot) == 'chon')
saved, error = chatbot_store.update_bot(narrow_bot, {'audience': 'all', 'xac_nhan_rui_ro': True})
check(
    'with the confirmation, widening to `all` works',
    saved and audience_of(narrow_bot) == 'all',
    error,
)
saved, error = chatbot_store.update_bot(narrow_bot, {'audience': 'chon'})
check(
    'NARROWING to `chon` asks for no confirmation (no fence while the owner puts out a fire)',
    saved,
    error,
)
saved, error = chatbot_store.update_bot(narrow_bot, {'people': f'{STRANGER}'})
check(
    'editing the list of people',
    saved and chatbot_store.get_bot(narrow_bot)['people'] == [STRANGER],
)
refused_bot, error = chatbot_store.create_bot(
    {'name': 'Ba', 'agent_slug': 'ba', 'brain': 'b', 'audience': 'all'}
)
check(
    'creating straight at `all` without confirming is refused too (the fence is in the STORE)',
    refused_bot is None and error == chatbot_store.LOI_CHUA_XAC_NHAN_DOI_TUONG,
    (refused_bot, error),
)
confirmed_bot, error = chatbot_store.create_bot(
    {'name': 'Bốn', 'agent_slug': 'bon', 'brain': 'b', 'audience': 'all', 'xac_nhan_rui_ro': True}
)
check('creating at `all` with the confirmation works', bool(confirmed_bot) and not error, error)
check(
    '`can_xac_nhan` still answers for the permission level as before',
    chatbot_store.can_xac_nhan('full', False)
    and not chatbot_store.can_xac_nhan('suggest', False)
    and not chatbot_store.can_xac_nhan('full', True),
)

# ---- 2. the gate: 3 audiences x (private, group), reply_when keeps its meaning ----
gate_config = {'groups': [CHOSEN_GROUP], 'people': [CHOSEN_PERSON], 'reply_when': 'mention'}


def private(chat_id):
    return {'chat_type': 'private', 'chat_id': chat_id}


def group(chat_id, tagged=False):
    return {'chat_type': 'group', 'chat_id': chat_id, 'mentioned': tagged}


silence_reason = chatbot_runtime._ly_do_im
by_group = dict(gate_config, audience='nhom')
by_choice = dict(gate_config, audience='chon')
everyone = dict(gate_config, audience='all')
GATE_CASES = (
    (
        'nhom: any private chat is answered',
        silence_reason(by_group, private(STRANGER)) == ''
        and silence_reason(by_group, private(CHOSEN_PERSON)) == '',
    ),
    (
        'nhom: a chosen group with a tag is answered',
        silence_reason(by_group, group(CHOSEN_GROUP, True)) == '',
    ),
    (
        'nhom: a strange group stays silent (not switched on)',
        silence_reason(by_group, group(STRANGE_GROUP, True)) == 'nhom_chua_bat',
    ),
    ('chon: a chosen person is answered', silence_reason(by_choice, private(CHOSEN_PERSON)) == ''),
    (
        'chon: a stranger gets silence, with its own code for the waiting list',
        silence_reason(by_choice, private(STRANGER)) == 'nguoi_chua_chon',
    ),
    (
        'chon: a chosen group with a tag is answered',
        silence_reason(by_choice, group(CHOSEN_GROUP, True)) == '',
    ),
    (
        'chon: a strange group stays silent (not switched on)',
        silence_reason(by_choice, group(STRANGE_GROUP, True)) == 'nhom_chua_bat',
    ),
    ('all: any private chat is answered', silence_reason(everyone, private(STRANGER)) == ''),
    (
        'all: a strange group with a tag is answered (no group list needed)',
        silence_reason(everyone, group(STRANGE_GROUP, True)) == '',
    ),
    (
        'all: a strange group where nobody tags still follows reply_when=mention (silent)',
        silence_reason(everyone, group(STRANGE_GROUP, False)) == 'khong_goi_ten',
    ),
    (
        'all with reply_when=auto: passed on for the judge to decide',
        silence_reason(dict(everyone, reply_when='auto'), group(STRANGE_GROUP, False)) == '',
    ),
    (
        'all with reply_when=always: every message is answered',
        silence_reason(dict(everyone, reply_when='always'), group(STRANGE_GROUP, False)) == '',
    ),
    (
        'CANARY: an old record (no audience) behaves like `nhom`',
        silence_reason(gate_config, private(STRANGER)) == ''
        and silence_reason(gate_config, group(STRANGE_GROUP, True)) == 'nhom_chua_bat',
    ),
    (
        'CANARY fail-closed: a broken audience behaves like `chon`',
        silence_reason(dict(gate_config, audience='tuy-y'), private(STRANGER)) == 'nguoi_chua_chon',
    ),
)
for label, passed in GATE_CASES:
    check(label, passed)

# ---- 3. silent but not gone: the waiting list holds people too, with their kind ----
picky_bot, _ = chatbot_store.create_bot(
    {
        'name': 'Chon',
        'agent_slug': 'chon',
        'brain': 'b',
        'account_ids': ['dt-2'],
        'audience': 'chon',
        'people': CHOSEN_PERSON,
        'groups': CHOSEN_GROUP,
    }
)


def waiting(bot_id):
    return chatbot_runtime.nhom_cho(bot_id)


precheck = chatbot_runtime._make_precheck_fn(picky_bot)
verdict = precheck(
    'Xin chào', dict(chat_type='private', chat_id=STRANGER, user_name='Người Lạ', user_id=STRANGER)
)
check(
    'a person not chosen: the precheck stays silent (no canned sentence at all)',
    verdict == {},
    verdict,
)
check(
    'yet the person appears on the waiting list, with kind `private` and their name',
    any(
        entry['chat_id'] == STRANGER
        and entry.get('loai') == 'private'
        and entry.get('ten') == 'Người Lạ'
        for entry in waiting(picky_bot)
    ),
    waiting(picky_bot),
)
check(
    'a chosen person is not blocked',
    precheck('Chào', dict(chat_type='private', chat_id=CHOSEN_PERSON)) is None,
)
chatbot_runtime.bo_nhom_cho(picky_bot, STRANGER)
check(
    'allowing or dismissing takes it off the waiting list',
    not any(entry['chat_id'] == STRANGER for entry in waiting(picky_bot)),
)

on_event = chatbot_runtime._make_event_fn(picky_bot)
NEW_GROUP_EVENT = {'chat_id': STRANGE_GROUP, 'chat_title': 'Nhóm lạ'}
asyncio.run(on_event('thay_nhom', NEW_GROUP_EVENT))
check(
    'a new group seen under `chon` appears on the waiting list with kind `group`',
    any(
        entry['chat_id'] == STRANGE_GROUP and entry.get('loai') == 'group'
        for entry in waiting(picky_bot)
    ),
)
chatbot_store.update_bot(picky_bot, {'audience': 'all', 'xac_nhan_rui_ro': True})
chatbot_runtime.bo_nhom_cho(picky_bot)
asyncio.run(on_event('thay_nhom', NEW_GROUP_EVENT))
check(
    'under `all` every group is already allowed, so NOTHING waits for approval',
    not any(entry['chat_id'] == STRANGE_GROUP for entry in waiting(picky_bot)),
)

# ---- 4. picking from the inbox ----
started = time.time()
KNOWN_CHATS = [
    (CHOSEN_PERSON, 'private', '', 'Học viên A'),
    (STRANGER, 'private', '', 'Học viên B'),
    (CHOSEN_GROUP, 'group', 'Lớp NAOTA', 'Học viên A'),
    (STRANGE_GROUP, 'group', '', 'Học viên C'),
]
for number, (chat, kind, title, sender) in enumerate(KNOWN_CHATS):
    conversations.ghi_su_kien(
        {
            'channel': 'zalo_personal',
            'account_id': 'dt-2',
            'account_name': 'Nick hai',
            'external_chat_id': chat,
            'chat_type': kind,
            'chat_title': title,
            'sender_type': 'customer',
            'sender_id': sender + chat,
            'sender_name': sender,
            'message_type': 'text',
            'text': f'tin {number}',
            'external_message_id': f'm{number}',
            'created_at': started - 100 + number,
        }
    )
chatbot_store.update_bot(
    picky_bot, {'audience': 'chon', 'people': CHOSEN_PERSON, 'groups': CHOSEN_GROUP}
)
picky = chatbot_store.get_bot(picky_bot)
accounts = picky.get('accounts') or []
listed = chatbot_cuoc_chat.danh_sach(accounts, '', 50, waiting(picky_bot), picky)
by_id = {row['id']: row for row in listed}
check(
    'every known chat of the account is listed, groups and people alike',
    set(by_id) >= {CHOSEN_PERSON, STRANGER, CHOSEN_GROUP, STRANGE_GROUP},
    list(by_id),
)
check(
    "each has a kind and a display name (a person: the customer's name; a group: its title)",
    by_id[CHOSEN_GROUP]['loai'] == 'group'
    and by_id[CHOSEN_GROUP]['ten'] == 'Lớp NAOTA'
    and by_id[CHOSEN_PERSON]['loai'] == 'private'
    and by_id[CHOSEN_PERSON]['ten'] == 'Học viên A',
    (by_id[CHOSEN_GROUP], by_id[CHOSEN_PERSON]),
)
check(
    "a group with no known title shows a fallback name and does NOT borrow a sender's name",
    by_id[STRANGE_GROUP]['ten'].startswith('Nhóm')
    and 'Học viên C' not in by_id[STRANGE_GROUP]['ten'],
    by_id[STRANGE_GROUP],
)
check(
    "the `da_chon` flag matches the bot's lists (people and groups)",
    by_id[CHOSEN_PERSON]['da_chon']
    and by_id[CHOSEN_GROUP]['da_chon']
    and not by_id[STRANGER]['da_chon']
    and not by_id[STRANGE_GROUP]['da_chon'],
)
searched = chatbot_cuoc_chat.danh_sach(accounts, 'Lớp', 50, [], picky)
check(
    'the search box filters by name',
    [row['id'] for row in searched] == [CHOSEN_GROUP],
    [row['id'] for row in searched],
)
# Owner, 18/11/2026: a ticked group the list did not hold (a search, or past the page) showed up
# as a bare id.
names = chatbot_cuoc_chat.ten_da_chon(
    accounts, [CHOSEN_PERSON, CHOSEN_GROUP, STRANGE_GROUP, 'khong-co-trong-hop-thu']
)
check(
    '`ten_da_chon` gives the real names of the ticked chats, even ones the search hid',
    names.get(CHOSEN_PERSON) == 'Học viên A' and names.get(CHOSEN_GROUP) == 'Lớp NAOTA',
    names,
)
check(
    "a group with no known title still gets the 'Nhóm …' fallback, never a bare id or a sender's name",
    names.get(STRANGE_GROUP, '').startswith('Nhóm')
    and names.get(STRANGE_GROUP) != STRANGE_GROUP
    and 'Học viên C' not in names.get(STRANGE_GROUP, ''),
    names,
)
check(
    'an id the inbox has never seen gets no name (the form keeps the id as before)',
    'khong-co-trong-hop-thu' not in names,
    names,
)
one_row_page = chatbot_cuoc_chat.danh_sach(accounts, '', 1, [], picky)
page_by_id = {row['id']: row for row in one_row_page}
check(
    'chosen rows are never cut off by the page limit, and carry their real names',
    page_by_id.get(CHOSEN_PERSON, {}).get('ten') == 'Học viên A'
    and page_by_id.get(CHOSEN_GROUP, {}).get('ten') == 'Lớp NAOTA',
    one_row_page,
)
private_rows = chatbot_cuoc_chat.danh_sach(
    picky['accounts'],
    limit=1,
    cho=[{'chat_id': STRANGE_GROUP, 'loai': 'group'}],
    bot=picky,
    chat_type='private',
)
check(
    'group chats and approvals cannot take up the private chat limit',
    {row['id'] for row in private_rows} == {CHOSEN_PERSON, STRANGER},
    private_rows,
)
group_rows = chatbot_cuoc_chat.danh_sach(picky['accounts'], q='Lớp', bot=picky, chat_type='group')
check(
    'group search still matches group names',
    [row['id'] for row in group_rows] == [CHOSEN_GROUP],
    group_rows,
)
chatbot_runtime._ghi_nhom_cho(
    picky_bot, {'chat_id': STRANGE_GROUP, 'chat_type': 'group', 'chat_title': 'Nhóm lạ'}, 'hi'
)
with_waiting = chatbot_cuoc_chat.danh_sach(accounts, '', 50, waiting(picky_bot), picky)
check(
    'a chat waiting for approval is marked `cho`',
    {row['id']: row for row in with_waiting}[STRANGE_GROUP]['cho'],
)
check(
    'and sorted first (the owner has to see those first)',
    with_waiting[0]['id'] == STRANGE_GROUP,
    [row['id'] for row in with_waiting],
)

# ---- 5. the routes ----
main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'the create and edit routes accept audience and people',
    'audience: str = Form(' in main_source and 'people: str = Form(' in main_source,
)
check(
    'there is a route to allow or remove ONE person and a route that lists chats',
    '"/chatbots/{bot_id}/people"' in main_source and '"/chatbots/chats"' in main_source,
)
check(
    "the chat-list route is registered BEFORE the {bot_id} routes (or 'chats' would be read as a bot id)",
    main_source.index('"/chatbots/chats"') < main_source.index('"/chatbots/{bot_id}/log"'),
)

# ---- 6. end to end on personal Zalo (fake MCP): outsiders get silence, listed people an answer ----
sent_messages, inbox, model_turns = [], [], []


async def fake_zalo(conn, tool, args):
    if tool == 'zalo_send_message':
        sent_messages.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {
            'threads': [
                {'threadId': CHOSEN_GROUP, 'name': 'Lớp NAOTA', 'threadType': 'group'},
                {'threadId': STRANGE_GROUP, 'name': 'Nhóm lạ', 'threadType': 'group'},
                {'threadId': CHOSEN_PERSON, 'name': 'Học viên A', 'threadType': 'dm'},
                {'threadId': STRANGER, 'name': 'Học viên B', 'threadType': 'dm'},
            ]
        }
    if tool == 'zalo_get_messages':
        delivered = list(inbox)
        inbox.clear()
        return {'messages': delivered, 'cursor': 0, 'hasMore': False}
    return {}


async def friendly_engine(text, meta, progress, *, channel='', bot=None):
    model_turns.append(text)
    return {'text': 'Dạ em đây ạ', 'files': []}


zalo_personal_channel._goi = fake_zalo
# Deliver every message at once: this file guards other fences; the quiet wait has its own test in
# test_zalo_cho_khach_nhan_xong.py.
zalo_personal_channel.CHO_KHACH_IM = 0
zalo_personal_channel.THU_LAI_TEN_GIAY = 0
chatbot_runtime.wire(
    answer=friendly_engine,
    brain_root=lambda brain: tempfile.mkdtemp(prefix='brain-dt-'),
    read_agent=lambda brain, slug: ({'name': 'Lan', 'role': 'Trợ lý'}, 'Trả lời ngắn.'),
)
chatbot_store.delete_bot(first_bot)  # frees account dt-1 for the end-to-end bot


def zalo_message(chat, sender, text, message_id, thread_type, **extra):
    message = {
        'threadId': chat,
        'from': sender,
        'senderName': 'Ai đó',
        'type': 'text',
        'text': text,
        'id': message_id,
        'ts': int(time.time()),
        'threadType': thread_type,
    }
    message.update(extra)
    return message


WAIT_LIMIT = (
    30.0  # seconds; a ceiling for a slow machine, never a wait: each loop stops on its condition
)


async def turns_done(limit: float = WAIT_LIMIT):
    """Waits, at most `limit` seconds, until every bot turn the last read started has finished
    (`zalo_personal_channel._VIEC` is empty).

    The channel starts one background task per delivered message, inside the very call that reads
    it, so an empty set means the bot has decided and, when it answers, has sent. A step expecting
    silence can then be checked for real, and no reply is left to land in the next step's list."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while zalo_personal_channel._VIEC and loop.time() < deadline:
        await asyncio.sleep(0.02)


async def wait_sent(sent: list, n: int, limit: float = WAIT_LIMIT):
    """Waits, at most `limit` seconds, until the fake Zalo holds `n` sent messages, then allows a
    beat for a stray duplicate.

    A fixed 0.3 s used to fail: the first bot turn after start also loads the plugins (about 0.3 s,
    now on a worker thread), so the reply came after the check and landed in the next step. A 3 s
    limit on that single step still failed under heavy CPU load (60 busy processes on 4 cores),
    while the later steps kept the fixed 0.3 s. So every step now waits for its turns to finish
    (`turns_done`), and a step expecting a reply waits here as well."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while len(sent) < n and loop.time() < deadline:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)


async def end_to_end():
    e2e_bot, error = chatbot_store.create_bot(
        {
            'name': 'E2E',
            'agent_slug': 'e2e',
            'brain': 'b',
            'account_ids': ['dt-1'],
            'audience': 'chon',
            'people': CHOSEN_PERSON,
            'groups': CHOSEN_GROUP,
            'reply_when': 'mention',
        }
    )
    assert e2e_bot, error
    started_ok, error = chatbot_runtime.start_bot(e2e_bot)
    assert started_ok, error

    async def read_once(replies=0):
        """One read of the account, then a wait for the turns it started. `replies` is how many
        messages the step expects the bot to send; 0 means silence is expected, and keeps the fixed
        0.3 s after the turns finish."""
        await zalo_personal_channel.doc_mot_lan(dict(ACCOUNT_ONE))
        await turns_done()
        if replies:
            await wait_sent(sent_messages, replies)
        else:
            await asyncio.sleep(0.3)

    inbox.append(zalo_message(STRANGER, STRANGER, 'Xin chào, cho hỏi chút', 'e1', 0))
    await read_once()
    check(
        'audience=chon: someone OUTSIDE the list writes privately, the bot is silent and spends no model turn',
        not sent_messages and not model_turns,
        (sent_messages, model_turns),
    )
    check(
        'but that person appears on the waiting list (kind private, with a name)',
        any(
            entry['chat_id'] == STRANGER and entry['loai'] == 'private'
            for entry in waiting(e2e_bot)
        ),
        waiting(e2e_bot),
    )

    inbox.append(zalo_message(CHOSEN_PERSON, CHOSEN_PERSON, 'Em chào anh', 'e2', 0))
    await read_once(1)
    check(
        'someone ON the list writes privately and gets an answer, in that private chat',
        len(sent_messages) == 1
        and sent_messages[0]['threadId'] == CHOSEN_PERSON
        and sent_messages[0]['threadType'] == 0,
        sent_messages,
    )

    sent_messages.clear()
    chatbot_store.update_bot(e2e_bot, {'people': [CHOSEN_PERSON, STRANGER]})
    chatbot_runtime.bo_nhom_cho(e2e_bot, STRANGER)
    inbox.append(zalo_message(STRANGER, STRANGER, 'Anh ơi cho em hỏi', 'e3', 0))
    await read_once(1)
    check(
        'once that person is allowed (list edited), the next message is answered AT ONCE, no restart',
        len(sent_messages) == 1 and sent_messages[0]['threadId'] == STRANGER,
        sent_messages,
    )

    sent_messages.clear()
    model_turns.clear()
    inbox.append(zalo_message(STRANGE_GROUP, '7770001', '@Naota An cho hỏi', 'e4', 1))
    await read_once()
    check(
        'audience=chon: a strange group stays silent even with a tag (not allowed yet)',
        not sent_messages and not model_turns,
        (sent_messages, model_turns),
    )

    saved, error = chatbot_store.update_bot(e2e_bot, {'audience': 'all', 'xac_nhan_rui_ro': True})
    assert saved, error
    chatbot_runtime.bo_nhom_cho(e2e_bot)
    inbox.append(zalo_message(STRANGE_GROUP, '7770001', '@Naota An hỏi cái này', 'e5', 1))
    await read_once(1)
    check(
        'audience=all: an UNLISTED group with a tag is answered (type=1, into that group)',
        len(sent_messages) == 1
        and sent_messages[0]['threadId'] == STRANGE_GROUP
        and sent_messages[0]['threadType'] == 1,
        sent_messages,
    )

    sent_messages.clear()
    inbox.append(zalo_message(STRANGE_GROUP, '7770001', 'cả nhà ăn cơm chưa', 'e6', 1))
    await read_once()
    check(
        'audience=all still follows reply_when: a group where nobody tags gets silence',
        not sent_messages,
        sent_messages,
    )
    chatbot_runtime.stop_bot(e2e_bot)


asyncio.run(end_to_end())

print()
if failed:
    print(f'{len(failed)} FAIL')
    sys.exit(1)
print('ALL PASS')
