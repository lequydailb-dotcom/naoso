"""Sending to another chat: the model learns sent, failed or unknown, and the bot repeats only that.

Run alone: python tests/run.py send_receipt   (no network; the MCP and the engine are fakes)

The report behind it: a customer bot told a customer the details "were not passed on
successfully", yet nothing showed that any send had failed, and the same send from the owner's
chat worked. What is held in place here:
  1. `send_receipt.outcome`. A message id or a success flag means `sent`. An error, or
     `success: false`, means `failed` with the reason. A timeout means `unknown`, since the
     message may have gone out. A result that proves nothing either way is `unknown` too.
  2. The hub path (`mcp_hub._guard` plus `add_send_receipts`). When a model reads the result of a
     Zalo send it finds a DELIVERY line under it; internal callers get the tool's plain result;
     read tools and "typing..." get no line. A plugin tool that sends
     (`plugins_host._make_call`) gets the line as well.
  3. Bots at "Can write" or "Full power" carry the rule in their prompt: say it failed only after
     `failed`, say it went through only after `sent`. Bots with no send tools do not.
  4. After a bot turn that passed something on, each outcome is stored with the reply in the
     inbox so the owner can see it.
"""

from _paths import ROOT  # noqa: E402
import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from tempfile import mkdtemp
from time import time as now

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-send-receipt-')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import plugins_host  # noqa: E402
import send_receipt  # noqa: E402
import tool_result_shaper  # noqa: E402
import turn_context  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:400]}]' if detail and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


ZALO_OK = '{"success": true, "messageId": "8567678366792"}'
ZALO_REFUSED = 'ERROR: Zalo refused the message'

# Part 1: classifying the result of a single send
verdict = send_receipt.outcome(ZALO_OK)
check(
    'a message id is a sent message',
    verdict['status'] == 'sent' and verdict['message_id'] == '8567678366792',
    verdict,
)
verdict = send_receipt.outcome('{"ok": true, "result": {"message_id": 42}}')
check(
    'a nested message id (Telegram) is a sent message',
    verdict['status'] == 'sent' and verdict['message_id'] == '42',
    verdict,
)
verdict = send_receipt.outcome('{"success": false, "error": "Người nhận đã chặn tin nhắn"}')
check(
    "success: false is a failure with the tool's reason",
    verdict['status'] == 'failed' and 'chặn' in verdict['reason'],
    verdict,
)
verdict = send_receipt.outcome(ZALO_REFUSED)
check(
    'an error is a failure with its reason',
    verdict['status'] == 'failed' and verdict['reason'] == 'Zalo refused the message',
    verdict,
)
for label, raw, status in (
    (
        'a timeout is unknown, never a failure',
        'ERROR: gọi tool lỗi: TimeoutError: tool không phản hồi sau 120s',
        'unknown',
    ),
    (
        'a timeout the tool reports is unknown too',
        '{"success": false, "error": "Request timed out"}',
        'unknown',
    ),
    (
        'success without the message id Zalo gives is not a sent message',
        '{"success": true, "messageId": ""}',
        'failed',
    ),
    ('a result that proves nothing is unknown', 'Message queued', 'unknown'),
):
    verdict = send_receipt.outcome(raw)
    check(label, verdict['status'] == status, verdict)

line = send_receipt.line
check(
    'the lines say what happened',
    line({'status': 'sent', 'message_id': '9'}) == 'DELIVERY: sent - message id 9.'
    and line({'status': 'failed', 'reason': 'blocked'}).startswith('DELIVERY: failed - blocked.')
    and 'do not report it as failed' in line({'status': 'unknown', 'reason': 'timeout'}),
)
SENDERS = ('zalo_send_message', 'zalo_send_image', 'send_email', 'sendMessage', 'forward_message')
NOT_SENDERS = ('zalo_send_typing', 'zalo_get_history', 'sender_info', 'zalo_list_threads')
check(
    'send tools are known by the words of their name',
    all(map(send_receipt.is_send_tool, SENDERS))
    and not any(map(send_receipt.is_send_tool, NOT_SENDERS)),
)

# Part 2: the same results seen through the hub and through the plugin host
CONN = {'id': 'zalo-1', 'label': 'Shop', 'connector_id': 'zalo', 'perm': 'full'}
upstream = {'reply': ZALO_OK}


async def fake_call_route(route, fn, args):
    return upstream['reply']


