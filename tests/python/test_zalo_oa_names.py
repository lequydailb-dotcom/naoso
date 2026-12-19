"""Zalo OA customer names: every OA chat in the inbox used to show a bare user id.

    python tests/run.py zalo_oa_names      (no network: Zalo is faked)

`_name_of` cached a failed `user/detail` call as an empty name until restart, logged nothing
about why, and chats saved that way never got a name later. Guarded, worst breakage first:

  1. `user/detail` refused (OA package, app permission): the name is taken from the OA's recent
     messages with that person (`/v2.0/oa/conversation`, `from_display_name`). A complete event
     passes that name to the bot as `user_name`.
  2. Both refused: the name stays empty, a single log line carries Zalo's codes, Zalo is not
     asked again on every message during the cool-down, and it is asked again afterwards.
  3. On start the bot names the customers already in the inbox without a name, plus their
     private chats; a name already stored (set by the owner) is never overwritten.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import types

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-oa-names-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import conversations  # noqa: E402
import zalo_oa_bot as zo  # noqa: E402

failures = []


def check(name, ok, detail=''):
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f'  [{detail}]'))
    if not ok:
        failures.append(name)


OA_ID = '579745863508352884'
CUSTOMER_ID = '2512523625412515'
ACCESS_TOKEN = 'a1_' + 'y' * 80
CREDENTIALS = zo.dump_credentials(
    {
        'app_id': '4321987654321098765',
        'app_secret': 'AbCdEfGhIjKlMnOpQrSt',
        'oa_secret': 's' * 20,
        'refresh_token': 'r0_' + 'x' * 120,
        'oa_id': OA_ID,
        'access_token': ACCESS_TOKEN,
        'expires_at': time.time() + 86400,
    }
)


def zalo_json(payload, status=200):
    return httpx.Response(status, json=payload)


class FakeZaloApi:
    """A scripted Zalo OA API.

    `detail` drives /user/detail: "name", "error" or "empty".
    `conversation` drives /oa/conversation: "name", "error" or "other" (someone else's chat).
    """

    def __init__(self, detail='error', conversation='name', names=None):
        self.detail = detail
        self.conversation = conversation
        self.names = names or {}
        self.calls = []

    def __call__(self, request):
        path = request.url.path
        params = json.loads(request.url.params.get('data') or '{}')
        user_id = str(params.get('user_id') or '')
        self.calls.append((path, user_id))
        if request.headers.get('access_token') != ACCESS_TOKEN:
            return zalo_json({'error': -216, 'message': 'Access token is invalid'})
        if path == '/v3.0/oa/user/detail':
            return self._user_detail(user_id)
        if path == '/v2.0/oa/conversation':
            return self._conversation(user_id)
        return zalo_json({'error': -1}, status=404)

    def _user_detail(self, user_id):
        if self.detail == 'error':
            return zalo_json({'error': -235, 'message': 'Oa type is not allowed'})
        name = self.names.get(user_id, 'Chị Lan') if self.detail == 'name' else ''
        return zalo_json({'error': 0, 'data': {'user_id': user_id, 'display_name': name}})

    def _conversation(self, user_id):
        if self.conversation == 'error':
            return zalo_json({'error': -224, 'message': 'package'})
        partner = user_id if self.conversation == 'name' else '999'
        oa_line = {
            'src': 0,
            'from_id': OA_ID,
            'from_display_name': 'Nước mắm Cô Ba',
            'to_id': partner,
            'to_display_name': '',
            'message': 'Dạ',
        }
        customer_line = {
            'src': 1,
            'from_id': partner,
            'from_display_name': self.names.get(user_id, 'Anh Tư'),
            'to_id': OA_ID,
            'message': 'Giá bao nhiêu',
        }
        return zalo_json({'error': 0, 'data': [oa_line, customer_line]})


def new_bot(account_id=''):
    return zo.ZaloOABot(CREDENTIALS, '', None, giau_trang_thai=True, account_id=account_id)


async def lookup_async(bot, api, user_id=CUSTOMER_ID):
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
        return await bot._name_of(client, user_id)


def lookup(bot, api):
    return asyncio.run(lookup_async(bot, api))


def capture_stderr(fn):
    """Run fn while collecting stderr; return (result, what it logged)."""
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        result = fn()
    return result, buffer.getvalue()


# ------------------------------------------------------------
# 1. Falling back to the OA's conversation
# ------------------------------------------------------------
check(
    'conversation_name reads the sender side',
    zo.conversation_name([{'from_id': CUSTOMER_ID, 'from_display_name': 'Chị Lan'}], CUSTOMER_ID)
    == 'Chị Lan',
)
check(
    'conversation_name reads the receiver side',
    zo.conversation_name(
        [{'from_id': OA_ID, 'to_id': CUSTOMER_ID, 'to_display_name': 'Chị Lan'}], CUSTOMER_ID
    )
    == 'Chị Lan',
)
check(
    "conversation_name never takes the OA's own name",
    zo.conversation_name(
        [{'from_id': OA_ID, 'from_display_name': 'Nước mắm Cô Ba', 'to_id': CUSTOMER_ID}],
        CUSTOMER_ID,
    )
    == '',
)
check(
    'conversation_name copes with junk',
    zo.conversation_name({'x': 1}, CUSTOMER_ID) == ''
    and zo.conversation_name([None, 'a'], CUSTOMER_ID) == '',
)

bot = new_bot()
api = FakeZaloApi(detail='name')
check('user/detail supplies the name', lookup(bot, api) == 'Chị Lan', api.calls)
check('a found name is cached', lookup(bot, api) == 'Chị Lan' and len(api.calls) == 1, api.calls)

api = FakeZaloApi(detail='error', conversation='name')
check(
    'user/detail refused: the name comes from the conversation',
    lookup(new_bot(), api) == 'Anh Tư',
    api.calls,
)

api = FakeZaloApi(detail='empty', conversation='name')
check(
    'user/detail with no name: also from the conversation',
    lookup(new_bot(), api) == 'Anh Tư',
    api.calls,
)

# A complete event: the name ends up in the bot's turn.
captured = {}


async def capture_answer(text, meta, progress):
    captured['meta'] = meta
    return ''


async def deliver_one_event():
    event_bot = zo.ZaloOABot(CREDENTIALS, '', capture_answer, giau_trang_thai=True)
    event_bot._client = httpx.AsyncClient(
        transport=httpx.MockTransport(FakeZaloApi(detail='error', conversation='name'))
    )
    await event_bot._on_event(
        {
            'event_name': 'user_send_text',
            'sender': {'id': CUSTOMER_ID},
            'recipient': {'id': OA_ID},
            'timestamp': '1700000000000',
            'message': {'msg_id': 'n1', 'text': 'Còn hàng không'},
        }
    )
    for _ in range(50):
        if 'meta' in captured:
            break
        await asyncio.sleep(0.02)
    await event_bot._client.aclose()


asyncio.run(deliver_one_event())
check(
    'a complete event passes the fallback name to the turn',
    (captured.get('meta') or {}).get('user_name') == 'Anh Tư',
    captured,
)

# ------------------------------------------------------------
# 2. Both refused: logged, cooled down, retried later
# ------------------------------------------------------------
bot = new_bot()
api = FakeZaloApi(detail='error', conversation='error')
name, log = capture_stderr(lambda: lookup(bot, api))
check('both refused: the name is empty', name == '', name)
check("the log carries Zalo's codes", '-235' in log and '-224' in log and CUSTOMER_ID in log, log)
check('the log never contains the token', ACCESS_TOKEN not in log, log)
calls_so_far = len(api.calls)
name, _ = capture_stderr(lambda: lookup(bot, api))
check('no new call during the cool-down', name == '' and len(api.calls) == calls_so_far, api.calls)
bot._name_retry[CUSTOMER_ID] = time.time() - 1
api.detail = 'name'
check('asked again once the cool-down ends, and found', lookup(bot, api) == 'Chị Lan', api.calls)
check('a found name clears the cool-down', CUSTOMER_ID not in bot._name_retry)

# ------------------------------------------------------------
# 3. Names for customers the inbox only knows by id
# ------------------------------------------------------------
OA_ACCOUNT = 'acc-oa-1'


def customer_message(user_id, name=''):
    conversations.ghi_su_kien(
        {
            'channel': 'zalo_oa',
            'account_id': OA_ACCOUNT,
            'account_name': 'OA',
            'bot_id': 'b1',
            'external_chat_id': user_id,
            'chat_type': 'private',
            'sender_type': 'customer',
            'sender_id': user_id,
            'sender_name': name,
            'text': 'chào shop',
        }
    )


customer_message('1001')
customer_message('1002')
customer_message('1003', 'Tên chủ đặt')
nameless = conversations.nameless_customers('zalo_oa', OA_ACCOUNT)
check('nameless_customers lists only the unnamed', sorted(nameless) == ['1001', '1002'], nameless)
check(
    'nameless_customers stays within its account',
    conversations.nameless_customers('zalo_oa', 'other') == [],
)

backfill_bot = new_bot(OA_ACCOUNT)
backfill_api = FakeZaloApi(
    detail='name', names={'1001': 'Chị Mai', '1002': 'Anh Hùng', '1003': 'Tên Zalo'}
)


async def run_backfill():
    async with httpx.AsyncClient(transport=httpx.MockTransport(backfill_api)) as client:
        return await backfill_bot.backfill_names(client)


named_count, _ = capture_stderr(lambda: asyncio.run(run_backfill()))
check('backfill names every unnamed customer', named_count == 2, named_count)
titles = {
    row['external_chat_id']: row.get('title')
    for row in conversations.danh_sach(channel='zalo_oa', limit=50)
}
check(
    'the inbox shows the new names',
    titles.get('1001') == 'Chị Mai' and titles.get('1002') == 'Anh Hùng',
    titles,
)
check('a stored name is never overwritten', titles.get('1003') == 'Tên chủ đặt', titles.get('1003'))
check(
    'the owner-named customer is never looked up',
    ('/v3.0/oa/user/detail', '1003') not in backfill_api.calls,
    backfill_api.calls,
)
check('nobody is left unnamed', conversations.nameless_customers('zalo_oa', OA_ACCOUNT) == [])
check(
    'set_customer_name refuses a blank name',
    conversations.set_customer_name('zalo_oa', OA_ACCOUNT, '1001', '  ') is False,
)
check('backfill without an account id does nothing', asyncio.run(new_bot('').backfill_names()) == 0)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
