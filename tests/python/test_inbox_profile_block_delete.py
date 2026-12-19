"""Inbox row actions that touch the platform: view profile, block, delete, leave.

    python tests/run.py inbox_profile_block_delete      (no network: Graph and the Zalo CLI are faked)

Listed by how much damage a regression would do:

  1. Deleting never drops Naota's record of something that is still online. If the platform
     says no (a comment Facebook will not remove, a Zalo conversation the CLI cannot delete),
     Naota keeps its copy too.
  2. A comment thread removes its TOP-LEVEL comment on the platform; a Zalo chat is removed on
     Zalo with the correct thread type; a Messenger or Instagram DM only leaves Naota, since
     Meta offers no delete API.
  3. Block: Messenger goes through the Page block list with the PSID, Zalo through
     `friend block`, and the chat is then taken over so the bot stays silent and hidden. All
     other channels (2026-11-20, owner: "chặn thì ở các kênh luôn") are blocked inside Naota
     only: no platform call, and new messages neither raise unread nor unhide the chat.
     Unblock lifts the platform block and restores the chat's reply mode.
  4. Profile: Messenger gives name and picture (no profile link, explained in words),
     Instagram adds its instagram.com link, Zalo reads `friend info`.
  5. The capability table the dashboard reads agrees with what the server does.
  6. Leaving a Zalo group runs `group leave` with the group id and then removes the chat from
     Naota; a refused leave changes nothing; other chats cannot be left.
  7. A deleted chat stays deleted when old messages are delivered again.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-inbox-pbd-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts  # noqa: E402
import conversation_actions  # noqa: E402
import conversations  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_personal_channel  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail) + ']'
    print(line)
    if not passed:
        failures.append(label)


PAGE_ID = '1234567890123'
PAGE_TOKEN = 'EAA' + 't' * 60
APP_SECRET = 'c' * 32
graph_calls = []
cli_calls = []
# Flip a value to 'fail' to make that fake platform refuse every request.
platform_answers = {'graph': 'ok', 'cli': 'ok'}

ZALO_FRIEND_PROFILE = {
    'displayName': 'Anh Tuấn',
    'zaloName': 'tuan.z',
    'avatar': 'https://a/z.jpg',
    'phoneNumber': '0912345678',
}


async def fake_graph(method, path, token, params=None, client=None):
    params = params or {}
    graph_calls.append((method, path, dict(params)))
    if platform_answers['graph'] == 'fail':
        return {'error': {'code': 200, 'message': 'Permissions error'}}
    if method == 'GET':
        if 'username' in params.get('fields', ''):
            return {'name': 'Lan', 'username': 'lan.nguyen', 'profile_pic': 'https://pic/ig.jpg'}
        return {'name': 'Lan Nguyễn', 'profile_pic': 'https://pic/x.jpg'}
    if method == 'POST' and path.endswith('/blocked'):
        return {json.loads(params['psid'])[0]: True}
    return {'success': True}


async def fake_cli(conn, command, positionals=None, options=None, timeout=0):
    cli_calls.append((list(command), list(positionals or []), list(options or [])))
    if platform_answers['cli'] == 'fail':
        return False, None, 'Zalo từ chối'
    if command == ['friend', 'info']:
        return True, {'changed_profiles': {positionals[0]: dict(ZALO_FRIEND_PROFILE)}}, ''
    return True, {}, ''


conversation_actions._graph = fake_graph
zalo_cli.run_cli = fake_cli
zalo_personal_channel.ket_noi_theo_id = lambda conn_id: {
    'id': conn_id,
    'env': {'HOME': '/tmp/zhome'},
}
zalo_cli.home_of = lambda conn: '/tmp/zhome' if conn else ''

page_account, account_error = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'token': f'{PAGE_ID} {PAGE_TOKEN} {APP_SECRET}',
        'external_id': PAGE_ID,
        'label': 'Shop',
    }
)
check('a Messenger account is set up', bool(page_account), account_error)


def open_chat(channel, account, chat, chat_type='private', name='Lan', text='Chào shop'):
    event = {
        'channel': channel,
        'account_id': account,
        'external_chat_id': chat,
        'chat_type': chat_type,
        'sender_type': 'customer',
        'sender_id': chat,
        'sender_name': name,
        'text': text,
    }
    return conversations.ghi_su_kien(event)['conversation_id']


client = TestClient(main.app)


def act(conversation_id, action):
    return client.post(f'/conversations/{conversation_id}/{action}')


def listed_with_external_id(external_id):
    rows = conversations.danh_sach(limit=200)
    return [row for row in rows if row.get('external_chat_id') == external_id]


def forget_calls():
    graph_calls.clear()
    cli_calls.clear()


# 5. The capability table.
capabilities = conversation_actions.capabilities
expected_capabilities = (
    ({'channel': 'messenger', 'external_chat_id': '1'}, ['block', 'profile']),
    ({'channel': 'messenger', 'external_chat_id': 'ig:1'}, ['profile']),
    ({'channel': 'messenger', 'external_chat_id': 'cmt:1'}, ['delete_remote']),
    ({'channel': 'messenger', 'external_chat_id': 'igc:1'}, ['delete_remote']),
    ({'channel': 'zalo_personal', 'external_chat_id': '5'}, ['block', 'delete_remote', 'profile']),
    (
        {'channel': 'zalo_personal', 'external_chat_id': 'g', 'chat_type': 'group'},
        ['delete_remote', 'leave'],
    ),
    ({'channel': 'telegram', 'external_chat_id': '5'}, []),
)
check(
    'each kind of chat gets the right capabilities',
    all(capabilities(chat) == wanted for chat, wanted in expected_capabilities),
)

# 4. Profiles.
messenger_dm = open_chat('messenger', page_account, '555')
profile = client.get(f'/conversations/{messenger_dm}/profile').json()
check(
    'Messenger profile: name and picture, no link, an explanation instead',
    profile.get('ok')
    and profile['name'] == 'Lan Nguyễn'
    and profile['picture'] == 'https://pic/x.jpg'
    and not profile['url']
    and profile['note']
    and graph_calls[-1][:2] == ('GET', '555'),
    (profile, graph_calls[-1:]),
)
instagram_dm = open_chat('messenger', page_account, 'ig:777')
profile = client.get(f'/conversations/{instagram_dm}/profile').json()
check(
    'Instagram profile: asks for the plain id and links to instagram.com',
    profile.get('ok')
    and graph_calls[-1][1] == '777'
    and profile['username'] == 'lan.nguyen'
    and profile['url'] == 'https://www.instagram.com/lan.nguyen',
    (profile, graph_calls[-1:]),
)
zalo_dm = open_chat('zalo_personal', 'zconn1', '9001', name='Tuấn')
profile = client.get(f'/conversations/{zalo_dm}/profile').json()
check(
    'Zalo profile via friend info: name, Zalo name, avatar, phone',
    profile.get('ok')
    and profile['name'] == 'Anh Tuấn'
    and profile['username'] == 'tuan.z'
    and profile['phone'] == '0912345678'
    and cli_calls[-1][:2] == (['friend', 'info'], ['9001']),
    (profile, cli_calls[-1:]),
)
telegram_dm = open_chat('telegram', 'tg1', '42')
check(
    'a channel with no profile support is refused',
    client.get(f'/conversations/{telegram_dm}/profile').status_code == 400,
)

# 3. Blocking.
graph_calls.clear()
reply = act(messenger_dm, 'block').json()
check(
    'Messenger block goes to the Page block list with the PSID',
    reply.get('ok')
    and graph_calls == [('POST', f'{PAGE_ID}/blocked', {'psid': json.dumps(['555'])})],
    (reply, graph_calls),
)
chat = conversations.chi_tiet(messenger_dm)
check(
    'a blocked chat is taken over (bot silent) and flagged',
    chat['mode'] == 'human' and chat['metadata'].get('blocked'),
    chat,
)
cli_calls.clear()
reply = act(zalo_dm, 'block').json()
check(
    'Zalo block runs friend block with the user id',
    reply.get('ok') and cli_calls == [(['friend', 'block'], ['9001'], [])],
    (reply, cli_calls),
)
chat = conversations.chi_tiet(zalo_dm)
check(
    'a blocked chat drops out of the inbox',
    chat['hidden'] == 1 and chat['metadata'].get('blocked'),
    chat,
)
forget_calls()
local_only = (
    instagram_dm,
    open_chat('messenger', page_account, 'cmt:1_2'),
    open_chat('telegram', 'tg9', '4242'),
)
for conversation_id in local_only:
    reply = act(conversation_id, 'block').json()
    chat = conversations.chi_tiet(conversation_id)
    check(
        'without a block API (Instagram, comments, Telegram) the block stays inside Naota',
        reply.get('ok')
        and reply.get('remote') is False
        and not graph_calls
        and not cli_calls
        and chat['mode'] == 'human'
        and chat['metadata'].get('blocked')
        and chat['hidden'] == 1,
        (reply, graph_calls, cli_calls, chat),
    )
blocked_telegram = conversations.conversation_id_of('telegram', 'tg9', '4242')
unread_before = conversations.chi_tiet(blocked_telegram)['unread_count']
open_chat('telegram', 'tg9', '4242', text='mua không')
chat = conversations.chi_tiet(blocked_telegram)
check(
    'a new message in a blocked chat is saved but keeps it hidden and adds no unread',
    chat['hidden'] == 1
    and chat['unread_count'] == unread_before
    and chat['last_message'] == 'mua không',
    chat,
)
bot_chat = open_chat('telegram', 'tg9', '4343')
conversations.dat_che_do(bot_chat, 'ai')
act(bot_chat, 'block')
reply = act(bot_chat, 'unblock').json()
chat = conversations.chi_tiet(bot_chat)
check(
    'unblocking inside Naota brings the bot back, shows the chat and clears the flag',
    reply.get('ok')
    and chat['mode'] == 'ai'
    and chat['hidden'] == 0
    and not chat['metadata'].get('blocked'),
    (reply, chat),
)
graph_calls.clear()
reply = act(messenger_dm, 'unblock').json()
check(
    'Messenger unblock sends DELETE to the Page block list with the PSID',
    reply.get('ok')
    and reply.get('remote')
    and graph_calls == [('DELETE', f'{PAGE_ID}/blocked', {'psid': '555'})],
    (reply, graph_calls),
)
cli_calls.clear()
reply = act(zalo_dm, 'unblock').json()
check(
    'Zalo unblock runs friend unblock with the user id',
    reply.get('ok') and cli_calls == [(['friend', 'unblock'], ['9001'], [])],
    (reply, cli_calls),
)
platform_answers['graph'] = 'fail'
second_dm = open_chat('messenger', page_account, '556')
response = act(second_dm, 'block')
check(
    'a block the platform refuses explains itself and leaves the chat alone',
    response.status_code == 400
    and response.json().get('error')
    and conversations.chi_tiet(second_dm)['mode'] != 'human',
    response.json(),
)
platform_answers['graph'] = 'ok'

# 1 and 2. Deleting.
facebook_thread = open_chat('messenger', page_account, 'cmt:10_20')
graph_calls.clear()
reply = act(facebook_thread, 'delete').json()
check(
    'Facebook comment thread: top comment removed on Facebook, then the Naota chat',
    reply.get('ok')
    and reply.get('remote')
    and graph_calls == [('DELETE', '10_20', {})]
    and conversations.chi_tiet(facebook_thread) is None,
    (reply, graph_calls),
)
instagram_thread = open_chat('messenger', page_account, 'igc:179')
graph_calls.clear()
act(instagram_thread, 'delete')
check(
    'Instagram comment thread: the comment is removed on Instagram',
    graph_calls == [('DELETE', '179', {})],
    graph_calls,
)
graph_calls.clear()
reply = act(second_dm, 'delete').json()
check(
    'Messenger DM: removed from Naota alone, Meta is never called',
    reply.get('ok')
    and reply.get('remote') is False
    and not graph_calls
    and conversations.chi_tiet(second_dm) is None,
    (reply, graph_calls),
)
check('the DM messages are removed as well', conversations.tin_nhan(second_dm) == [])
cli_calls.clear()
act(zalo_dm, 'delete')
check(
    'Zalo one-to-one chat: deleted on Zalo as a user thread',
    cli_calls == [(['conv', 'delete'], ['9001'], ['-t', '0'])],
    cli_calls,
)
zalo_group = open_chat('zalo_personal', 'zconn1', 'g77', chat_type='group')
cli_calls.clear()
act(zalo_group, 'delete')
check(
    'Zalo group: deleted on Zalo as a group thread',
    cli_calls == [(['conv', 'delete'], ['g77'], ['-t', '1'])],
    cli_calls,
)

platform_answers['graph'] = 'fail'
kept_thread = open_chat('messenger', page_account, 'cmt:11_21')
response = act(kept_thread, 'delete')
check(
    'when Facebook refuses, Naota keeps the chat too',
    response.status_code == 400 and conversations.chi_tiet(kept_thread) is not None,
    response.json(),
)
platform_answers['graph'] = 'ok'
platform_answers['cli'] = 'fail'
kept_zalo = open_chat('zalo_personal', 'zconn1', '9002')
response = act(kept_zalo, 'delete')
check(
    'when Zalo refuses, Naota keeps the chat too',
    response.status_code == 400 and conversations.chi_tiet(kept_zalo) is not None,
    response.json(),
)
platform_answers['cli'] = 'ok'
reply = act(telegram_dm, 'delete').json()
check(
    'any other channel is simply removed from Naota',
    reply.get('ok') and conversations.chi_tiet(telegram_dm) is None,
    reply,
)

# 6. Leaving a Zalo group.
wholesale_group = open_chat(
    'zalo_personal', 'zconn1', 'g88', chat_type='group', name='Nhóm khách sỉ'
)
platform_answers['cli'] = 'fail'
response = act(wholesale_group, 'leave')
chat = conversations.chi_tiet(wholesale_group)
check(
    'if Zalo will not let the account leave, Naota changes nothing',
    response.status_code == 400
    and chat is not None
    and not chat['metadata'].get('left')
    and chat['hidden'] == 0,
    (response.json(), chat),
)
platform_answers['cli'] = 'ok'
cli_calls.clear()
reply = act(wholesale_group, 'leave').json()
# Leaving now deletes the chat from Naota (earlier it stayed behind, flagged and hidden).
check(
    'leaving runs group leave with the group id and then removes the chat and its messages',
    reply.get('ok')
    and reply.get('deleted')
    and cli_calls == [(['group', 'leave'], ['g88'], [])]
    and conversations.chi_tiet(wholesale_group) is None
    and not conversations.tin_nhan(wholesale_group),
    (reply, cli_calls),
)
# Zalo then posts "X left the group"; that notice, or an old message delivered again, must not
# bring the chat back.
leave_notice = conversations.ghi_su_kien(
    {
        'channel': 'zalo_personal',
        'account_id': 'zconn1',
        'external_chat_id': 'g88',
        'chat_type': 'group',
        'sender_type': 'customer',
        'sender_id': 'u1',
        'sender_name': 'Lan',
        'text': 'Người dùng A đã rời nhóm',
        'external_message_id': 'leave-notice',
    }
)
check(
    'the notice that follows a leave does not reopen the group',
    leave_notice.get('ok')
    and leave_notice.get('trung')
    and leave_notice.get('deleted')
    and not listed_with_external_id('g88'),
    leave_notice,
)
cli_calls.clear()

# 7. A deleted chat stays deleted.
# After a restart the Zalo reader replays its whole buffer and can only tell old from new by the
# inbox row, which delete had removed, so the chat used to pop back seconds or a restart later.
old_message = {
    'channel': 'telegram',
    'account_id': 'tg9',
    'external_chat_id': '7701',
    'chat_type': 'private',
    'sender_type': 'customer',
    'sender_id': '7701',
    'sender_name': 'Minh',
    'text': 'tin cũ',
    'external_message_id': 'm-old',
    'created_at': time.time() - 60,
}
deleted_chat = conversations.ghi_su_kien(dict(old_message))['conversation_id']
check(
    'the chat is deleted',
    act(deleted_chat, 'delete').json().get('ok') and conversations.chi_tiet(deleted_chat) is None,
)
replayed = conversations.ghi_su_kien(dict(old_message))
replayed_later = conversations.ghi_su_kien(
    dict(old_message, external_message_id='m-old-2', created_at=time.time() - 30)
)
check(
    'old messages delivered again are dropped and do not reopen it',
    all(
        saved.get('ok') and saved.get('trung') and saved.get('deleted')
        for saved in (replayed, replayed_later)
    )
    and not listed_with_external_id('7701'),
    (replayed, replayed_later),
)
fresh = conversations.ghi_su_kien(
    dict(old_message, external_message_id='m-new', text='tin mới', created_at=time.time() + 5)
)
fresh_chat = conversations.chi_tiet(fresh.get('conversation_id') or 0) or {}
check(
    'a message written after the delete starts a new chat holding just that message',
    fresh.get('ok')
    and not fresh.get('trung')
    and fresh_chat.get('message_count') == 1
    and fresh['conversation_id'] != deleted_chat,
    (fresh, fresh_chat),
)
again = conversations.ghi_su_kien(dict(old_message))
check(
    'from then on it behaves like any chat (no deleted flag)',
    again.get('ok') and not again.get('deleted'),
    again,
)

not_groups = (
    open_chat('zalo_personal', 'zconn1', '9003'),
    open_chat('telegram', 'tg9', '-1001', chat_type='group'),
)
for conversation_id in not_groups:
    check(
        'leave is only for Zalo groups',
        act(conversation_id, 'leave').status_code == 400 and not cli_calls,
        cli_calls,
    )

print()
if failures:
    print(f'ĐỎ: {len(failures)}: ' + '; '.join(failures))
    sys.exit(1)
print('OK - test_inbox_profile_block_delete: all pass')
