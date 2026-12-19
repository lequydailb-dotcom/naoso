"""Sending more while Naota is still working.

What is covered: the inbox itself (holds nothing without a running turn, holds while one runs,
is read once, returns leftovers at the end, fires the read callback, caps pending messages);
the API engines' tool loop picking up a message sent while a tool ran (a fake OpenAI-style
endpoint: the second request carries the note inside the last tool result); the Claude Code
PostToolUse hook (main thread only); one-shot engines marked as "after"; and the main.py wiring.

Run with ``python tests/run.py steer``.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

# The tool loop streams from the model by default. This file exercises the loop's logic on the
# non-stream path (a faked client.post returning JSON), which is still the fallback. The stream
# path lives in test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-steer-')

import claude_sdk_engine as cse  # noqa: E402
import engine  # noqa: E402
import mcp_client  # noqa: E402
import steer_inbox as si  # noqa: E402

failed: list = []


def check(label, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {label}")
    if not cond:
        failed.append(label)


def source(name):
    return (SERVER / name).read_text(encoding='utf-8')


# ==== the inbox by itself ====
inbox = si.SteerInbox()
read_log = []
inbox.on_read = lambda sid, ids: read_log.append((sid, ids))
check('nothing is held when no turn runs', inbox.put('s1', 'thêm cái này') is None)
TAG = 'chat:s1:aaa'
ticket = inbox.open('s1', TAG)
check('a running turn can take input by default', inbox.running('s1') and inbox.live('s1'))
first = inbox.put('s1', '  làm thêm bản tiếng Anh  ')
second = inbox.put('s1', 'và gửi cho chị Lan')
check(
    'messages held, trimmed, numbered',
    first['text'] == 'làm thêm bản tiếng Anh' and second['id'] > first['id'],
)
combined = inbox.take_note_for_tag(TAG)
in_order = combined.index('làm thêm bản tiếng Anh') < combined.index('chị Lan')
check(
    'the turn reads both at once, in order',
    in_order and '2 tin' in combined and combined.count('<<<') == 2,
)
check('read callback names the messages', read_log == [('s1', [first['id'], second['id']])])
check('read once', inbox.take_note_for_tag(TAG) == '')
inbox.put('s1', 'câu cuối')
inbox.set_live('s1', False)
check('an engine can say it cannot read mid-way', inbox.running('s1') and not inbox.live('s1'))
rest = inbox.close('s1', TAG, ticket)
check(
    'leftovers come back at the end',
    [m['text'] for m in rest] == ['câu cuối'] and not inbox.running('s1'),
)
check('after the end nothing is held', inbox.put('s1', 'x') is None)
inbox.open('s2')
for n in range(si.MAX_PENDING):
    inbox.put('s2', f'tin {n}')
check('the pending cap holds', inbox.put('s2', 'một tin nữa') is None)
inbox.close('s2')
check('empty text refused', inbox.put('s3', '   ') is None)
check(
    "follow-up prompt keeps the owner's words",
    'gửi báo giá' in si.followup_prompt(['gửi báo giá'])
    and '2 tin' in si.followup_prompt(['a', 'b']),
)

# ==== API engines: the tool loop picks up a message typed during a tool ====
posted = []
TOOL_CALL = {'id': 'c1', 'type': 'function', 'function': {'name': 'doc_so', 'arguments': '{}'}}
ROUND_ONE = {
    'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [TOOL_CALL]}}]
}
ROUND_TWO = {'choices': [{'message': {'role': 'assistant', 'content': 'Xong cả hai việc.'}}]}
MID_TOOL = 'nhân tiện tóm tắt luôn cho anh'


class _Resp:
    status_code = 200
    text = ''

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        return None


class _Client:
    """Stands in for httpx.AsyncClient: the first POST asks for a tool, the next one answers."""

    def __init__(self, *_a, **_k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, headers=None, json=None):
        posted.append(json)
        return _Resp(ROUND_ONE if len(posted) == 1 else ROUND_TWO)


async def _call_route(route, name, args):
    # The owner types while this tool is still running.
    si.INBOX.put('web1', MID_TOOL)
    return 'kết quả công cụ'


engine.httpx.AsyncClient = _Client
mcp_client.call_route = _call_route
TOOLS = [{'fn': 'doc_so', 'description': 'đọc số', 'schema': {'type': 'object', 'properties': {}}}]


async def drive_tool_loop():
    ticket = si.INBOX.open('web1', 'chat:web1:x')
    events = []
    history = [{'role': 'user', 'content': 'đọc số giúp anh'}]
    try:
        async for event in engine._cc_tool_loop(
            'http://x', {}, 'm', history, TOOLS, 'route', {}, 'test'
        ):
            events.append(event)
    finally:
        unread = si.INBOX.close('web1', 'chat:web1:x', ticket)
    return events, unread


events, unread = asyncio.run(drive_tool_loop())
later = posted[1]['messages'] if len(posted) > 1 else []
tool_results = [m['content'] for m in later if m.get('role') == 'tool']
check(
    'the next round carries the note in the last tool result',
    len(posted) == 2
    and bool(tool_results)
    and MID_TOOL in tool_results[-1]
    and tool_results[-1].startswith('kết quả công cụ'),
)
check('a message read mid-turn is not run again after it', unread == [])
check(
    'the turn still finishes normally',
    any(e.get('type') == 'text' and 'Xong' in e.get('content', '') for e in events),
)
check('outside a chat turn the loop reads nothing', si.INBOX.take_note_current() == '')

# ==== Claude Code: the PostToolUse hook ====
sdk = cse.ClaudeSDK.__new__(cse.ClaudeSDK)
sdk.tag = 'chat:web2:y'


async def ask_hook():
    si.INBOX.open('web2', sdk.tag)
    si.INBOX.put('web2', 'đổi sang giọng thân mật')
    replies = []
    for event, tool_id in (({'agent_id': 'a1'}, 't1'), ({}, 't2'), ({}, 't3')):
        replies.append(
            await sdk._steer_hook({'hook_event_name': 'PostToolUse', **event}, tool_id, None)
        )
    si.INBOX.close('web2', sdk.tag)
    return replies


from_sub, from_main, idle = asyncio.run(ask_hook())
check("a sub-agent's tool call is left alone", from_sub == {})
extra = from_main.get('hookSpecificOutput', {})
check(
    'the main thread gets the note as additional context',
    'giọng thân mật' in extra.get('additionalContext', '')
    and extra.get('hookEventName') == 'PostToolUse',
)
check('nothing pending, nothing added', idle == {})
sdk_src = source('claude_sdk_engine.py')
# The tag test lives in _steer_on (chat turns, plus channel turns whose gateway opened an inbox).
check(
    'the hook is attached for chat turns only',
    all(
        snippet in sdk_src
        for snippet in (
            "if tag.startswith('chat:'):",
            "if 'hooks' in fields and self._steer_on():",
            "'PostToolUse': [HookMatcher(matcher=None, hooks=[self._steer_hook])]",
        )
    ),
)

# ==== how main.py is wired ====
src = source('main.py')
check(
    'websocket action steer stores the message and answers with steer_ack',
    'if action == "steer":' in src and '"type": "steer_ack"' in src,
)
check(
    'every chat turn opens and closes the inbox',
    'inbox_ticket = steer_inbox.INBOX.open(conv_sid, turn_tag)' in src
    and 'unread = steer_inbox.INBOX.close(conv_sid, turn_tag, inbox_ticket)' in src,
)
check(
    'leftovers run as the next turn',
    'asyncio.create_task(_start_steer_turn(conv_sid, [m["text"] for m in unread]' in src,
)
check(
    'one-shot engines (Grok, Antigravity, Codex, the one-call path) say after',
    src.count('steer_inbox.INBOX.set_live(t.sid, False)') == 4,
)
# One shared end-of-round step reads pending messages, and each of the three loops runs it.
engine_src = source('engine.py')
wrapup = engine_src[engine_src.find('def _round_wrapup(') :].split('\ndef ', 1)[0]
check(
    'three API loops read pending messages',
    engine_src.count('steer_inbox.INBOX.take_note_current()') == 1
    and wrapup.count('take_note_current()') == 1
    and engine_src.count('= _round_wrapup(') == 3,
)

# ==== 2026-11-16: a message typed during a /goal run joins that goal ====
goals = si.SteerInbox()
ticket = goals.open('g1', 'chat:g1')
held = goals.put('g1', 'tính cả kênh Shopee', goal=True)
check('a goal message is held like any other', held is not None and held.get('goal') is True)
goal_note = goals.take_note('g1')
check(
    'the round reads it as part of the goal',
    all(part in goal_note for part in ('Shopee', 'mục tiêu đang theo đuổi', 'NAOTA_GOAL')),
)
goals.put('g1', 'gửi qua email', goal=True)
goals.put('g1', 'một việc khác')
rest = goals.close('g1', 'chat:g1', ticket)
check(
    'an unread goal message never becomes its own turn, a plain one still does',
    [m['text'] for m in rest] == ['một việc khác'],
)
check('a plain note has no goal line', 'mục tiêu đang theo đuổi' not in si.note_for(['x']))
check(
    'main.py: goal steer is acked as goal mode and never starts a turn',
    'wants_goal = bool(payload.get("goal"))' in src
    and 'steer_inbox.INBOX.put(chat_sid, steer_text, goal=wants_goal)' in src
    and 'elif wants_goal:\n                        mode = "goal"' in src,
)

DASHES = ('\u2013', '\u2014')
check('no long dashes in steer_inbox.py', not any(d in source('steer_inbox.py') for d in DASHES))

print('')
print('FAIL' if failed else 'PASS', f'({len(failed)} failed)')
raise SystemExit(1 if failed else 0)
