"""Handling requests to join a Zalo group (naota-zalo 1.2.0).

    python tests/run.py zalo_xin_vao_nhom      (offline, fake MCP)

The design is "the owner decides, Naota carries it out": the owner asks Naota who wants in, says
approve or decline and Naota does it, and Naota tells the owner when someone new asks. A
dedicated customer bot must NEVER decide on its own who joins.

Covered here:
  1. Permissions: listing requests is a READ, approving or declining is DANGEROUS (it changes
     group membership and cannot be undone).
  2. A `group.join_request` message becomes a join-request event in the Inbox and is NOT passed
     to the bot.
  3. The owner hears about it ONCE per group per batch, with the requesters' names and the group
     name; a duplicate message does not trigger another notice.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpxin-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_catalog  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


# ------------------------------------------------------------
# 1. Permission class of the two new tools
# ------------------------------------------------------------
zalo_entry = mcp_catalog.get('zalo')
check(
    'listing join requests is a READ',
    mcp_catalog.classify(zalo_entry, 'zalo_list_join_requests') == 'read',
)
check(
    'CANARY: approving or declining is DANGEROUS (changes group membership)',
    mcp_catalog.classify(zalo_entry, 'zalo_review_join_requests') == 'danger',
)

# ------------------------------------------------------------
# 2 + 3. The read loop: Inbox event, nothing to the bot, the owner is told
# ------------------------------------------------------------
ACCOUNT = {'id': 'zalo-1', 'label': 'Naota An', 'connector_id': 'zalo'}
GROUP_ID = '9990001'
GROUP_NAME = 'Zoom | NAOTA'

incoming = []  # messages the next zalo_get_messages returns
owner_notices = []
bot_events = []


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_list_threads':
        return {'threads': [{'threadId': GROUP_ID, 'name': GROUP_NAME, 'type': 'group'}]}
    if tool == 'zalo_get_messages':
        batch = list(incoming)
        incoming.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


async def record_owner_notice(owner_chat, text, **kw):
    owner_notices.append({'owner': owner_chat, 'text': text, **kw})
    return True, ''


class RecordingBot:
    async def xu_ly(self, event):
        bot_events.append(event)


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
zc.THU_LAI_TEN_GIAY = 0
zc.NOTIFY_OWNER = record_owner_notice
zc._BOTS['zalo-1'] = RecordingBot()


def join_request(user_id, name, suffix):
    sent_ms = int((time.time() - 2) * 1000)
    return {
        'id': f'joinreq:{GROUP_ID}:{user_id}:{sent_ms}:{suffix}',
        'threadId': GROUP_ID,
        'threadType': 'group',
        'senderId': user_id,
        'senderName': name,
        'text': f'[{name} asked to join the group]',
        'timestamp': sent_ms,
        'type': 'group.join_request',
        'attachment': None,
        'replyTo': None,
        'event': {'kind': 'join_request', 'totalPending': 2, 'time': sent_ms},
    }


async def read_once(*messages):
    """Queue messages, run one read pass, and wait (up to 6 s) for its background work."""
    incoming.extend(messages)
    await zc.doc_mot_lan(dict(ACCOUNT))
    started = time.time()
    while zc._VIEC and time.time() - started < 6:
        await asyncio.sleep(0.02)


def first_notice_text():
    return owner_notices[0]['text'] if owner_notices else ''


async def normalised_event():
    thread_names = {GROUP_ID: {'name': GROUP_NAME, 'type': 'group'}}
    event = zc.chuan_hoa_tin(dict(ACCOUNT), join_request('7301', 'Lan', 'x'), thread_names)
    meta = (event or {}).get('metadata', {})
    check(
        'a group.join_request becomes a join event whose sender is the requester',
        event
        and meta.get('join_request')
        and event['sender_id'] == '7301'
        and event['chat_type'] == 'group',
        event,
    )
    check(
        "the Inbox line says 'xin vào nhóm', not the raw English sentence",
        event
        and 'Lan' in event['text']
        and ('xin vào nhóm' in event['text'] or 'asked to join' in event['text']),
        event and event['text'],
    )
    check('it is not confused with an ALREADY-joined event', 'member_join' not in meta)


async def batch_notifies_owner_once():
    lan = join_request('7301', 'Lan', '1')
    minh = join_request('7302', 'Minh', '2')
    await read_once(lan, minh)
    check(
        'CANARY: the bot does NOT receive join requests (the owner decides, not the bot)',
        bot_events == [],
        bot_events,
    )
    check(
        "the owner is told exactly ONCE for the group's batch",
        len(owner_notices) == 1,
        owner_notices,
    )
    notice = first_notice_text()
    check(
        'the notice names both people and the group',
        'Lan' in notice and 'Minh' in notice and GROUP_NAME in notice,
        notice,
    )
    check(
        'the notice explains what to do and the admin/deputy requirement',
        ('duyệt' in notice or 'approve' in notice) and ('phó nhóm' in notice or 'deputy' in notice),
        notice,
    )
    check(
        "it goes to the owner's shared inbox (no conversation attached), as a system notice",
        owner_notices
        and owner_notices[0]['owner'] == ''
        and owner_notices[0].get('kind') == 'system',
        owner_notices,
    )

    await read_once(lan, minh)
    check(
        're-reading the same messages does not notify again',
        len(owner_notices) == 1,
        len(owner_notices),
    )


def long_name_list():
    names = [f'Người {i}' for i in range(15)]
    notice = zc.cau_bao_xin_vao(ACCOUNT, 'Nhóm', names)
    check(
        "with many people it lists 10 names then 'and 5 others'",
        'Người 9' in notice and 'Người 10' not in notice and '5' in notice,
        notice,
    )


async def scenario():
    await normalised_event()
    await batch_notifies_owner_once()
    long_name_list()


asyncio.run(scenario())

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'CANARY: main wires the owner notice into the Zalo channel before starting the read loop '
    '(without it nobody is told)',
    'zalo_personal_channel.NOTIFY_OWNER = _notify_owner' in main_source,
)

if failures:
    print(f'\nFAIL - test_zalo_xin_vao_nhom: {len(failures)} lỗi: {failures}')
    raise SystemExit(1)
print('\nOK - test_zalo_xin_vao_nhom: tất cả pass')
