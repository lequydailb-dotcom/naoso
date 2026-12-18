"""Personal Zalo: "đang soạn tin" in groups once the bot has chosen to reply, plus a sturdier
private-chat indicator.

    python tests/run.py zalo_group_typing      (no network, fake MCP, fake engine)

Asked for by a company using the bot as an advisor in its Zalo group: the indicator only ever
appeared in private chats, so the group stared at nothing for 20 to 30 seconds and assumed the bot
had not heard. Pinned down here:
  1. Groups: the indicator starts only when `chatbot_runtime` calls the channel's `_on_compose`
     hook, which happens after the reply-policy judge said reply and nobody has taken the chat
     over. A turn that ends silent never shows it.
  2. It keeps going until the reply has been SENT, not merely until the model stops writing.
  3. Each bot can turn it off (`group_typing`, on when never set); private chats ignore that switch.
  4. The hook never reaches the engine (it is a callable in meta), and a hook that raises never
     costs the turn.
  5. send_typing: only an MCP LACKING the tool mutes the account for an hour. A chat that refuses
     or a passing MCP error only ends the indicator for that turn (previously a single refusal
     turned typing off in every chat).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gtyping-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_reply_policy  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{str(detail)[:400]}]'))
    if not cond:
        failures.append(name)


ACCOUNT_ID = 'zalo-gt'
GROUP = '2000000001'
PERSON = '1000000001'
typing_log = []  # (monotonic time, args) per zalo_send_typing call
sent_replies = []  # (thread, text, chat_type, typing count at send start, typing count at end)
typing_mode = {'value': 'ok'}  # ok | refused | timeout | missing


async def fake_mcp(conn, tool, args):
    if tool != 'zalo_send_typing':
        return {}
    typing_log.append((time.monotonic(), dict(args)))
    mode = typing_mode['value']
    if mode == 'missing':
        raise RuntimeError('Tool zalo_send_typing not found')
    if mode == 'timeout':
        raise RuntimeError('timeout after 30s')
    if mode == 'refused':
        return {'success': False, 'error': 'blocked'}
    return {'success': True}


zc.ket_noi_theo_id = (
    lambda cid: {'id': ACCOUNT_ID, 'label': 'Nick thử'} if cid == ACCOUNT_ID else None
)
zc._goi = fake_mcp
zp.TYPING_DELAY = 0
zp.TYPING_EVERY = 0.01


def start_fresh(mode='ok'):
    typing_log.clear()
    sent_replies.clear()
    zp._TYPING_OFF_UNTIL.clear()
    typing_mode['value'] = mode


def typing_once(chat_id, *chat_type):
    return asyncio.run(zp.send_typing(ACCOUNT_ID, chat_id, *chat_type))


def account_muted():
    return ACCOUNT_ID in zp._TYPING_OFF_UNTIL


# ------------------------------------------------------------
# 1. send_typing: what mutes the whole account and what does not
# ------------------------------------------------------------
start_fresh('refused')
check('a refusing chat: False for this call', typing_once(GROUP, 'group') is False)
check(
    'CANARY: one refusing chat does not mute the account',
    not account_muted(),
    zp._TYPING_OFF_UNTIL,
)
typing_mode['value'] = 'ok'
check('the next chat still gets its indicator', typing_once(PERSON, 'private') is True)

start_fresh('timeout')
check(
    'a passing MCP error: False, account not muted',
    typing_once(PERSON) is False and not account_muted(),
)

start_fresh('missing')
check(
    'an MCP without the tool mutes the account for TYPING_OFF',
    typing_once(PERSON) is False and zp._TYPING_OFF_UNTIL.get(ACCOUNT_ID, 0) > time.time() + 60,
)
typing_log.clear()
check('and is not asked again in the meantime', typing_once(PERSON) is False and not typing_log)

start_fresh()
typing_once(GROUP, 'group')
check(
    'a group is sent with threadType 1',
    typing_log and typing_log[0][1] == {'threadId': GROUP, 'threadType': 1},
    typing_log,
)


async def start_handle_twice():
    handle = zp.TypingHandle(ACCOUNT_ID, GROUP, 'group')
    handle.start(0)
    first_task = handle.task
    handle.start(0)
    reused = handle.task is first_task
    await asyncio.sleep(0.03)
    handle.stop()
    await asyncio.sleep(0)
    return reused, first_task.cancelled() or first_task.done()


start_fresh()
reused, stopped = asyncio.run(start_handle_twice())
check('starting TypingHandle twice runs a single loop, and stop ends it', reused and stopped)

# ------------------------------------------------------------
# 2. Transport: groups only after the hook, kept up until the reply is sent
# ------------------------------------------------------------
BOT_CONFIG = {'id': 'bot-gt', 'reply_when': 'always'}
engine_script = {'call_hook': True, 'out': {'text': 'Dạ em trả lời ạ', 'files': []}}
turn_metas = []


async def scripted_answer(text, meta, _progress):
    turn_metas.append(dict(meta))
    await asyncio.sleep(0.03)
    typing_before_hook = len(typing_log)
    if engine_script['call_hook'] and callable(meta.get('_on_compose')):
        meta['_on_compose']()
    engine_script['before_hook'] = typing_before_hook
    await asyncio.sleep(0.05)
    return engine_script['out']


def build_bot(config):
    transport = zp.Transport(ACCOUNT_ID, [], scripted_answer, cfg_fn=lambda: config)
    zc._BOTS[ACCOUNT_ID] = transport

    async def slow_send(thread, text, chat_type='private', meta=None, receipt_row=0):
        typing_at_start = len(typing_log)
        await asyncio.sleep(0.05)  # a slow send, the indicator has to keep going meanwhile
        sent_replies.append((thread, text, chat_type, typing_at_start, len(typing_log)))

    transport._gui = slow_send
    return transport


def group_message(text='cho em hỏi quy trình nghỉ phép', **overrides):
    event = {
        'chat_type': 'group',
        'message_type': 'text',
        'text': text,
        'external_chat_id': GROUP,
        'external_message_id': f'm{time.time_ns()}',
        'sender_id': PERSON,
        'sender_name': 'Lan',
        'sender_type': 'customer',
        'account_id': ACCOUNT_ID,
        'created_at': time.time(),
        'metadata': {},
    }
    event.update(overrides)
    return event


def private_message(text='cho em hỏi giá'):
    return group_message(text, chat_type='private', external_chat_id=PERSON)


def typing_kept_up_during_send():
    return sent_replies and sent_replies[0][4] > sent_replies[0][3]


def run_bot(config, event):
    turn_metas.clear()
    bot = build_bot(config)
    asyncio.run(bot.xu_ly(event))
    return bot


start_fresh()
bot = run_bot(dict(BOT_CONFIG), group_message())
group_typing_calls = [args for _, args in typing_log if args['threadType'] == 1]
check(
    '(setup) the group turn was answered and sent',
    len(sent_replies) == 1 and sent_replies[0][0] == GROUP,
    (sent_replies, bot.last_error),
)
check(
    'group: no indicator before the bot chose to reply',
    engine_script.get('before_hook') == 0,
    typing_log,
)
check(
    'group: indicator once the hook fired',
    group_typing_calls and group_typing_calls[0]['threadId'] == GROUP,
    typing_log,
)
check('group: kept repeating while the reply was sent', typing_kept_up_during_send(), sent_replies)
typing_after_send = len(typing_log)
asyncio.run(asyncio.sleep(0.05))
check(
    'group: stopped once the reply was out',
    len(typing_log) == typing_after_send,
    (typing_after_send, len(typing_log)),
)

start_fresh()
engine_script.update(call_hook=False, out={'text': '', 'files': [], 'im_lang': True})
run_bot(dict(BOT_CONFIG), group_message())
check(
    'CANARY group: a turn ending in silence never shows the indicator',
    not typing_log and not sent_replies,
    (typing_log, sent_replies),
)

start_fresh()
engine_script.update(call_hook=True, out={'text': 'Dạ em trả lời ạ', 'files': []})
run_bot(dict(BOT_CONFIG, group_typing=False), group_message())
check(
    'group_typing off: the turn gets no hook',
    turn_metas and '_on_compose' not in turn_metas[-1],
    turn_metas[-1:],
)
check(
    'group_typing off: no indicator in the group',
    not typing_log and len(sent_replies) == 1,
    typing_log,
)

start_fresh()
engine_script.update(call_hook=False, out={'text': 'Dạ giá 85.000đ ạ', 'files': []})
run_bot(dict(BOT_CONFIG, group_typing=False), private_message())
private_typing = [args for _, args in typing_log if args == {'threadId': PERSON, 'threadType': 0}]
check(
    'private: indicator from the start of the turn, regardless of the group switch',
    private_typing,
    typing_log,
)
check('private: the turn gets no hook', turn_metas and '_on_compose' not in turn_metas[-1])
check('private: still going while the reply was sent', typing_kept_up_during_send(), sent_replies)

# The stored setting, as read from the bot record.
group_typing_on = chatbot_store.group_typing_on
check(
    'group_typing left unset means on',
    group_typing_on({}) and group_typing_on({'group_typing': None}),
)
check(
    "False or '0' means off",
    not group_typing_on({'group_typing': False}) and not group_typing_on({'group_typing': '0'}),
)


def stored_switch(bot_id):
    return chatbot_store.get_bot(bot_id)['group_typing']


BOT_BASE = {'agent_slug': 'tro-ly', 'brain': 'b', 'channel': 'zalo_personal'}
bot_id, err = chatbot_store.create_bot({'name': 'Bot nhóm', **BOT_BASE})
check(
    'a new bot without the field: on',
    not err and chatbot_store.get_bot(bot_id).get('group_typing') is True,
    err,
)
SWITCH_UPDATES = [
    ('turned off from the form', {'group_typing': '0'}, False),
    ('saving another field leaves the switch alone', {'name': 'Bot nhóm 2'}, False),
    ('turned back on', {'group_typing': '1'}, True),
]
for label, update, expected in SWITCH_UPDATES:
    chatbot_store.update_bot(bot_id, update)
    check(label, stored_switch(bot_id) is expected)
off_bot_id, _ = chatbot_store.create_bot({'name': 'Bot tắt', **BOT_BASE, 'group_typing': '0'})
check('created with the switch off', stored_switch(off_bot_id) is False)

# ------------------------------------------------------------
# 3. chatbot_runtime: the hook fires after the gates and never reaches the engine
# ------------------------------------------------------------
brain_dir = Path(tempfile.mkdtemp(prefix='brain-gtyping-'))
engine_metas = []
hook_calls = []  # how many engine calls had happened when the hook fired


async def recording_engine(text, meta=None, progress=None, channel='', bot=None, **kw):
    engine_metas.append(dict(meta or {}))
    return {'text': 'Dạ em trả lời ạ.', 'files': []}


chatbot_runtime.wire(
    answer=recording_engine,
    brain_root=lambda b: str(brain_dir),
    read_agent=lambda br, slug: ({'name': 'Cố vấn', 'role': 'Trực nhóm'}, 'Luật riêng.'),
)
runtime_bot_id, err = chatbot_store.create_bot(
    {
        'name': 'Cố vấn',
        'agent_slug': 'co-van',
        'brain': 'b',
        'token': '1:x',
        'channel': 'zalo',
        'muc_quyen': 'suggest',
        'audience': 'all',
        'xac_nhan_rui_ro': True,
    }
)
check('(setup) runtime bot created', bool(runtime_bot_id) and not err, err)
answer_fn = chatbot_runtime._make_answer_fn(runtime_bot_id)


def run_turn(chat_type='group', **overrides):
    hook_calls.clear()
    engine_metas.clear()
    meta = {
        'chat_type': chat_type,
        'chat_id': GROUP if chat_type == 'group' else PERSON,
        'user_id': PERSON,
        'user_name': 'Lan',
        'platform': 'zalo_personal',
        '_kenh': 'zalo_personal',
        'account_id': 'acc-1',
        'message_id': f'm{time.time_ns()}',
        'mentioned': True,
        '_on_compose': lambda: hook_calls.append(len(engine_metas)),
    }
    meta.update(overrides)
    return asyncio.run(answer_fn('cho em hỏi quy trình', meta))


def raising_hook():
    raise RuntimeError('boom')


run_turn()
check(
    'addressed turn: the hook fired once, before the engine ran',
    hook_calls == [0] and len(engine_metas) == 1,
    (hook_calls, len(engine_metas)),
)
check(
    'CANARY: the hook callable never reaches the engine',
    engine_metas and '_on_compose' not in engine_metas[-1],
    engine_metas[-1:],
)

run_turn(_on_compose=raising_hook)
check('a hook that raises never costs the turn', len(engine_metas) == 1)

# A person took the chat over from the inbox page: silent, no indicator.
real_mode = conversations.che_do
conversations.che_do = lambda *a, **k: 'human'
try:
    run_turn()
finally:
    conversations.che_do = real_mode
check(
    'taken-over chat: no hook, no engine',
    not hook_calls and not engine_metas,
    (hook_calls, engine_metas),
)

# Judge mode on and nobody addressed the bot: the judge decides.
chatbot_store.update_bot(
    runtime_bot_id, {'reply_when': 'auto', 'groups': GROUP, 'reply_policy': '{"mode": "on"}'}
)
judge_verdict = {'value': 'silent'}


class FakeDecision:
    def __init__(self, verdict):
        self.verdict = verdict
        self.reaction = None
        self.doc = None


async def fake_decide(*a, **k):
    return FakeDecision(judge_verdict['value'])


real_decide = chatbot_reply_policy.decide
chatbot_reply_policy.decide = fake_decide
try:
    run_turn(mentioned=False)
    check(
        'judge says silent: no hook, no engine',
        not hook_calls and not engine_metas,
        (hook_calls, engine_metas),
    )
    judge_verdict['value'] = 'reply'
    run_turn(mentioned=False)
    check(
        'judge says reply: the hook fired before the engine',
        hook_calls == [0] and len(engine_metas) == 1,
        (hook_calls, len(engine_metas)),
    )
finally:
    chatbot_reply_policy.decide = real_decide

print()
if failures:
    print(f'{len(failures)} FAIL: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
