"""Tools `inbox_find` / `inbox_reply` (bundled plugin inbox-reply): an engine answers a customer
on the conversation's own channel, the same way the owner does when typing in the inbox.

    python tests/run.py inbox_reply_tool      (no network: the channel send is faked)

The owner (2026-11-17) was told by Naota "there is no Messenger send tool, paste the drafts
yourself". What this file guards:
  1. inbox_find locates a Messenger and an Instagram chat by name and returns their
     conversation_id.
  2. inbox_reply sends through `channels.gui` with the Page account and the raw chat id, stores a
     `human` message marked via=tool, and leaves the chat's bot on (a reply typed in the inbox
     still takes over).
  3. A failed send returns ERROR and stores nothing; a missing conversation or empty text never
     reaches the channel.
  4. The inbox route POST /conversations/{id}/reply still works through the shared `owner_reply`.
  5. (PR 1554 review) Both tools are owner only, so a customer chatting with a bot can never read
     or message the shop's other customers, and neither tool reaches a conversation of a channel
     account that belongs to another brain.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import os
import sys
import tempfile

_STATE = tempfile.mkdtemp(prefix='naota-inbox-reply-')
os.environ['NAOTA_STATE_DIR'] = _STATE
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402
import conversations  # noqa: E402

_fails = []


def check(label, passed, detail=''):
    note = ('  [' + str(detail) + ']') if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        _fails.append(label)


if _STATE not in str(conversations.DB_PATH):
    print(f'FAIL the inbox store is not in the temp dir: {conversations.DB_PATH}. STOP.')
    sys.exit(1)

PAGE_ACCOUNT_ID = '102322291424816'
OTHER_BRAIN = '/brains/shop-a'
sent = []
channel_behaviour = {'gui': 'ok'}


async def fake_send(kenh, tk, chat_id, text, chat_type='private', **extra):
    sent.append({'kenh': kenh, 'tk': dict(tk), 'chat': chat_id, 'text': text})
    if channel_behaviour['gui'] == 'fail':
        return False, 'Meta refused: outside the 24 hour window'
    return True, ''


channels.gui = fake_send

plugin_spec = importlib.util.spec_from_file_location(
    'inbox_reply_plugin', ROOT / 'system/plugins/inbox-reply/plugin.py'
)
plugin = importlib.util.module_from_spec(plugin_spec)
plugin_spec.loader.exec_module(plugin)


class RegistrationContext:
    def __init__(self):
        self.tools = {}

    def register_tool(self, name, handler, min_mode, **kw):
        self.tools[name] = (handler, min_mode)


registry = RegistrationContext()
plugin.register(registry)
check('both tools registered', set(registry.tools) == {'inbox_find', 'inbox_reply'}, registry.tools)
check('inbox_find is read-only', registry.tools['inbox_find'][1] == 'readonly')
check('inbox_reply needs full', registry.tools['inbox_reply'][1] == 'full')


def call(tool, args, context=None):
    handler = registry.tools[tool][0]
    return asyncio.run(handler(args, context))


def find(args, context=None):
    return json.loads(call('inbox_find', args, context))


def reply(conversation_id, text, context=None):
    args = (
        {'text': text}
        if conversation_id is None
        else {'conversation_id': conversation_id, 'text': text}
    )
    return call('inbox_reply', args, context)


def incoming(chat, name, text, bot='bot-donnan'):
    """Store one customer message on the Donnan Page and return its conversation id."""
    stored = conversations.ghi_su_kien(
        {
            'channel': 'messenger',
            'account_id': PAGE_ACCOUNT_ID,
            'account_name': 'Donnan',
            'bot_id': bot,
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': 'customer',
            'sender_id': chat,
            'sender_name': name,
            'text': text,
        }
    )
    return stored['conversation_id']


def message_count(conversation_id):
    return len(conversations.tin_nhan(conversation_id, limit=100))


facebook_chat = incoming('2468', 'Thu Trang', 'Shop còn size M không ạ')
instagram_chat = incoming('ig:9753', 'minh.anh', 'Giá bao nhiêu vậy shop')

# == 1. Finding conversations ==
found = find({'q': 'Thu Trang'})
check(
    'find by customer name',
    [chat['conversation_id'] for chat in found['conversations']] == [facebook_chat],
    found,
)
found = find({'q': 'minh.anh'})
check(
    'Instagram chat is flagged',
    found['conversations'] and found['conversations'][0]['instagram'] is True,
    found,
)
found = find({'conversation_id': facebook_chat})
check(
    "read one conversation's messages",
    found['messages'][-1]['text'] == 'Shop còn size M không ạ',
    found,
)

# == 2. A successful reply ==
raw = reply(facebook_chat, 'Dạ size M còn ạ')
result = json.loads(raw)
check('reply ok', result.get('ok') is True, raw)
check(
    'sent once on messenger to the raw chat id',
    len(sent) == 1
    and sent[0]['kenh'] == 'messenger'
    and sent[0]['chat'] == '2468'
    and sent[0]['tk']['id'] == PAGE_ACCOUNT_ID,
    sent,
)
latest = conversations.tin_nhan(facebook_chat, limit=1)[-1]
check(
    "recorded as the owner's message via tool",
    latest['sender_type'] == 'human' and (latest.get('metadata') or {}).get('via') == 'tool',
    latest,
)
check(
    "the chat's bot keeps running after a reply from chat",
    conversations.chi_tiet(facebook_chat)['mode'] == 'ai' and 'bot_paused' not in result,
    result,
)

sent.clear()
reply(instagram_chat, 'Dạ 350k ạ')
check(
    'Instagram reply keeps the ig: chat id for the channel',
    sent and sent[0]['chat'] == 'ig:9753',
    sent,
)

# == 3. Failures and bad input ==
sent.clear()
stored_before = message_count(facebook_chat)
channel_behaviour['gui'] = 'fail'
raw = reply(facebook_chat, 'thử lại')
check(
    'failed send returns ERROR with the reason',
    raw.startswith('ERROR:') and '24 hour' in raw,
    raw,
)
check('failed send records nothing', message_count(facebook_chat) == stored_before)
channel_behaviour['gui'] = 'ok'
sent.clear()
check('unknown conversation', reply(99999, 'x').startswith('ERROR:'))
check('empty text', reply(facebook_chat, '  ').startswith('ERROR:'))
check('no conversation_id', reply(None, 'x').startswith('ERROR:'))
check('nothing sent on bad input', sent == [], sent)

# == 4. The inbox route ==
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)
route_chat = incoming('1357', 'Hoa', 'alo shop')
sent.clear()
response = client.post(
    f'/conversations/{route_chat}/reply',
    data={'text': 'Dạ em nghe'},
    headers={'host': 'testserver'},
)
if response.status_code in (401, 403):
    print('skip route check: auth required in this environment')
else:
    check(
        'route reply 200',
        response.status_code == 200 and response.json().get('ok') is True,
        response.text,
    )
    check('route sent once', len(sent) == 1 and sent[0]['chat'] == '1357', sent)
response = client.post('/conversations/99999/reply', data={'text': 'x'})
if response.status_code not in (401, 403):
    check('route unknown conversation is 404', response.status_code == 404, response.status_code)

check(
    'a reply typed in the inbox still takes the chat over from its bot',
    conversations.chi_tiet(route_chat)['mode'] == 'human' or response.status_code in (401, 403),
)

# == 5. Owner only, and only within the calling brain ==
import mcp_hub  # noqa: E402

check(
    'both tools are owner-only (never reach a customer-facing bot)',
    {'inbox_find', 'inbox_reply'} <= mcp_hub.OWNER_ONLY_TOOLS,
)

import channel_accounts  # noqa: E402

foreign_chat = incoming('8642', 'Khach brain khac', 'hello', bot='bot-khac')
own_chat = incoming('9753x', 'Khach brain nay', 'xin chao')


class BrainContext:
    vault_root = OTHER_BRAIN


real_keys_of_other_brains = channel_accounts.keys_of_other_brains
with conversations._lock:
    conversations._conn().execute(
        'UPDATE conversations SET channel_account_id=? WHERE id=?',
        ('messenger:OTHER', foreign_chat),
    )
    conversations._conn().commit()
channel_accounts.keys_of_other_brains = (
    lambda brain: ['messenger:OTHER'] if brain == OTHER_BRAIN else []
)

found = find({'q': 'Khach brain'}, BrainContext())
visible = {chat['conversation_id'] for chat in found['conversations']}
check(
    'find stays inside the calling brain',
    foreign_chat not in visible and own_chat in visible,
    found,
)
check(
    "find reading another brain's chat is refused",
    call('inbox_find', {'conversation_id': foreign_chat}, BrainContext()).startswith('ERROR:'),
)
sent.clear()
raw = reply(foreign_chat, 'x', BrainContext())
check(
    "reply into another brain's chat is refused and nothing is sent",
    raw.startswith('ERROR:') and sent == [],
    raw,
)
channel_accounts.keys_of_other_brains = real_keys_of_other_brains

if _fails:
    print(f'\nFAIL {len(_fails)}: ' + ', '.join(_fails))
    sys.exit(1)
print('\nOK - test_inbox_reply_tool: all pass')
