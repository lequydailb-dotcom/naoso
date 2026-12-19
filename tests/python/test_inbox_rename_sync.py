"""Chat names kept in step both ways between the inbox and the platform.

    python tests/run.py inbox_rename_sync      (no network)

Renaming on Zalo shows up in Naota, renaming in Naota is sent to Zalo, and the inbox offers a
rename button wherever the platform supports one. This file pins down:

  1. The store holds the channel's own name next to the displayed one (`channel_title`,
     `channel_name`). A Naota rename survives the channel repeating its old name and the
     owner's replies echoing the displayed title, while a genuinely NEW name from the channel
     (renamed over there) wins. Older stores are seeded so nothing changes on upgrade.
  2. Bulk group names (the Zalo thread list) and Zalo friend aliases obey the same rule.
  3. The channel registry knows what each platform can rename: Zalo groups (name) and friends
     (alias), Telegram groups (title); anything else is renamed in Naota only.
  4. The rename route tries the platform first, always keeps the name in Naota even if the
     platform refuses, and passes the reason on.
  5. Zalo: the alias list parses, and the quiet beat that reads it never spins the read loop.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import pathlib
import sqlite3
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-rename-')

import conversations  # noqa: E402
import channels  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  [{str(detail)[:300]}]'
    print(line)
    if not passed:
        failures.append(label)


def incoming(chat, **overrides):
    """Store one Zalo group message from Lan, with any field overridden."""
    event = {
        'channel': 'zalo_personal',
        'account_id': 'zalo-1',
        'external_chat_id': chat,
        'chat_type': 'group',
        'sender_type': 'customer',
        'sender_id': 'u1',
        'sender_name': 'Lan',
        'text': 'hi',
    }
    event.update(overrides)
    return conversations.ghi_su_kien(event)


def from_person(chat, name, text='hi'):
    return incoming(chat, chat_type='private', sender_id=chat, sender_name=name, text=text)


def row(conversation_id):
    return conversations.chi_tiet(conversation_id)


def title(conversation_id):
    return row(conversation_id)['title']


def rename(conversation_id, name, **pushed):
    return conversations.rename_conversation(conversation_id, name, **pushed)


def sync_titles(names):
    return conversations.sync_group_titles('zalo_personal', 'zalo-1', names)


def sync_aliases(aliases):
    return conversations.sync_aliases('zalo_personal', 'zalo-1', aliases)


# 0. Upgrading an older store seeds the new columns with what it already shows.
store_path = conversations.DB_PATH
conversations.close()
store_path.parent.mkdir(parents=True, exist_ok=True)
legacy = sqlite3.connect(str(store_path))
legacy.executescript(conversations._SCHEMA)
legacy.execute(
    'INSERT INTO channel_accounts(id, channel, external_account_id, created_at, updated_at)'
    " VALUES('zalo_personal:zalo-1','zalo_personal','zalo-1',1,1)"
)
legacy.execute(
    'INSERT INTO customers(channel_account_id, external_user_id, name, created_at, updated_at)'
    " VALUES('zalo_personal:zalo-1','old-u','Old Person',1,1)"
)
legacy.execute(
    'INSERT INTO conversations(channel_account_id, external_chat_id, chat_type, title, created_at, updated_at)'
    " VALUES('zalo_personal:zalo-1','old-g','group','Old Group',1,1)"
)
legacy.commit()
legacy.close()
upgraded = conversations._conn()
old_group = upgraded.execute(
    "SELECT title, channel_title FROM conversations WHERE external_chat_id='old-g'"
).fetchone()
old_person = upgraded.execute(
    "SELECT name, channel_name FROM customers WHERE external_user_id='old-u'"
).fetchone()
check(
    'after the upgrade channel_title and channel_name equal the displayed names',
    old_group['channel_title'] == 'Old Group' and old_person['channel_name'] == 'Old Person',
    (dict(old_group), dict(old_person)),
)

# 1. Groups: whichever rename happened last wins.
group = incoming('g1', chat_title='Nhóm A')['conversation_id']
check(
    "a new group starts with the channel's name",
    title(group) == 'Nhóm A' and row(group)['channel_title'] == 'Nhóm A',
)
rename(group, 'Khách sỉ')
incoming('g1', chat_title='Nhóm A', text='again')
check(
    'a Naota-only rename survives the channel repeating its old name',
    title(group) == 'Khách sỉ',
    title(group),
)
incoming(
    'g1',
    chat_title='Khách sỉ',
    sender_type='human',
    sender_id='',
    sender_name='Bạn',
    text='owner reply',
)
check(
    'an owner reply that echoes the displayed title is not a rename',
    title(group) == 'Khách sỉ' and row(group)['channel_title'] == 'Nhóm A',
    (title(group), row(group)['channel_title']),
)
incoming('g1', chat_title='Nhóm B', text='renamed on Zalo')
check(
    'a rename on the platform reaches Naota',
    title(group) == 'Nhóm B' and row(group)['channel_title'] == 'Nhóm B',
    title(group),
)
rename(group, 'Nhóm C', channel_title='Nhóm C')
incoming('g1', chat_title='Nhóm C', text='after a pushed rename')
check(
    'renamed in Naota and on the platform at once: both sides match',
    title(group) == 'Nhóm C' and row(group)['channel_title'] == 'Nhóm C',
)
check('a blank name is refused', rename(group, '  ') is False and title(group) == 'Nhóm C')
check('an unknown conversation cannot be renamed', rename(999999, 'X') is False)

# 2. A person: chat title and customer name change together.
person = from_person('u9', 'Lan Nguyen')['conversation_id']
check(
    "a private chat takes the person's name",
    title(person) == 'Lan Nguyen' and row(person)['customer_name'] == 'Lan Nguyen',
)
rename(person, 'Chị Lan VIP')
check(
    'renaming a private chat renames the customer too',
    row(person)['customer_name'] == 'Chị Lan VIP',
)
from_person('u9', 'Lan Nguyen', text='next')
check(
    "her next message under the same display name keeps the owner's choice",
    title(person) == 'Chị Lan VIP' and row(person)['customer_name'] == 'Chị Lan VIP',
    (title(person), row(person)['customer_name']),
)
from_person('u9', 'Lan Shop', text='she renamed herself')
check(
    'when she renames herself on the platform, Naota follows',
    title(person) == 'Lan Shop' and row(person)['customer_name'] == 'Lan Shop',
    (title(person), row(person)['customer_name']),
)

# 3. Group names read in bulk.
rename(group, 'Đổi trong Naota')
renamed = sync_titles({'g1': 'Nhóm C', 'nope': 'X', 'old-g': '?'})
check(
    "bulk: a list repeating the platform's own name changes nothing",
    renamed == [] and title(group) == 'Đổi trong Naota',
    (renamed, title(group)),
)
renamed = sync_titles({'g1': 'Đổi trên Zalo'})
check(
    'bulk: a different name renames the group',
    renamed == [group]
    and title(group) == 'Đổi trên Zalo'
    and row(group)['channel_title'] == 'Đổi trên Zalo',
)
check(
    'bulk: the group list never renames a private chat',
    sync_titles({'u9': 'Whatever'}) == [] and title(person) == 'Lan Shop',
)

# 4. Zalo friend aliases.
friend = from_person('u7', 'Lan')['conversation_id']
renamed = sync_aliases({'u7': 'Anh Lan kho'})
check(
    'an alias set on Zalo becomes the chat title and the customer name',
    friend in renamed
    and title(friend) == 'Anh Lan kho'
    and row(friend)['customer_name'] == 'Anh Lan kho'
    and row(friend)['metadata'].get('channel_alias') == 'Anh Lan kho',
)
from_person('u7', 'Lan', text='hello')
check('his own messages under his display name keep the alias', title(friend) == 'Anh Lan kho')
rename(friend, 'Lan (Naota)')
check(
    'the same alias list again leaves a Naota rename from in between alone',
    sync_aliases({'u7': 'Anh Lan kho'}) == [] and title(friend) == 'Lan (Naota)',
)
sync_aliases({'u7': 'Lan giao hàng'})
check('a changed alias on Zalo comes back into Naota', title(friend) == 'Lan giao hàng')
sync_aliases({})
check(
    'with the alias removed on Zalo the chat goes back to his message name',
    title(friend) == 'Lan'
    and row(friend)['customer_name'] == 'Lan'
    and 'channel_alias' not in row(friend)['metadata'],
    title(friend),
)
rename(friend, 'Lan mới', alias='Lan mới')
check(
    'an alias pushed with the rename is remembered so the next list keeps it',
    sync_aliases({'u7': 'Lan mới'}) == [] and title(friend) == 'Lan mới',
)

# 5. What each platform can rename.
rename_kind = channels.rename_kind
check(
    'Zalo personal renames groups by name and people by alias',
    rename_kind('zalo_personal', 'group') == 'title'
    and rename_kind('zalo_personal', 'private') == 'alias',
)
check(
    'Telegram renames groups only',
    rename_kind('telegram', 'group') == 'title' and rename_kind('telegram', 'private') == '',
)
naota_only_channels = ('messenger', 'zalo_oa', 'zalo', 'slack', 'whatsapp')
check(
    'Messenger, Zalo OA, Zalo Bot, Slack and WhatsApp rename in Naota only',
    all(
        rename_kind(channel, chat_type) == ''
        for channel in naota_only_channels
        for chat_type in ('group', 'private')
    ),
)
check(
    'the inbox row tells how it would rename',
    row(group)['rename_remote'] == 'title' and row(friend)['rename_remote'] == 'alias',
)

# 6. The route: platform first, Naota no matter what.
try:
    import routes.conversations as conversation_routes
except Exception as error:  # noqa: BLE001
    conversation_routes = None
    check('routes.conversations imports', False, error)
if conversation_routes:
    pushed = []
    original_rename = channels.rename

    def rename_via_route(conversation_id, name):
        return asyncio.run(conversation_routes.rename_conversation(conversation_id, name))

    async def platform_accepts(kenh, tk, chat_id, name, chat_type='private'):
        pushed.append((kenh, tk.get('id'), chat_id, name, chat_type))
        return True, ''

    async def platform_refuses(kenh, tk, chat_id, name, chat_type='private'):
        return False, 'not a friend'

    channels.rename = platform_accepts
    try:
        reply = rename_via_route(group, '  Nhóm   mới  ')
        check(
            'route: the group is renamed on Zalo, spacing cleaned, the platform name stored',
            reply['ok']
            and reply['remote']
            and reply['kind'] == 'title'
            and pushed[-1] == ('zalo_personal', 'zalo-1', 'g1', 'Nhóm mới', 'group')
            and title(group) == 'Nhóm mới'
            and row(group)['channel_title'] == 'Nhóm mới',
            (reply, pushed),
        )
        pushes_so_far = len(pushed)
        reply = rename_via_route(group, 'Nhóm mới')
        check(
            'route: an unchanged name sends nothing to the platform',
            reply['ok'] and reply.get('unchanged') and len(pushed) == pushes_so_far,
        )
        reply = rename_via_route(friend, 'Lan VIP')
        check(
            'route: a Zalo friend is renamed through an alias',
            reply['remote']
            and reply['kind'] == 'alias'
            and row(friend)['metadata'].get('channel_alias') == 'Lan VIP',
        )
        channels.rename = platform_refuses
        reply = rename_via_route(person, 'Chị Lan')
        check(
            'route: on a platform refusal Naota keeps the new name and reports why',
            reply['ok']
            and not reply['remote']
            and 'not a friend' in reply['warning']
            and title(person) == 'Chị Lan'
            and 'channel_alias' not in row(person)['metadata'],
            reply,
        )
        messenger_chat = incoming(
            'fb1',
            channel='messenger',
            account_id='page',
            chat_type='private',
            sender_id='fb1',
            sender_name='An',
        )['conversation_id']
        unexpected_pushes = []

        async def must_not_be_called(*args, **kwargs):
            unexpected_pushes.append(args)
            return True, ''

        channels.rename = must_not_be_called
        reply = rename_via_route(messenger_chat, 'Anh An')
        check(
            'route: Messenger renames inside Naota and never asks the platform',
            reply['ok']
            and not reply['remote']
            and not reply['warning']
            and not unexpected_pushes
            and title(messenger_chat) == 'Anh An',
            reply,
        )
        too_long = 'x' * (conversations.MAX_TEN + 1)
        check(
            'route: blank names and over-long names are refused',
            rename_via_route(group, ' ')['code'] == 'empty'
            and rename_via_route(group, too_long)['code'] == 'too_long',
        )
        check(
            'route: an unknown conversation gives not_found',
            rename_via_route(424242, 'x')['code'] == 'not_found',
        )
    finally:
        channels.rename = original_rename

# 7. Telegram puts a refusal into words.
import channels.telegram as telegram_channel  # noqa: E402
import httpx  # noqa: E402


class RefusedResponse:
    status_code = 400
    content = b'x'

    def json(self):
        return {'ok': False, 'description': 'Bad Request: not enough rights to change chat title'}


class RecordingClient:
    """Stands in for httpx.AsyncClient and keeps the last request on the class."""

    last = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, json=None):
        RecordingClient.last = (url, json)
        return RefusedResponse()


original_client = httpx.AsyncClient
httpx.AsyncClient = RecordingClient
try:
    renamed_ok, refusal = asyncio.run(
        telegram_channel.rename({'token': '123:abc'}, '-100', 'Tên mới', 'group')
    )
finally:
    httpx.AsyncClient = original_client
sent_url, sent_body = RecordingClient.last
check(
    'Telegram calls setChatTitle with the new title',
    sent_url.endswith('/setChatTitle') and sent_body == {'chat_id': '-100', 'title': 'Tên mới'},
    RecordingClient.last,
)
check(
    'Telegram says plainly when the bot is not an admin',
    not renamed_ok and ('admin' in refusal or 'quản trị' in refusal),
    refusal,
)

# 8. Zalo: the alias list and its quiet beat.
import zalo_personal_channel as zalo  # noqa: E402

alias_page = {'items': [{'userId': '1', 'alias': 'A'}, {'userId': '2', 'alias': ''}, {'x': 1}]}
check(
    'an alias page parses and drops empty rows',
    zalo.parse_alias_page(alias_page) == [('1', 'A')] and zalo.parse_alias_page(None) == [],
)
zalo._TT['zalo-1'] = {'ten': {'g1': {'name': 'Cũ', 'type': 'group'}}, 'aliases': {}}
zalo.note_thread_name('zalo-1', 'g1', 'Mới')
zalo.note_alias('zalo-1', 'u7', 'Lan')
reader_state = zalo._TT['zalo-1']
check(
    "right after a rename the reader's tables already hold the new name",
    reader_state['ten']['g1'] == {'name': 'Mới', 'type': 'group'}
    and reader_state['aliases']['u7'] == 'Lan',
)
zalo._TT.clear()

original_push_active = zalo.push_active
zalo.push_active = lambda conn_id: True
try:
    now = 1000.0
    accounts = [{'id': 'c1'}]
    zalo._TT['c1'] = {'alias_due': now - 50, 'doc_toi': now + 18}
    wait = zalo._loop_wait(accounts, {'c1'}, now=now)
    check(
        "an overdue alias beat waits for the account's next read, it never spins",
        wait is not None and wait >= 17,
        wait,
    )
    zalo._TT['c1'] = {'alias_due': now + 600}
    check(
        'an idle pushing account still wakes up for the alias beat',
        abs(zalo._loop_wait(accounts, {'c1'}, now=now) - 600) < 1,
    )
    zalo._TT['c1'] = {}
    check(
        'before any beat is due it sleeps until woken, as it used to',
        zalo._loop_wait(accounts, {'c1'}, now=now) is None,
    )
finally:
    zalo.push_active = original_push_active
    zalo._TT.clear()

synced = {}


async def aliases_found(conn):
    return {'u7': 'Alias X'}


async def aliases_unreadable(conn):
    return None


def remember_sync(channel, account, aliases):
    synced['args'] = (channel, account, aliases)
    return []


original_read_aliases = zalo.read_aliases
original_sync_aliases = conversations.sync_aliases
zalo.read_aliases = aliases_found
conversations.sync_aliases = remember_sync
zalo_account = {'id': 'zalo-1', 'label': 'Z'}
try:
    beat_state = {}
    asyncio.run(zalo._alias_turn(zalo_account, beat_state, now=5000.0))
    first_sync = dict(synced)
    synced.clear()
    asyncio.run(zalo._alias_turn(zalo_account, beat_state, now=5100.0))
    check(
        'the alias beat reads, syncs, and then waits ALIAS_TTL',
        first_sync.get('args') == ('zalo_personal', 'zalo-1', {'u7': 'Alias X'})
        and beat_state['alias_due'] == 5000.0 + zalo.ALIAS_TTL
        and not synced,
        (first_sync, beat_state),
    )
    zalo.read_aliases = aliases_unreadable
    beat_state = {}
    asyncio.run(zalo._alias_turn(zalo_account, beat_state, now=7000.0))
    check(
        'a failed read syncs nothing (never half a list) and tries again later',
        not synced and beat_state['alias_due'] == 7000.0 + zalo.ALIAS_RETRY,
    )
finally:
    zalo.read_aliases = original_read_aliases
    conversations.sync_aliases = original_sync_aliases


async def start_beat_twice():
    beat_state = {'alias_due': 0}
    started_at = []

    async def slow_turn(conn, state, now=None):
        started_at.append(now)
        await asyncio.sleep(0.2)

    original_turn = zalo._alias_turn
    zalo._alias_turn = slow_turn
    try:
        loop = asyncio.get_running_loop()
        began = loop.time()
        zalo._start_alias_turn({'id': 'z'}, beat_state, now=10.0)
        zalo._start_alias_turn({'id': 'z'}, beat_state, now=11.0)  # first one still busy
        returned_fast = loop.time() - began < 0.1
        await beat_state['alias_task']
        return returned_fast, started_at
    finally:
        zalo._alias_turn = original_turn


returned_fast, started_at = asyncio.run(start_beat_twice())
check(
    'the alias beat runs alongside the read loop and never overlaps itself',
    returned_fast and started_at == [10.0],
    (returned_fast, started_at),
)
new_account_state = {}
zalo._start_alias_turn({'id': 'z'}, new_account_state, now=100.0)
check(
    'a new account waits ALIAS_FIRST seconds before its first alias read (naota-zalo still booting)',
    new_account_state.get('alias_due') == 100.0 + zalo.ALIAS_FIRST
    and 'alias_task' not in new_account_state,
    new_account_state,
)

# 9. No em or en dash in the files this change touched.
touched_files = (
    'server/conversations.py',
    'server/channels/__init__.py',
    'server/channels/telegram.py',
    'server/channels/zalo_personal.py',
    'tests/python/test_inbox_rename_sync.py',
)
long_dashes = (chr(0x2014), chr(0x2013))
with_dash = [
    name
    for name in touched_files
    if any(dash in (pathlib.Path(ROOT) / name).read_text(encoding='utf-8') for dash in long_dashes)
]
check('the touched files contain no em or en dash', not with_dash, with_dash)

conversations.close()
if failures:
    print(f'\nFAILED {len(failures)}: ' + ' | '.join(failures))
    raise SystemExit(1)
print('\nOK - test_inbox_rename_sync: all pass')
