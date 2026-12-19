"""Messenger sender names: a failed name lookup must not leave a customer shown as a bare id.

    python tests/run.py messenger_names      (offline: Graph is faked)

What is checked, worst breakage first:

  1. When the User Profile API refuses (a Meta error) or returns no name, the name is taken from
     the participants of the Page's conversation with that person, read with the Page token and
     appsecret_proof. A complete turn passes that name to the bot as `user_name`.
  2. When both lookups fail the name stays empty, one log line carries Meta's error code and
     message (never the token), Graph is left alone during the cool-down and asked again after.
  3. Found names are cached; Instagram never uses the Messenger-only conversations route.
  4. A later message without a name never erases a stored name or conversation title.
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import asyncio
import contextlib
import io
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-messenger-names-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import messenger_bot  # noqa: E402

failures = []


def check(label, passed, detail=''):
    print(f'{"ok   " if passed else "FAIL "}{label}{"" if passed else f"  [{detail}]"}')
    if not passed:
        failures.append(label)


PAGE_ID = '1234567890123'
APP_SECRET = 'b' * 32
PAGE_TOKEN = 'EAA' + 'n' * 60
CUSTOMER = '24000000000555'
PROOF = messenger_bot.appsecret_proof(PAGE_TOKEN, APP_SECRET)
PARTICIPANT_NAME = 'Trần Thị Mai'


def graph_error(status, error):
    return httpx.Response(status, json={'error': error})


class FakeGraph:
    """Answers the two name lookups.

    profile: 'name' | 'error' | 'empty'    conversations: 'name' | 'error' | 'other'
    """

    def __init__(self, profile='error', conversations='name'):
        self.profile = profile
        self.conversations = conversations
        self.calls = []

    def paths(self):
        return [path for path, _ in self.calls]

    def __call__(self, request: httpx.Request):
        path = request.url.path.split('/', 2)[-1]
        params = dict(request.url.params)
        self.calls.append((path, params))
        if params.get('access_token') != PAGE_TOKEN or params.get('appsecret_proof') != PROOF:
            return graph_error(400, {'code': 190, 'message': 'bad token'})
        if path == CUSTOMER:
            return self.profile_reply()
        if path == f'{PAGE_ID}/conversations':
            return self.conversations_reply(params)
        return httpx.Response(404, json={'error': {'message': 'unexpected ' + path}})

    def profile_reply(self):
        if self.profile == 'name':
            body = {'first_name': 'Lan', 'last_name': 'Nguyễn', 'id': CUSTOMER}
            return httpx.Response(200, json=body)
        if self.profile == 'empty':
            return httpx.Response(200, json={'id': CUSTOMER})
        return graph_error(
            400,
            {
                'code': 10,
                'message': '(#10) Requires business_asset_user_profile_access',
                'error_subcode': 2018218,
            },
        )

    def conversations_reply(self, params):
        if params.get('user_id') != CUSTOMER or params.get('fields') != 'participants':
            return graph_error(400, {'code': 100, 'message': 'bad query'})
        if self.conversations == 'error':
            return graph_error(403, {'code': 200, 'message': ' Missing permission'})
        members = [{'name': 'Shop Áo', 'id': PAGE_ID}]
        if self.conversations == 'name':
            customer = {
                'name': PARTICIPANT_NAME,
                'email': f'{CUSTOMER}@facebook.com',
                'id': CUSTOMER,
            }
            members.append(customer)
        thread = {'id': 't_1', 'participants': {'data': members}}
        return httpx.Response(200, json={'data': [thread]})


def page_bot(answer=None):
    async def say_yes(text, meta, progress):
        return {'text': 'Dạ'}

    settings = {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': APP_SECRET}
    return messenger_bot.MessengerBot(settings, '', answer or say_yes, giau_trang_thai=True)


def look_up(bot, graph, psid=CUSTOMER, instagram=False):
    """Run one name lookup; returns (name, what it wrote to stderr)."""

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(graph)) as client:
            captured = io.StringIO()
            with contextlib.redirect_stderr(captured):
                if instagram:
                    found = await bot._name_of(client, psid, True)
                else:
                    found = await bot._name_of(client, psid)
        return found, captured.getvalue()

    return asyncio.run(go())


# 1. The profile is refused, so the conversation participants are used

bot, graph = page_bot(), FakeGraph(profile='error', conversations='name')
name, stderr_text = look_up(bot, graph)
check(
    "refused profile: the name comes from the participants of the Page's conversation",
    name == PARTICIPANT_NAME,
    (name, graph.calls),
)
check('the participant chosen is the customer, not the Page', name != 'Shop Áo')
check(
    'both reads use the Page token together with appsecret_proof',
    graph.paths() == [CUSTOMER, f'{PAGE_ID}/conversations']
    and all(params.get('appsecret_proof') == PROOF for _, params in graph.calls),
    graph.calls,
)
check('a found name leaves no failure line', 'no display name' not in stderr_text, stderr_text)
calls_so_far = len(graph.calls)
name, _ = look_up(bot, graph)
check(
    'a found name is cached, Graph is not called again',
    name == PARTICIPANT_NAME and len(graph.calls) == calls_so_far,
    graph.calls[calls_so_far:],
)

bot, graph = page_bot(), FakeGraph(profile='empty', conversations='name')
name, _ = look_up(bot, graph)
check(
    'a profile reply without a name still gets one from the participants',
    name == PARTICIPANT_NAME,
    (name, graph.calls),
)

bot, graph = page_bot(), FakeGraph(profile='name')
name, _ = look_up(bot, graph)
check(
    'a profile with a name is used as before, with no conversations call',
    name == 'Lan Nguyễn' and graph.paths() == [CUSTOMER],
    (name, graph.calls),
)


async def one_full_turn():
    captured = {}

    async def answer(text, meta, progress):
        captured['meta'] = dict(meta)
        return {'text': 'Dạ'}

    bot, graph = page_bot(answer), FakeGraph(profile='error', conversations='name')

    async def no_send(client, path, payload):
        return {'ok': True}

    bot._post_json = no_send
    bot._client = httpx.AsyncClient(transport=httpx.MockTransport(graph))
    event = {
        'sender': {'id': CUSTOMER},
        'recipient': {'id': PAGE_ID},
        'message': {'mid': 'mid.n1', 'text': 'Còn hàng không?'},
    }
    with contextlib.redirect_stderr(io.StringIO()):
        await bot._on_event(event)
        for pending in list(bot._current.values()):
            await pending
        await asyncio.sleep(0)
    await bot._client.aclose()
    return captured.get('meta') or {}


turn_meta = asyncio.run(one_full_turn())
check(
    'a complete turn passes the participant name to the bot as user_name',
    turn_meta.get('user_name') == PARTICIPANT_NAME and turn_meta.get('chat_id') == CUSTOMER,
    turn_meta,
)


# 2. Both lookups fail: logged with Meta's code, then a cool-down, then a retry

bot, graph = page_bot(), FakeGraph(profile='error', conversations='error')
name, stderr_text = look_up(bot, graph)
check('both lookups failing gives an empty name', name == '', name)
check(
    "the log line gives Meta's code and message for each lookup",
    '10/2018218' in stderr_text
    and 'business_asset_user_profile_access' in stderr_text
    and '200' in stderr_text
    and 'Missing permission' in stderr_text,
    stderr_text,
)
check(
    'the log never holds the token or the app secret',
    all(secret not in stderr_text for secret in (PAGE_TOKEN, APP_SECRET, PROOF)),
    stderr_text,
)
calls_so_far = len(graph.calls)
name, second_log = look_up(bot, graph)
check(
    'during the cool-down Graph is not asked again',
    name == '' and len(graph.calls) == calls_so_far and not second_log,
    graph.calls[calls_so_far:],
)
check(
    'the cool-down lasts about ten minutes',
    540 <= messenger_bot.NAME_RETRY_S <= 900,
    messenger_bot.NAME_RETRY_S,
)
bot._name_retry[CUSTOMER] -= messenger_bot.NAME_RETRY_S + 1  # pretend the wait is over
graph.conversations = 'name'
name, _ = look_up(bot, graph)
check(
    'once the cool-down is over the name is looked up again and found',
    name == PARTICIPANT_NAME and len(graph.calls) > calls_so_far,
    (name, graph.calls[calls_so_far:]),
)
check('finding the name clears the cool-down', CUSTOMER not in bot._name_retry, bot._name_retry)


def network_down(request):
    raise httpx.ConnectError(f'boom {request.url}')


name, stderr_text = look_up(page_bot(), network_down)
check(
    'a network error: empty name, logged by error type only (the URL contains the token)',
    name == ''
    and 'ConnectError' in stderr_text
    and PAGE_TOKEN not in stderr_text
    and PROOF not in stderr_text,
    stderr_text,
)


# 3. Instagram has its own route

bot, graph = page_bot(), FakeGraph(profile='error', conversations='name')
name, stderr_text = look_up(bot, graph, instagram=True)
check(
    'Instagram never asks the Messenger conversations route',
    name == '' and graph.paths() == [CUSTOMER],
    graph.calls,
)
check('an Instagram failure is logged as well', '10/2018218' in stderr_text, stderr_text)
one_participant = {'data': [{'participants': {'data': [{'id': '1', 'name': 'X'}]}}]}
check(
    'the pure helpers build profile and participant names',
    messenger_bot.profile_name({'username': 'shop.vn'}) == '@shop.vn'
    and messenger_bot.profile_name({'first_name': 'A', 'last_name': 'B'}) == 'A B'
    and messenger_bot.profile_name(None) == ''
    and messenger_bot.participant_name(one_participant, '1') == 'X'
    and messenger_bot.participant_name({'data': []}, '1') == ''
    and messenger_bot.participant_name(None, '1') == '',
)


# 4. A message without a name never erases a stored one

import chatbot_runtime  # noqa: E402
import conversations  # noqa: E402

bot_config = {'id': 'bot_names', 'name': 'Bot', 'channel': 'messenger', 'accounts': []}
message_meta = {
    'platform': 'messenger',
    'chat_id': CUSTOMER,
    'chat_type': 'private',
    'chat_title': '',
    'user_id': CUSTOMER,
    'account_id': 'acc_names',
}


def record(text, **changes):
    chatbot_runtime.record_customer_message(bot_config, dict(message_meta, **changes), text)


def stored_chat(psid):
    return (
        conversations.chi_tiet(conversations.conversation_id_of('messenger', 'acc_names', psid))
        or {}
    )


record('Chào shop', user_name=PARTICIPANT_NAME, username=PARTICIPANT_NAME, message_id='w1')
record('Còn size M không?', user_name='', username='', message_id='w2')
kept = stored_chat(CUSTOMER)
check(
    'a later nameless message keeps the conversation title and the customer name',
    kept.get('title') == PARTICIPANT_NAME
    and kept.get('customer_name') == PARTICIPANT_NAME
    and kept.get('message_count') == 2,
    kept,
)

LATE_NAMED = '24000000000777'
record('Hi', chat_id=LATE_NAMED, user_id=LATE_NAMED, user_name='', username='', message_id='w3')
record(
    'Shop ơi',
    chat_id=LATE_NAMED,
    user_id=LATE_NAMED,
    user_name='Mai',
    username='Mai',
    message_id='w4',
)
filled = stored_chat(LATE_NAMED)
check(
    'a name that shows up later fills a conversation that began without one',
    filled.get('title') == 'Mai' and filled.get('customer_name') == 'Mai',
    filled,
)

for shown_name in (PARTICIPANT_NAME, ''):
    waiting_meta = {'chat_id': CUSTOMER, 'chat_type': 'private', 'user_name': shown_name}
    chatbot_runtime._ghi_nhom_cho('bot_names', waiting_meta)
waiting = next(
    (entry for entry in chatbot_runtime.nhom_cho('bot_names') if entry['chat_id'] == CUSTOMER), {}
)
check(
    'the waiting list keeps the name as well',
    waiting.get('ten') == PARTICIPANT_NAME and waiting.get('lan') == 2,
    waiting,
)

print()
if failures:
    print(f'{len(failures)} FAILED: ' + '; '.join(failures))
    sys.exit(1)
print('OK - test_messenger_names: all pass')
