"""A chat that the Page or the OA started is titled with the customer's name, not a raw id.

    python tests/run.py inbox_bare_id_names      (no network)

Where it came from: a Messenger shop (Tấn Minh Travel) saw inbox rows such as
29081869774809275 "Bạn: Làng nghỉ dưỡng...". The Page had written first (auto reply, greeting
or an ad message) before the customer said anything, and the echo path never asked who the
customer was. Zalo OA had the same gap. What this file holds in place:

  1. An echo from the Page or OA brings the customer's name (`customer_name`), and the runtime
     stores it as the chat title.
  2. `nameless_customers` also returns chats with no title and no named customer, but never a
     comment thread.
  3. `set_customer_name` titles such a chat by its id and never overwrites an owner's name.
  4. The Messenger bot fills in those names once when it starts.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bare-id-')

import conversations  # noqa: E402
import chatbot_runtime  # noqa: E402
import messenger_bot  # noqa: E402
import zalo_oa_bot  # noqa: E402
from pathlib import Path  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  [{str(detail)[:300]}]'
    print(line)
    if not passed:
        failures.append(label)


PAGE_ID = '1234567890123'
CUSTOMER_PSID = '29081869774809275'
OA_ID = '579745863508352884'
OA_USER_ID = '2512523625412515'
FIRST_BARE_CHAT = '28423743810632959'
SECOND_BARE_CHAT = '40214229228224642'
PAGE_CONFIG = {'page_id': PAGE_ID, 'access_token': 'EAA' + 'x' * 60, 'app_secret': 'a' * 32}


def make_page_bot(**extra):
    return messenger_bot.MessengerBot(
        dict(PAGE_CONFIG), '', None, giau_trang_thai=True, account_id='acc-page', **extra
    )


def page_echo(recipient, message_id, text):
    return {
        'sender': {'id': PAGE_ID},
        'recipient': {'id': recipient},
        'message': {'mid': message_id, 'is_echo': True, 'text': text},
    }


def inbox_by_chat():
    rows = conversations.danh_sach(channel='messenger', limit=50)
    return {row['external_chat_id']: row for row in rows}


def name_lookup(names):
    """A stand-in for the bot's `_name_of` that answers from a fixed table."""

    async def lookup(client, user_id, instagram=False):
        return names.get(user_id, '')

    return lookup


def recorder(events):
    async def collect(kind, payload):
        events.append((kind, payload))

    return collect


# 1. Echoes bring the customer's name along.
page_events = []
page_bot = make_page_bot(event_fn=recorder(page_events))
page_bot._name_of = name_lookup({CUSTOMER_PSID: 'Hoài Phạm'})
asyncio.run(page_bot._on_staff(page_echo(CUSTOMER_PSID, 'e1', 'Làng nghỉ dưỡng mang hơi thở...')))
check(
    "Messenger: an echo of the Page's own message names the customer",
    len(page_events) == 1 and page_events[0][1].get('customer_name') == 'Hoài Phạm',
    page_events,
)

oa_events = []
oa_bot = zalo_oa_bot.ZaloOABot(
    '{"oa_id": "%s"}' % OA_ID,
    '',
    None,
    giau_trang_thai=True,
    account_id='acc-oa',
    event_fn=recorder(oa_events),
)


async def oa_lookup(client, user_id):
    return {OA_USER_ID: 'Chị Lan'}.get(user_id, '')


oa_bot._name_of = oa_lookup
oa_bot._client = object()
oa_echo = {
    'event_name': 'oa_send_text',
    'oa_id': OA_ID,
    'sender': {'id': OA_ID},
    'recipient': {'id': OA_USER_ID},
    'message': {'msg_id': 'o1', 'text': 'Dạ chào chị'},
}
asyncio.run(oa_bot._on_staff(oa_echo))
check(
    "Zalo OA: an echo of the OA's own message names the customer",
    len(oa_events) == 1 and oa_events[0][1].get('customer_name') == 'Chị Lan',
    oa_events,
)


async def lookup_fails(client, user_id, instagram=False):
    raise RuntimeError('graph down')