mcp_client.call_route = fake_call_route


async def fake_read(args):
    return '{"messages": []}'


def route_entry(tool, effect, call):
    return {'call': call, 'conn': dict(CONN), 'tool': tool, 'effect': effect}


def hub_route():
    guarded = mcp_hub._guard(
        {'conn': dict(CONN), 'tool': 'zalo_send_message', 'spec': {'key': 'zalo-1'}},
        'zalo__zalo_send_message',
        'full',
    )
    table = {
        'zalo__zalo_send_message': route_entry('zalo_send_message', 'danger', guarded),
        'zalo__zalo_get_history': route_entry('zalo_get_history', 'read', fake_read),
        'zalo__zalo_send_typing': route_entry('zalo_send_typing', 'write', fake_read),
    }
    return mcp_hub.add_send_receipts(table)


def as_model(table, fn, args):
    """Call a route the way an engine does, inside the model-facing result shaper."""

    async def go():
        with tool_result_shaper.for_model():
            return await table[fn]['call'](args)

    return asyncio.run(go())


hub = hub_route()
SEND = 'zalo__zalo_send_message'
message = {'threadId': 'staff-1', 'threadType': 0, 'text': 'Khách Lan 0901 cần gọi lại'}
seen = as_model(hub, SEND, message)
check(
    "a model reading a Zalo send gets the tool's result and the DELIVERY line",
    seen.startswith('{"success": true')
    and seen.endswith('DELIVERY: sent - message id 8567678366792.'),
    seen,
)
upstream['reply'] = ZALO_REFUSED
seen = as_model(hub, SEND, message)
check(
    'a refused send still starts with ERROR and says failed',
    seen.startswith('ERROR:')
    and 'DELIVERY: failed - Zalo refused the message. Nothing was delivered.' in seen,
    seen,
)
upstream['reply'] = 'ERROR: gọi tool lỗi: ReadTimeout: '
seen = as_model(hub, SEND, message)
check('a send that timed out says unknown', 'DELIVERY: unknown' in seen, seen)
upstream['reply'] = '{"success": true, "messageId": "1"}'
plain = asyncio.run(hub[SEND]['call'](message))
check("an internal caller gets the tool's own result", plain == upstream['reply'], plain)
check(
    'a read tool and typing get no line',
    'DELIVERY' not in as_model(hub, 'zalo__zalo_get_history', {})
    and 'DELIVERY' not in as_model(hub, 'zalo__zalo_send_typing', {'threadId': 'x'}),
)


def broken_image_send(args, ctx):
    return {'success': False, 'error': 'file not found'}


plugin_call = plugins_host._make_call(
    {'name': 'zalo_send_image', 'handler': broken_image_send, 'min_mode': 'full'}, None, 'full'
)
plugin_table = {
    'zalo_send_image': {'call': plugin_call, 'source_type': 'plugin', 'effect': 'danger'}
}
mcp_hub.add_send_receipts(plugin_table)
seen = as_model(plugin_table, 'zalo_send_image', {'threadId': 'staff-1', 'paths': ['a.png']})
check(
    'a plugin tool that sends says failed with its reason',
    'DELIVERY: failed - file not found.' in seen,
    seen,
)

# Part 3: the rule in a bot's prompt, by permission level
BRAIN = Path(mkdtemp(prefix='brain-send-receipt-'))
live = {'hub': hub_route()}
bot_says = {'text': 'Dạ em đã chuyển thông tin cho bộ phận chăm sóc ạ.'}


async def bot_engine(text, meta, progress, channel=None, bot=None):
    # Like main._tg_answer: the turn records the bot and the chat, then the model sends twice,
    # once to a staff member who gets it and once to one whose Zalo refuses.
    turn = turn_context.from_meta(channel, meta, la_chu=False)
    turn['bot_id'] = str(bot['id'])
    token = turn_context.bind(turn)
    try:
        send = live['hub'][SEND]['call']
        with tool_result_shaper.for_model():
            for staff, reply in (('staff-1', ZALO_OK), ('staff-2', ZALO_REFUSED)):
                upstream['reply'] = reply
                await send({'threadId': staff, 'threadType': 0, 'text': 'Khách Lan cần gọi lại'})
    finally:
        turn_context.reset(token)
    return {'text': bot_says['text'], 'files': []}


