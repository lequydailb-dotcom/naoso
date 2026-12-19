"""The open inbox refreshes when a chat actually changes instead of polling every 5 seconds.

Run it with `python tests/run.py inbox_live_events`; nothing here touches the network.

How the pieces fit: SQLite triggers in the conversation store fill a change log, read back with
`conversations.changes_since`. `server/inbox_live.py` forwards that log to the dashboard as a
`conversations_changed` event, and the Conversations page reloads on the event, with a slow
safety refresh behind it. The numbered sections below check:

1. for every registered channel, a customer message is logged under its own chat, both through
   the store and through the bot write path (customer message and bot answer);
2. a poll that reads the same message again, and a write that only bumps `updated_at`, log
   nothing;
3. each owner action on a chat is logged (read, unread, hide, pin, tag, rename, customer name,
   mode, draft, note), while a no-op is not;
4. changes visible on every chat (tag list, account rename, "no bot needed") ask for a full
   reload;
5. bot reply decisions, which live in another store, reach the log through the hook that
   `inbox_live` installs;
6. reading the inbox (list, chat, messages) writes nothing, so a reload can never cause another;
7. the log keeps at most one row per chat and `changes_since` answers "reload all" when it cannot
   give a list;
8. `inbox_live.step` publishes only with a page connected and a change pending, and main.py
   starts the loop;
9. the dashboard routes the event, resyncs after a reconnect, and waits for events while the
   socket is up.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-inbox-live-')

import main  # noqa: E402
import channels  # noqa: E402
import conversations  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_reply_policy_store as reply_policy  # noqa: E402
import inbox_live  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def log_during(action):
    """Call `action` and return its result together with the change log written meanwhile."""
    mark = conversations.change_rev()
    result = action()
    return result, conversations.changes_since(mark)


def names_only(delta, conversation_id):
    return int(conversation_id) in delta['ids'] and not delta['all']


def logs_nothing(delta):
    return not delta['ids'] and not delta['all']


def run_sql(*statements):
    """Run raw statements on the store connection under its lock, then commit."""
    with conversations._lock:
        connection = conversations._conn()
        for sql, params in statements:
            connection.execute(sql, params)
        connection.commit()


def customer_event(channel, **fields):
    event = {
        'channel': channel,
        'account_id': f'acc-{channel}',
        'external_chat_id': f'chat-{channel}',
        'sender_type': 'customer',
        'sender_id': f'u-{channel}',
    }
    event.update(fields)
    return event


def first_customer_message(channel):
    return customer_event(
        channel,
        sender_name='Khach',
        text=f'hello {channel}',
        external_message_id=f'm1-{channel}',
    )


def bot_identity(channel):
    config = {'id': f'bot-{channel}', 'channel': channel, 'name': 'Bot'}
    meta = {
        'chat_id': f'botchat-{channel}',
        '_kenh': channel,
        'account_id': f'botacc-{channel}',
        'user_id': f'bu-{channel}',
        'user_name': 'Khach',
        'message_id': f'bm1-{channel}',
    }
    return config, meta


def bot_chat_id(channel):
    return conversations.conversation_id_of(channel, f'botacc-{channel}', f'botchat-{channel}')


# ---- 1. one pass per registered channel ----

channel_ids = channels.ids()
check('1. the channel registry is not empty', len(channel_ids) >= 5, channel_ids)
chat_by_channel = {}
for channel in channel_ids:
    stored, delta = log_during(lambda: conversations.ghi_su_kien(first_customer_message(channel)))
    stored_ok = bool((stored or {}).get('ok'))
    check(f'1. {channel}: a customer message is stored', stored_ok, stored)
    if not stored_ok:
        continue
    chat_id = int(stored['conversation_id'])
    chat_by_channel[channel] = chat_id
    check(
        f'1. {channel}: ...and logged under its own chat',
        names_only(delta, chat_id) and delta['ids'] == [chat_id],
        delta,
    )

    # Every bot channel adapter writes through chatbot_runtime, so exercise that path too.
    config, meta = bot_identity(channel)
    _, inbound = log_during(
        lambda: chatbot_runtime.record_customer_message(config, meta, f'hi bot {channel}')
    )
    bot_chat = bot_chat_id(channel)
    check(
        f'1. {channel}: a customer message through the bot path is logged',
        bot_chat > 0 and names_only(inbound, bot_chat),
        (bot_chat, inbound),
    )
    _, outbound = log_during(
        lambda: chatbot_runtime.record_bot_message(config, meta, f'answer {channel}')
    )
    check(f"1. {channel}: the bot's answer is logged", names_only(outbound, bot_chat), outbound)
    # Staff typing in the channel's own app lands in the same `ghi_su_kien(_bot_event(...))`.

check(
    '1. every channel was checked',
    len(chat_by_channel) == len(channel_ids),
    sorted(set(channel_ids) - set(chat_by_channel)),
)

# Personal Zalo also writes the delivery state of a bot answer, the message id it receives once
# sent, group titles read from the nick and imported history (old messages, not counted unread).
ZALO = 'zalo_personal'
if ZALO in chat_by_channel:
    zalo_chat = chat_by_channel[ZALO]
    zalo_config = {'id': f'bot-{ZALO}', 'channel': ZALO, 'name': 'Bot'}
    zalo_meta = {'chat_id': f'botchat-{ZALO}', '_kenh': ZALO, 'account_id': f'botacc-{ZALO}'}
    zalo_bot_chat = bot_chat_id(ZALO)
    pending_id = chatbot_runtime.record_bot_message(
        zalo_config, zalo_meta, 'sending...', zalo_sending=True
    )
    accepted, delta = log_during(lambda: conversations.set_zalo_delivery(pending_id, 'accepted'))
    check(
        '1. zalo_personal: the delivery state of an answer is logged',
        accepted and names_only(delta, zalo_bot_chat),
        (pending_id, accepted, delta),
    )
    _, delta = log_during(lambda: conversations.set_message_id(pending_id, 'zmsg-1'))
    check(
        '1. zalo_personal: the message id it gets once sent is logged',
        names_only(delta, zalo_bot_chat),
        delta,
    )
    group_event = customer_event(
        ZALO, external_chat_id='grp-1', chat_type='group', sender_id='g-u', text='hi'
    )
    group_chat = int(conversations.ghi_su_kien(group_event)['conversation_id'])
    synced, delta = log_during(
        lambda: conversations.sync_group_titles(ZALO, f'acc-{ZALO}', {'grp-1': 'Nhom ban hang'})
    )
    check(
        '1. zalo_personal: a group title read from the nick is logged',
        names_only(delta, group_chat),
        (synced, delta),
    )
    history_event = customer_event(
        ZALO, text='old one', external_message_id='old-1', created_at=1000.0
    )
    _, delta = log_during(
        lambda: conversations.ghi_su_kien(history_event, dem_chua_doc=False, late=True, seq=1.0)
    )
    check(
        '1. zalo_personal: a message from the history import is logged',
        names_only(delta, zalo_chat),
        delta,
    )

main_channel = 'telegram' if 'telegram' in chat_by_channel else next(iter(chat_by_channel))
main_chat = chat_by_channel[main_channel]

# ---- 2. writes that carry nothing new ----

_, delta = log_during(lambda: conversations.ghi_su_kien(first_customer_message(main_channel)))
check('2. the same message read again by a poll logs nothing', logs_nothing(delta), delta)

_, delta = log_during(
    lambda: run_sql(
        ('UPDATE conversations SET updated_at=updated_at+1', ()),
        ('UPDATE customers SET updated_at=updated_at+1', ()),
        ('UPDATE channel_accounts SET updated_at=updated_at+1', ()),
    )
)
check('2. an updated_at-only write logs nothing', logs_nothing(delta), delta)

# ---- 3. owner actions on one chat ----

vip_tag, tag_error = conversations.create_tag('VIP', '')
vip_tag_id = int((vip_tag or {}).get('id') or 0)
check('3. a tag to work with', vip_tag_id > 0, tag_error)
# Someone known only by id, so naming them below is a real change (a stored name is kept).
nameless = conversations.ghi_su_kien(
    customer_event(main_channel, external_chat_id='anon-chat', sender_id='anon-user', text='hi')
)
nameless_chat = int(nameless['conversation_id'])
owner_actions = (
    ('read', lambda: conversations.danh_dau_da_doc(main_chat)),
    ('unread', lambda: conversations.mark_unread(main_chat)),
    ('read again', lambda: conversations.danh_dau_da_doc(main_chat)),
    ('hide', lambda: conversations.set_hidden(main_chat, True)),
    ('unhide', lambda: conversations.set_hidden(main_chat, False)),
    ('pin', lambda: conversations.dat_ghim(main_chat, True)),
    ('unpin', lambda: conversations.dat_ghim(main_chat, False)),
    ('tag on', lambda: conversations.set_conversation_tag(main_chat, vip_tag_id, True)),
    ('tag off', lambda: conversations.set_conversation_tag(main_chat, vip_tag_id, False)),
    ('rename', lambda: conversations.rename_conversation(main_chat, 'Khach quen')),
    ('draft', lambda: conversations.save_draft(main_chat, 'draft text')),
    ('note', lambda: conversations.set_note(main_chat, 'a note')),
    ('mode', lambda: conversations.dat_che_do(main_chat, 'human')),
)
for action_name, action in owner_actions:
    result, delta = log_during(action)
    check(
        f"3. owner action '{action_name}' is logged", names_only(delta, main_chat), (result, delta)
    )
named, delta = log_during(
    lambda: conversations.set_customer_name(
        main_channel, f'acc-{main_channel}', 'anon-user', 'Anh Ba'
    )
)
check(
    '3. a customer named from the channel is logged',
    named and names_only(delta, nameless_chat),
    (named, delta),
)
for _ in range(2):
    _, delta = log_during(lambda: conversations.danh_dau_da_doc(main_chat))
check('3. marking an already read chat read logs nothing', logs_nothing(delta), delta)

# ---- 4. changes every chat displays ----

shared_changes = (
    ('tag created', lambda: conversations.create_tag('Moi', '')),
    ('tag renamed', lambda: conversations.update_tag(vip_tag_id, name='VIP 2')),
    ('no bot needed', lambda: conversations.set_no_bot(f'{main_channel}:acc-{main_channel}', True)),
)
for change_name, change in shared_changes:
    _, delta = log_during(change)
    check(f"4. '{change_name}' asks for a full reload", delta['all'], delta)

rename_first_account = (
    "UPDATE channel_accounts SET display_name='Renamed shop' "
    'WHERE id=(SELECT MIN(id) FROM channel_accounts)'
)
_, delta = log_during(lambda: run_sql((rename_first_account, ())))
check('4. an account renamed asks for a full reload', delta['all'], delta)
_, delta = log_during(lambda: conversations.delete_tag(vip_tag_id))
check('4. a tag deleted asks for a full reload', delta['all'], delta)

# ---- 5. reply decisions from the other store ----

inbox_live.install_hooks()
check(
    '5. inbox_live installs the reply decision hook',
    reply_policy.on_change is inbox_live._nudge_chat,
)
decided_chat = bot_chat_id(main_channel)
silent_decision = {
    'bot_id': f'bot-{main_channel}',
    'chat_id': f'botchat-{main_channel}',
    'text': 'hi',
    'verdict': 'silent',
    'reason': 'test',
}
_, delta = log_during(lambda: reply_policy.log_decision(silent_decision))
check(
    "5. a reply decision logs the bot's chat",
    names_only(delta, decided_chat),
    (decided_chat, delta),
)
_, delta = log_during(
    lambda: reply_policy.log_decision(
        {'bot_id': 'no-such-bot', 'chat_id': 'nowhere', 'verdict': 'silent'}
    )
)
check('5. a decision for an unknown chat logs nothing', logs_nothing(delta), delta)
_, delta = log_during(lambda: conversations.touch(main_chat))
check('5. touch() logs one chat', delta['ids'] == [main_chat], delta)

# ---- 6. reading the inbox never writes ----

client = TestClient(main.app, base_url='http://127.0.0.1:8080')
mark_before_reads = conversations.change_rev()
read_requests = (
    ('/conversations', {'limit': 40}),
    ('/conversations', {'limit': 40, 'channels': 0}),
    (f'/conversations/{main_chat}', None),
    (f'/conversations/{main_chat}/messages', {'limit': 40}),
    (f'/conversations/{decided_chat}/messages', {'limit': 30}),
)
statuses = [client.get(path, params=params).status_code for path, params in read_requests]
check('6. the inbox reads answered', all(status == 200 for status in statuses), statuses)
check(
    '6. ...and wrote nothing to the log (no reload loop)',
    conversations.change_rev() == mark_before_reads,
    conversations.changes_since(mark_before_reads),
)

# ---- 7. a small log, and "reload all" on overflow ----

with conversations._lock:
    row_counts = (
        conversations._conn()
        .execute('SELECT COUNT(*), COUNT(DISTINCT conversation_id) FROM inbox_changes')
        .fetchone()
    )
check('7. one log row per chat at most', row_counts[0] == row_counts[1], tuple(row_counts))
overflow_mark = conversations.change_rev()
for chat_id in list(chat_by_channel.values())[:3]:
    conversations.touch(chat_id)
delta = conversations.changes_since(overflow_mark, limit=2)
check(
    '7. more changed chats than the limit asks for a full reload',
    delta['all'] and not delta['ids'],
    delta,
)
delta = conversations.changes_since(conversations.change_rev() + 50)
check('7. a mark ahead of the log (store replaced) asks for a full reload', delta['all'], delta)
delta = conversations.changes_since(conversations.change_rev())
check('7. nothing after the newest mark', logs_nothing(delta), delta)

_, delta = log_during(
    lambda: run_sql(
        (
            'INSERT OR IGNORE INTO conversation_tags(conversation_id, tag_id) VALUES(?, ?)',
            (main_chat, int(conversations.create_tag('Khac', '')[0]['id'])),
        )
    )
)
check(
    '7. a write under INSERT OR IGNORE is still logged',
    main_chat in delta['ids'] or delta['all'],
    delta,
)

# ---- 8. the push loop ----

published = []


async def record_publish(event):
    published.append(event)


async def drive_three_steps():
    """No page, then a page with a change, then a page with nothing new."""
    start_mark = conversations.change_rev()
    conversations.touch(main_chat)
    after_offline = await inbox_live.step(start_mark, record_publish, lambda: False)
    sent_offline = len(published)
    conversations.touch(main_chat)
    after_online = await inbox_live.step(after_offline, record_publish, lambda: True)
    sent_online = len(published)
    after_quiet = await inbox_live.step(after_online, record_publish, lambda: True)
    return after_offline, after_online, after_quiet, sent_offline, sent_online, len(published)


(
    after_offline,
    after_online,
    after_quiet,
    sent_offline,
    sent_online,
    sent_total,
) = asyncio.run(drive_three_steps())
check(
    '8. with no page connected nothing is sent, the mark moves on',
    sent_offline == 0 and after_offline == after_online - 1,
    (after_offline, after_online, sent_offline),
)
check(
    '8. with a page connected the change is sent',
    sent_online == 1
    and published[0]['type'] == 'conversations_changed'
    and published[0]['ids'] == [main_chat]
    and published[0]['all'] is False,
    published,
)
check(
    '8. a quiet tick sends nothing',
    sent_total == 1 and after_quiet == after_online,
    (after_quiet, after_online, published),
)
check(
    '8. main.py starts the loop at start-up',
    'inbox_live.run(_CHAT_RUNTIME.publish, ui_bridge.has_clients)'
    in (SERVER / 'main.py').read_text(encoding='utf-8'),
)

# ---- 9. dashboard wiring ----

app_js = (DASHBOARD / 'app.js').read_text(encoding='utf-8')
inbox_js = (DASHBOARD / 'conversations.js').read_text(encoding='utf-8')
check(
    '9. app.js routes the server event to the page',
    "pkt.type === 'conversations_changed'" in app_js
    and "'naota:conversations-changed', { detail: pkt }" in app_js,
)
check(
    '9. app.js asks for a full reload after a reconnect',
    "'naota:conversations-changed', { detail: { ids: [], all: true } }" in app_js,
)
check('9. app.js tells pages whether the socket is up', 'window.NaotaWsOpen = function' in app_js)
check(
    '9. the inbox listens for the event',
    "addEventListener('naota:conversations-changed', onConversationsChanged)" in inbox_js,
)
check(
    '9. the inbox catches up when the tab comes back',
    "addEventListener('visibilitychange'" in inbox_js,
)
check(
    '9. with the socket up the beat only runs the 60s safety refresh',
    'SAFETY_MS = 60000' in inbox_js and '(socketUp() ? SAFETY_MS : TICK_MS)' in inbox_js,
)
heartbeat_body = inbox_js[
    inbox_js.index('function heartbeat()') : inbox_js.index(
        '// ---- live updates pushed by the server'
    )
]
check(
    '9. the beat no longer reloads the list and the chat on every tick',
    'load(true);' not in heartbeat_body and 'loadThread(true);' not in heartbeat_body,
    heartbeat_body[:400],
)

print()
print('FAILED: ' + ', '.join(failed) if failed else 'all ok')
raise SystemExit(1 if failed else 0)