failing_bot = make_page_bot(event_fn=recorder(page_events))
failing_bot._name_of = lookup_fails
page_events.clear()
asyncio.run(failing_bot._on_staff(page_echo('111', 'e9', 'Xin chào')))
check(
    'the message still goes through when the name lookup breaks',
    len(page_events) == 1 and page_events[0][1].get('customer_name') == '',
    page_events,
)

# 1b. The runtime turns that name into the chat title.
PAGE_BOT_RECORD = {
    'id': 'bot_m',
    'name': 'Page bot',
    'brain': 'b',
    'channel': 'messenger',
    'accounts': [{'id': 'acc-page', 'channel': 'messenger'}],
}
chatbot_runtime.chatbot_store.get_bot = lambda bot_id: (
    dict(PAGE_BOT_RECORD) if bot_id == 'bot_m' else None
)


def record_page_message(chat_id, message_id, text, **extra):
    message = {
        'chat_id': chat_id,
        'account_id': 'acc-page',
        'message_id': message_id,
        'text': text,
        'platform': 'messenger',
        **extra,
    }
    asyncio.run(chatbot_runtime.record_staff_message('bot_m', message))


record_page_message(CUSTOMER_PSID, 'e1', 'Làng nghỉ dưỡng...', customer_name='Hoài Phạm')
titles = {chat: row.get('title') for chat, row in inbox_by_chat().items()}
check(
    "the inbox titles a Page-started chat with the customer's name",
    titles.get(CUSTOMER_PSID) == 'Hoài Phạm',
    titles,
)

# 2 and 3. Chats that only have an id are found and then named.
for chat_id in (FIRST_BARE_CHAT, SECOND_BARE_CHAT):
    record_page_message(chat_id, 'x' + chat_id, 'Green Pine Resort...')
conversations.ghi_su_kien(
    {
        'channel': 'messenger',
        'account_id': 'acc-page',
        'bot_id': 'bot_m',
        'external_chat_id': 'c:123_456',
        'chat_type': 'private',
        'sender_type': 'customer',
        'sender_id': '999',
        'sender_name': '',
        'text': 'comment',
    }
)
nameless = conversations.nameless_customers('messenger', 'acc-page')
check(
    'Page-started chats with only an id are listed, no customer row required',
    FIRST_BARE_CHAT in nameless and SECOND_BARE_CHAT in nameless and CUSTOMER_PSID not in nameless,
    nameless,
)
check('comment threads stay off that list', 'c:123_456' not in nameless, nameless)
named = conversations.set_customer_name('messenger', 'acc-page', FIRST_BARE_CHAT, 'Điệp Phan')
check('set_customer_name titles a chat found by its id', named is True)
check('the new title shows in the inbox', inbox_by_chat()[FIRST_BARE_CHAT]['title'] == 'Điệp Phan')
renamed = conversations.set_customer_name('messenger', 'acc-page', CUSTOMER_PSID, 'Khác')
check(
    'an existing name is left alone',
    renamed is False and inbox_by_chat()[CUSTOMER_PSID]['title'] == 'Hoài Phạm',
)

# 4. The Messenger bot names what is left when it starts.
starting_bot = make_page_bot()
starting_bot.account_id = 'acc-page'  # start_bot sets this once the bot object exists
starting_bot._name_of = name_lookup({SECOND_BARE_CHAT: 'Nguyễn T. Thu Phương', '999': 'Ai đó'})
messenger_bot.BACKFILL_PAUSE_S = 0
filled = asyncio.run(starting_bot.backfill_names(client=object()))
second_title = inbox_by_chat()[SECOND_BARE_CHAT]['title']
check(
    'the start-up pass names the last id-only chat',
    filled >= 1 and second_title == 'Nguyễn T. Thu Phương',
    (filled, second_title),
)
bot_source = (Path(SERVER) / 'messenger_bot.py').read_text(encoding='utf-8')
check(
    'a running Messenger bot launches the name pass',
    'asyncio.create_task(self._safe_backfill())' in bot_source,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    raise SystemExit(1)
print('all ok')
