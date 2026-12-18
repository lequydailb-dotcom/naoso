"""The REAL argument names of the zalo-agent-cli 1.6.2 MCP tools that Naota calls.

    python tests/run.py zalo_mcp_khuon      (offline, fake MCP)

The bug: the bot answered in a Zalo group, the reply showed up in the Inbox, yet it never
reached the group, while private chats were fine. Reading the MCP source at tag v1.6.2
(src/mcp/mcp-tools.js, message-buffer.js) showed that both mcp-guide.md and Naota's code
disagreed with what the MCP actually reads:

  - `zalo_send_message` reads `threadType` (0 = private, the default; 1 = group), NOT `type`.
    Unknown keys are silently ignored, so every group message went out as a private one and
    Zalo could not deliver it.
  - `zalo_get_messages` reads `since` (an INTEGER, the buffer's global sequence number) and
    `limit` (1..100); there is no `cursor` argument. It returns the OLDEST messages first, at most
    `limit`, plus `cursor` (a number, the batch's last message) and `hasMore`. Naota passed
    `cursor`, so every read got the 100 oldest messages again; with the buffer holding up to 500
    messages per chat for 2 hours, an account in several busy groups would never reach new ones.
  - That sequence restarts from zero whenever the MCP process starts, so an old `since` kept
    across a restart skips new messages. Hence `since` lives only in memory and is tied to the
    MCP SESSION number (`mcp_client.pool.epoch`).
  - `zalo_list_threads` returns `threadType` ("group" | "dm" | "unknown") and `name` (may be null).

The general lesson: a misspelled MCP argument raises no error, it is just dropped, so this kind
of bug is only caught by a test asserting the real key NAMES, never by "the call did not fail".
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpkhuon-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_log  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import mcp_client  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as channel  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


ACCOUNT = {'id': 'zk-1', 'label': 'Naota An', 'connector_id': 'zalo'}
GROUP_ID = '5550001'
calls = []  # (tool, args) in order
tool_handlers = {}  # tool name -> function producing the fake result


async def fake_mcp(conn, tool, args):
    calls.append((tool, dict(args or {})))
    handler = tool_handlers.get(tool)
    return handler(args or {}) if handler else {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
zc.THU_LAI_TEN_GIAY = 0


def args_for(tool):
    return [args for name, args in calls if name == tool]


def read_once():
    return asyncio.run(zc.doc_mot_lan(dict(ACCOUNT)))


def fresh_read():
    calls.clear()
    return read_once()


# ------------------------------------------------------------
# 1. Sending: the chat-kind key is `threadType`
# ------------------------------------------------------------
tool_handlers['zalo_send_message'] = lambda a: {'success': True, 'messageId': 'm1'}


async def send_to_group_and_person():
    group_ok, _ = await channel.gui({'id': 'zk-1'}, GROUP_ID, 'Chào cả nhóm', 'group')
    private_ok, _ = await channel.gui({'id': 'zk-1'}, '5550002', 'Chào bạn', 'private')
    return group_ok, private_ok


group_ok, private_ok = asyncio.run(send_to_group_and_person())
group_send, private_send = args_for('zalo_send_message')[:2]
check('sending to a group and to a person both report success', group_ok and private_ok)
check(
    'CANARY: the group send carries `threadType`=1 (the key the MCP really reads, not `type`)',
    group_send.get('threadType') == 1,
    group_send,
)
check('the private send carries `threadType`=0', private_send.get('threadType') == 0, private_send)
check(
    'it still includes `type` as mcp-guide documents, for MCP builds reading that key (unknown keys are ignored)',
    group_send.get('type') == 1 and private_send.get('type') == 0,
)
check(
    'chat id and text are passed through untouched',
    group_send['threadId'] == GROUP_ID and group_send['text'] == 'Chào cả nhóm',
)

# ------------------------------------------------------------
# 2. Reading: `since` is an integer tied to the MCP session, never `cursor`
# ------------------------------------------------------------
session_epoch = {'value': 1}
zc._epoch = lambda conn: session_epoch['value']
buffered = []  # (sequence number, message) held by the fake MCP


def buffered_message(n, thread=GROUP_ID):
    return {
        'id': f'k{n}',
        'threadId': thread,
        'text': f'tin {n}',
        'from': '7770001',
        'ts': int(time.time()),
        'threadType': 'group',
    }


def fill_buffer(entries):
    buffered[:] = entries


def mcp_get_messages(args):
    """Behave like the real MCP: only sequence > since, oldest first, at most `limit`."""
    since = int(args.get('since') or 0)
    newer = [(seq, msg) for seq, msg in buffered if seq > since]
    batch = newer[: int(args.get('limit') or 100)]
    return {
        'messages': [msg for _, msg in batch],
        'cursor': batch[-1][0] if batch else since,
        'hasMore': len(newer) > len(batch),
    }


tool_handlers['zalo_get_messages'] = mcp_get_messages
tool_handlers['zalo_list_threads'] = lambda a: {
    'threads': [{'threadId': GROUP_ID, 'name': 'Lớp NAOTA', 'threadType': 'group'}]
}

fill_buffer([(n, buffered_message(n)) for n in (1, 2, 3)])
fresh_read()
first_read = args_for('zalo_get_messages')[0]
check(
    'the first read sends NO since (we do not know our place in the buffer yet)',
    'since' not in first_read,
    first_read,
)
check(
    'the `cursor` key is NEVER sent (the MCP has no such key)',
    all('cursor' not in a for a in args_for('zalo_get_messages')),
)
check(
    'the batch limit stays within what the MCP accepts (1..100)',
    all(1 <= a.get('limit', 100) <= 100 for a in args_for('zalo_get_messages')),
)

buffered.append((4, buffered_message(4)))
result = fresh_read()
second_read = args_for('zalo_get_messages')[0]
check(
    "the second read sends `since` = the previous batch's last sequence, as an INTEGER",
    second_read.get('since') == 3 and isinstance(second_read['since'], int),
    second_read,
)
check(
    'only the new message comes back (the 3 old ones are not reread)',
    result['moi'] == 1 and result['trung'] == 0,
    result,
)

# The MCP session restarted: numbering starts again at 1, so the old since would skip new messages.
session_epoch['value'] = 2
fill_buffer([(1, buffered_message(11)), (2, buffered_message(12))])  # new process, new buffer
result = fresh_read()
after_restart = args_for('zalo_get_messages')[0]
check(
    'CANARY: a changed MCP session drops the old since (otherwise new messages are skipped)',
    'since' not in after_restart and result['moi'] == 2,
    (after_restart, result),
)

# The session changes DURING the call (the process died and came back mid-read): start over.
normal_get_messages = tool_handlers['zalo_get_messages']
mid_call_attempts = 0


def session_restarts_mid_call(args):
    global mid_call_attempts
    mid_call_attempts += 1
    if mid_call_attempts == 1:
        session_epoch['value'] = 3  # the session is rebuilt while this read is running
        return {'messages': [], 'cursor': int(args.get('since') or 0), 'hasMore': False}
    return normal_get_messages(args)


tool_handlers['zalo_get_messages'] = session_restarts_mid_call
fill_buffer([(1, buffered_message(21)), (2, buffered_message(22))])
result = fresh_read()
reads = args_for('zalo_get_messages')
check(
    'a session change mid-call rereads from the start in the same pass, losing nothing',
    len(reads) == 2 and 'since' not in reads[1] and result['moi'] == 2,
    (reads, result),
)
tool_handlers['zalo_get_messages'] = normal_get_messages

# hasMore: a full batch is followed up IMMEDIATELY in the same pass, not on the next 20 s tick.
session_epoch['value'] = 4
fill_buffer([(n, buffered_message(100 + n)) for n in range(1, 251)])
zc.LIMIT = 100
result = fresh_read()
reads = args_for('zalo_get_messages')
check(
    'a 250-message buffer: three batches read back to back in one pass',
    len(reads) == 3 and result['moi'] == 250,
    (len(reads), result),
)
check(
    "each later batch uses since = the previous batch's cursor",
    reads[1].get('since') == 100 and reads[2].get('since') == 200,
    reads,
)

# A non-numeric cursor (the documented shape is a string) is NOT used: safer than guessing.
session_epoch['value'] = 5
tool_handlers['zalo_get_messages'] = lambda a: {
    'messages': [buffered_message(900)],
    'nextCursor': 'cursor_abc',
    'hasMore': False,
}
read_once()
fresh_read()
check(
    'a text cursor means the next read still sends no since',
    'since' not in args_for('zalo_get_messages')[0],
)
tool_handlers['zalo_get_messages'] = mcp_get_messages

# ------------------------------------------------------------
# 3. `SessionPool.epoch`: the session number changes when a session is rebuilt
# ------------------------------------------------------------
pool = mcp_client.SessionPool()
http_spec = {
    'key': 'epoch-test',
    'transport': 'http',
    'url': 'http://127.0.0.1:9/mcp',
}  # no network
check('no session yet: epoch is 0', pool.epoch(http_spec) == 0)
pool._get(http_spec)
first_epoch = pool.epoch(http_spec)
check('with a session: epoch > 0', first_epoch > 0)
check('same session: epoch unchanged', pool.epoch(http_spec) == first_epoch)
pool.invalidate('epoch-test')
pool._get(http_spec)
check(
    'a rebuilt session gets a DIFFERENT epoch (numbers are never reused)',
    pool.epoch(http_spec) not in (0, first_epoch),
)

# ------------------------------------------------------------
# 4. Group names: an unknown chat (even one whose messages carry threadType) refreshes the names
# ------------------------------------------------------------
# A freshly joined group is missing from the name table (refreshed every 5 minutes), so the chat
# has no title and the Inbox borrows the FIRST SENDER's name for it (the "Test Bot Zalo" group
# showed up under the name of whoever wrote first).
NEW_GROUP_ID = '5559000'
UNLISTED_GROUP_ID = '5559111'
session_epoch['value'] = 6
zc._TT.clear()
tool_handlers['zalo_list_threads'] = lambda a: {
    'threads': [{'threadId': GROUP_ID, 'name': 'Lớp NAOTA', 'threadType': 'group'}]
}
fill_buffer([(1, buffered_message(31))])
read_once()  # first load of the name table
tool_handlers['zalo_list_threads'] = lambda a: {
    'threads': [
        {'threadId': GROUP_ID, 'name': 'Lớp NAOTA', 'threadType': 'group'},
        {'threadId': NEW_GROUP_ID, 'name': 'Test Bot Zalo', 'threadType': 'group'},
    ]
}
fill_buffer(
    [(1, buffered_message(32, NEW_GROUP_ID))]
)  # has threadType, but the chat is not in the table
session_epoch['value'] = 7
fresh_read()
check(
    'a message from an unknown chat: the name table is asked again AT ONCE, threadType or not',
    len(args_for('zalo_list_threads')) >= 1,
)
with conversations._conn() as db:
    titles = [
        row[0]
        for row in db.execute(
            "SELECT title FROM conversations WHERE external_chat_id='5559000'"
        ).fetchall()
    ]
check(
    'the new group chat carries the GROUP NAME, not the sender name',
    titles == ['Test Bot Zalo'],
    titles,
)

# A chat that never shows up in the table: do not ask again on every 20 s tick.
fill_buffer([(1, buffered_message(33, UNLISTED_GROUP_ID))])
session_epoch['value'] = 8
fresh_read()
list_calls_before = len(args_for('zalo_list_threads'))
fill_buffer([(1, buffered_message(34, UNLISTED_GROUP_ID))])
session_epoch['value'] = 9
read_once()
check(
    'a chat still absent from the table is NOT asked about repeatedly (the last attempt is remembered)',
    len(args_for('zalo_list_threads')) == list_calls_before,
    (list_calls_before, len(args_for('zalo_list_threads'))),
)

# The name table reads `threadType` (the real key), not only `type` (the documented shape).
name_table = asyncio.run(zc._nap_ten(dict(ACCOUNT), {}, cuong_buc=True))
check(
    "the name table spots a group through list_threads' `threadType`",
    (name_table.get(NEW_GROUP_ID) or {}).get('type') == 'group',
    name_table,
)

# Inbox: a group with no known name must not borrow the sender's name.
inbox_list = conversations.danh_sach(channel='zalo_personal')
unlisted = [c for c in inbox_list if c.get('external_chat_id') == UNLISTED_GROUP_ID]
check(
    "a group whose name is still unknown shows as 'Nhóm …<id tail>', never a sender's name",
    unlisted and unlisted[0]['title'].startswith('Nhóm') and unlisted[0]['title'].endswith('9111'),
    [c['title'] for c in inbox_list],
)

# ------------------------------------------------------------
# 5. A failed send must leave a trace in the bot log (it used to flash by for a few seconds)
# ------------------------------------------------------------
bot_id, _create_error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'account_ids': ['zk-1'],
        'muc_quyen': 'suggest',
        'groups': GROUP_ID,
        'reply_when': 'mention',
    }
)


def refuse_send(args):
    raise RuntimeError('Zalo từ chối gửi vào nhóm')


tool_handlers['zalo_send_message'] = refuse_send


async def send_through_transport():
    transport = channel.Transport(
        'zk-1', '', None, cfg_fn=lambda: chatbot_store.get_bot(bot_id) or {}
    )
    await transport._gui(GROUP_ID, 'Dạ em đây ạ', 'group')


asyncio.run(send_through_transport())
log_rows = chatbot_log.doc(bot_id, 10)
check(
    'a failed Zalo send is logged in the bot log with the real reason',
    log_rows and 'Gửi Zalo lỗi' in log_rows[0]['loi'] and 'từ chối' in log_rows[0]['loi'],
    log_rows[:1],
)
check(
    'together with the intended reply, so the owner knows what the bot said that never arrived',
    log_rows and log_rows[0]['dap'] == 'Dạ em đây ạ' and log_rows[0]['chat_id'] == GROUP_ID,
    log_rows[:1],
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
