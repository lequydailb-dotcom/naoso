"""Old personal Zalo messages are imported into the Inbox.

    python tests/run.py zalo_nhap_lich_su      (offline, the MCP is faked)

The request: the first time Zalo is signed in to Naota, the old messages should be importable, as a
separate option. naota-zalo already pulls about two weeks of history on each connect
(`zalo_search_history`), and the "Nhập tin cũ" button pours that into the Inbox.

What is guarded:
  1. A chat that already has messages only takes messages older than its first one, and those show
     ABOVE it even though their ids are newer (`seq`, conversations.ORDER_KEY). Chats with messages used
     to be skipped entirely, so an account with conversation logging on imported nothing. The order has
     to hold everywhere it is read: the message pane (first page, scrolling up, the 5-second poll), the
     bot context, the last customer message, and group trimming.
  2. Imported messages are not unread, carry `lich_su`, and the owner's own messages count as human.
  3. Every page is read (newest first, stepping back with `before`), there is a cap, and pressing the
     button again adds nothing.
  4. A broken MCP is reported plainly instead of raising.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-znhap-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(name, cond, context=''):
    note = f'  [{context}]' if context and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


NOW_MS = int(time.time() * 1000)
ACCOUNT = 'zalo-1'


def stored(
    msg_id,
    thread,
    text,
    minutes_ago,
    mine=False,
    thread_type='dm',
    sender='u-khach',
    name='Khách A',
):
    return {
        'msgId': str(msg_id),
        'threadId': thread,
        'threadType': thread_type,
        'senderId': sender,
        'senderName': name,
        'isSelf': mine,
        'text': text,
        'timestamp': NOW_MS - minutes_ago * 60_000,
        'type': 'text',
    }


# The fake history, oldest first like naota-zalo keeps it. A query returns the NEWEST page first, and
# `cursor` is the id of the oldest message on that page.
HISTORY = [
    stored(1, 'u1', 'Chào shop, còn nước mắm 500ml không ạ?', 600),
    stored(2, 'u1', 'Dạ còn ạ, 120 nghìn một chai.', 590, mine=True, sender='me', name='Chủ'),
    stored(3, 'u2', 'Cho em hỏi giá sỉ', 500, sender='u-b', name='Khách B'),
    stored(4, 'g1', 'Mai họp lớp nhé', 400, thread_type='group', sender='u-c', name='Bạn C'),
    stored(5, 'u1', 'Em lấy 2 chai nhé', 300),
    stored(6, 'u3', 'Shop ơi', 200, sender='u-d', name='Khách D'),
]
mcp_calls = []
mcp_broken = {'v': False}


def search_page(since, limit, before):
    matching = [m for m in HISTORY if m['timestamp'] >= since]
    if before:
        position = next((i for i, m in enumerate(matching) if m['msgId'] == before), -1)
        matching = matching[:position] if position >= 0 else []
    page = matching[max(0, len(matching) - limit) :]
    return {
        'count': len(page),
        'messages': [dict(m) for m in page],
        'cursor': page[0]['msgId'] if page else None,
        'hasMore': len(matching) > len(page),
    }


THREADS = [
    {'threadId': 'u1', 'name': 'Khách A', 'threadType': 'dm'},
    {'threadId': 'u2', 'name': 'Khách B', 'threadType': 'dm'},
    {'threadId': 'u3', 'name': 'Khách D', 'threadType': 'dm'},
    {'threadId': 'g1', 'name': 'Lớp 12A', 'threadType': 'group'},
]


async def fake_mcp(conn, tool, args):
    mcp_calls.append((tool, dict(args)))
    if tool == 'zalo_search_history':
        if mcp_broken['v']:
            raise RuntimeError('Unknown tool: zalo_search_history')
        return search_page(args.get('since') or 0, int(args.get('limit') or 50), args.get('before'))
    if tool == 'zalo_list_threads':
        return {'threads': THREADS}
    return {}


zc._ket_noi = lambda: [{'id': ACCOUNT, 'label': 'Zalo của tôi', 'connector_id': 'zalo'}]
zc._goi = fake_mcp
zc.NHAP_TRANG = 2  # small pages so that several have to be read


def record(
    chat,
    text,
    msg_id,
    created_at,
    chat_type='private',
    sender='u-b',
    sender_name='Khách B',
    **options,
):
    return conversations.ghi_su_kien(
        {
            'channel': 'zalo_personal',
            'account_id': ACCOUNT,
            'external_chat_id': chat,
            'chat_type': chat_type,
            'sender_type': 'customer',
            'sender_id': sender,
            'sender_name': sender_name,
            'message_type': 'text',
            'text': text,
            'external_message_id': msg_id,
            'created_at': created_at,
        },
        **options,
    )


def record_in_g2(text, msg_id, created_at, **options):
    return record(
        text=text,
        chat='g2',
        msg_id=msg_id,
        created_at=created_at,
        chat_type='group',
        sender='u-x',
        sender_name='X',
        **options,
    )


def chats_by_thread():
    return {c['external_chat_id']: c for c in conversations.danh_sach(limit=50)}


def texts(conv_id, **window):
    return [m['text'] for m in conversations.tin_nhan(conv_id, **window)]


def run_import(account=ACCOUNT):
    return asyncio.run(zc.nhap_lich_su(account))


def trim_group(conv_id, keep):
    with conversations._lock:
        db = conversations._conn()
        db.execute('BEGIN IMMEDIATE')
        removed = conversations._cat_nhom_mot_cuoc(db, conv_id, keep)
        db.execute('COMMIT')
    return removed


# ---- 0. The capability: only a channel with the function shows the button
check('personal Zalo can import old messages', channels.spec('zalo_personal').nl('nhap_lich_su'))
check('Telegram cannot', not channels.spec('telegram').nl('nhap_lich_su'))


def first_import():
    # Chat u2 ALREADY has a message from the live reader: the older one must land ABOVE it.
    record('u2', 'Tin mới hôm nay', '99', time.time())

    result = run_import()
    check('the import runs', result.get('ok'), result)
    searches = [args for tool, args in mcp_calls if tool == 'zalo_search_history']
    check(
        'every page is read (newest first, stepping back with before)',
        len(searches) >= 3 and any(args.get('before') for _tool, args in mcp_calls),
        mcp_calls,
    )
    oldest_allowed = NOW_MS - (zc.NHAP_NGAY + 1) * 86400_000
    check(
        'only the last NHAP_NGAY days are requested',
        all(args.get('since', 0) >= oldest_allowed for args in searches),
    )
    check(
        'exactly 6 messages go into 4 chats, u2 included',
        result.get('so_tin') == 6 and result.get('so_cuoc_chat') == 4,
        result,
    )
    return result


def existing_chat_u2(chats):
    u2 = chats.get('u2') or {}
    u2_id = int(u2['id'])
    check('u2 gained its older message', int(u2.get('message_count') or 0) == 2, u2)
    check(
        "u2: the last message is still today's, not overwritten by the old one",
        u2.get('last_message') == 'Tin mới hôm nay',
        u2,
    )
    check('u2: the imported message is not unread', int(u2.get('unread_count') or 0) == 1, u2)
    rows = conversations.tin_nhan(u2_id)
    imported, existing = rows[0], rows[1]
    check(
        'u2: the imported message sits ABOVE the existing one despite a newer id',
        [m['text'] for m in rows] == ['Cho em hỏi giá sỉ', 'Tin mới hôm nay']
        and imported['id'] > existing['id'],
        [(m['id'], m['text']) for m in rows],
    )
    check(
        'u2: there is something older than the existing message (has_more)',
        conversations.co_tin_cu(u2_id, existing['id']),
    )
    check(
        'u2: nothing is older than the oldest one',
        not conversations.co_tin_cu(u2_id, imported['id']),
    )
    check(
        'u2: scrolling up from the existing message shows the imported one',
        texts(u2_id, before_id=existing['id']) == ['Cho em hỏi giá sỉ'],
    )
    check(
        'u2: the 5-second poll (after = last message on screen) does not append the import at the bottom',
        conversations.tin_nhan(u2_id, after_id=existing['id']) == [],
    )
    bot_context = conversations.tin_gan_day('zalo_personal', ACCOUNT, 'u2')
    check(
        'u2: the bot context runs oldest to newest',
        [m['text'] for m in bot_context] == ['Cho em hỏi giá sỉ', 'Tin mới hôm nay'],
    )
    check(
        "u2: the last customer message is today's, not the imported one",
        conversations.last_customer_message_id(u2_id) == existing['id'],
    )
    # A live message written after the import still goes to the bottom, and the poll picks it up.
    record('u2', 'Tin sau khi nhập', '100', time.time())
    check(
        'u2: a live message written after the import ends up last',
        texts(u2_id)[-1] == 'Tin sau khi nhập',
    )
    check(
        'u2: the 5-second poll delivers that live message',
        texts(u2_id, after_id=existing['id']) == ['Tin sau khi nhập'],
    )


def new_chat_u1(u1):
    rows = conversations.tin_nhan(int(u1['id']))
    check(
        'messages in a chat run oldest to newest',
        [m['text'] for m in rows]
        == [
            'Chào shop, còn nước mắm 500ml không ạ?',
            'Dạ còn ạ, 120 nghìn một chai.',
            'Em lấy 2 chai nhé',
        ],
        [m['text'] for m in rows],
    )
    check(
        "the owner's own message (isSelf) is a human message, not a customer's",
        rows[1]['sender_type'] == 'human',
        rows[1],
    )
    check(
        'every imported message carries lich_su',
        all((m.get('metadata') or {}).get('lich_su') for m in rows),
        rows,
    )
    check(
        "the chat's last message is the newest one",
        u1.get('last_message', '').startswith('Em lấy 2 chai'),
        u1,
    )


def group_trimming():
    # A group with messages gets older ones and is then trimmed: the oldest (imported) go first.
    record_in_g2('Nhóm: tin mới', 'g2-new', time.time())
    first = conversations.first_order('zalo_personal', ACCOUNT, 'g2')
    for offset, (msg_id, text) in enumerate([('g2-a', 'Nhóm: cũ 1'), ('g2-b', 'Nhóm: cũ 2')]):
        record_in_g2(
            text,
            msg_id,
            time.time() - 3600 + offset,
            dem_chua_doc=False,
            late=True,
            seq=first['key'] - (2 - offset),
        )
    g2_id = int(chats_by_thread()['g2']['id'])
    check(
        'group g2 is in the right order before trimming',
        texts(g2_id) == ['Nhóm: cũ 1', 'Nhóm: cũ 2', 'Nhóm: tin mới'],
    )
    removed = trim_group(g2_id, 2)
    check(
        'trimming to 2 removes the oldest message, not the new one with the smaller id',
        removed == 1 and texts(g2_id) == ['Nhóm: cũ 2', 'Nhóm: tin mới'],
    )
    first = conversations.first_order('zalo_personal', ACCOUNT, 'g2')
    record_in_g2(
        'Nhóm: cũ 0',
        'g2-0',
        time.time() - 7200,
        dem_chua_doc=False,
        late=True,
        seq=first['key'] - 1000,
    )
    check(
        'an imported message may have a negative order',
        conversations.first_order('zalo_personal', ACCOUNT, 'g2')['key'] < 0,
    )
    check(
        'a group below the limit loses nothing, negative orders included',
        trim_group(g2_id, 5) == 0,
    )


first_import()
chats = chats_by_thread()
u1 = chats.get('u1') or {}
check(
    'CANARY: imported messages are NOT counted as unread', int(u1.get('unread_count') or 0) == 0, u1
)
check("chat u1 is titled with the customer's name", u1.get('title') == 'Khách A', u1)
check(
    'group g1 is stored as a group',
    (chats.get('g1') or {}).get('chat_type') == 'group',
    chats.get('g1'),
)
existing_chat_u2(chats)
new_chat_u1(u1)

# ---- 2. Pressing again adds nothing (the chats now have messages)
again = run_import()
check(
    'a second press imports nothing more',
    again.get('ok') and again.get('so_tin') == 0 and again.get('so_cuoc_chat') == 0,
    again,
)

group_trimming()

# ---- 3. The cap on the number of messages
zc.NHAP_TOI_DA = 3
capped = run_import()
check('hitting the cap reports het_tran', capped.get('het_tran') is True, capped)
zc.NHAP_TOI_DA = 5000

# ---- 4. An older MCP without the history tool is reported, not raised
mcp_broken['v'] = True
broken = run_import()
check(
    'an MCP without zalo_search_history returns a clear error',
    not broken.get('ok') and 'naota-zalo' in (broken.get('loi') or ''),
    broken,
)
mcp_broken['v'] = False

missing = run_import('khong-co')
check(
    'an account no longer on the Connections page gives an error',
    not missing.get('ok') and missing.get('loi'),
    missing,
)

# ---- 5. Never two imports at once
zc._DANG_NHAP.add(ACCOUNT)
overlapping = run_import()
zc._DANG_NHAP.discard(ACCOUNT)
check(
    'a second press during an import is reported and does not run',
    not overlapping.get('ok'),
    overlapping,
)

check('no em dash', chr(0x2014) not in open(__file__, encoding='utf-8').read())

print()
if failures:
    print(f'{len(failures)} FAIL: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