chatbot_runtime.wire(
    answer=bot_engine,
    brain_root=lambda b: str(BRAIN),
    read_agent=lambda br, slug: ({'name': 'Vân Anh', 'role': 'CSKH'}, 'Trả lời ngắn.'),
    session_probe=lambda key: ('sid', 0),
    session_undo=lambda key, keep: None,
)
for level, expected in (('full', True), ('auto', True), ('read_docs', False), ('suggest', False)):
    prompt = chatbot_runtime.build_bot_prompt(
        {'name': 'Vân Anh', 'muc_quyen': level, 'agent': {'slug': 'cskh'}}
    )
    check(
        f"the send rule is in the prompt at '{level}': {expected}",
        ('DELIVERY: failed' in prompt) is expected,
        prompt[-600:],
    )

# Part 4: outcomes saved with the conversation in the inbox
bot_id, problem = chatbot_store.create_bot(
    {
        'name': 'Vân Anh',
        'agent_slug': 'cskh',
        'brain': 'b',
        'muc_quyen': 'suggest',
        'audience': 'all',
        'xac_nhan_rui_ro': True,
    }
)
check('(setup) bot created', bool(bot_id) and not problem, problem)
answer = chatbot_runtime._make_answer_fn(bot_id)
base_meta = {
    'chat_id': 'cust-1',
    'chat_type': 'private',
    'user_id': 'cust-1',
    'user_name': 'Lan',
    'message_id': 'm1',
    'account_id': 'zl-1',
    'platform': 'zalo_personal',
    '_kenh': 'zalo_personal',
}
ASK = 'Em chuyển giúp chị số này cho bên chăm sóc nhé'


def recent(chat):
    return conversations.tin_gan_day('zalo_personal', 'zl-1', chat, 10)


def sends_on(rows):
    if not rows:
        return []
    return json.loads(rows[-1].get('metadata_json') or '{}').get('sends') or []


started = now()
result = asyncio.run(answer(ASK, base_meta))
check('the reply goes out', 'đã chuyển' in (result.get('text') or ''), result)
stored = sends_on([row for row in recent('cust-1') if row.get('sender_type') == 'ai'])
check(
    'the reply in the inbox carries what was passed on and how',
    [(s['status'], s['to'], s['message_id']) for s in stored]
    == [('sent', 'staff-1', '8567678366792'), ('failed', 'staff-2', '')]
    and stored[1]['reason'] == 'Zalo refused the message',
    stored,
)
check('...and the record is used once', send_receipt.take(bot_id, 'cust-1', started) == [])

# A turn can also end with no bot message at all: a hand-off to the owner, or staying quiet. The
# outcomes then go on the customer message that was answered, and the record is still used up.
for chat, reply in (
    ('cust-2', '<!-- NAOTA_NEED_HUMAN: Khách Lan cần gọi lại -->'),
    ('cust-3', '[IM_LANG]'),
):
    bot_says['text'] = reply
    tag = reply[:12]
    started = now()
    result = asyncio.run(
        answer(ASK, dict(base_meta, chat_id=chat, user_id=chat, message_id='m-' + chat))
    )
    rows = recent(chat)
    stored = sends_on([row for row in rows if row.get('sender_type') == 'customer'])
    check(
        f'silent turn ({tag}): nothing sent, no bot message',
        result.get('im_lang') is True and not any(row.get('sender_type') == 'ai' for row in rows),
        (result, rows),
    )
    check(
        f"silent turn ({tag}): the customer's message carries what was passed on",
        [(s['status'], s['to']) for s in stored] == [('sent', 'staff-1'), ('failed', 'staff-2')],
        stored,
    )
    check(
        f'silent turn ({tag}): the record is used once',
        send_receipt.take(bot_id, chat, started) == [],
    )
bot_says['text'] = 'Dạ em đã chuyển thông tin cho bộ phận chăm sóc ạ.'

inbox_js = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
check('the inbox draws the outcomes', 'metadata.sends' in inbox_js and 'SEND_OUTCOME' in inbox_js)
check(
    "...on any message that carries them, not only the bot's",
    'sender_type === "ai" && t.metadata && t.metadata.sends' not in inbox_js,
)
for lang in ('vi', 'en'):
    strings = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    check(
        f'the outcome texts exist in {lang}',
        all(key in strings for key in ('ht.send_sent', 'ht.send_failed', 'ht.send_unknown')),
    )

if failures:
    print(f'\nFAILED ({len(failures)})')
    sys.exit(1)
print('\nALL PASS')
