"""Naota Gate: finished work the outside AI has not read yet rides along on its next Gate call,
whatever tool that call is.

    python tests/run.py gate_unread_results -v      (no network)

ChatGPT polls naota_chat_result for roughly 10 minutes and then gives up. Naota finishes later
and rings the owner's phone, yet the owner still had to type "check Naota results" into ChatGPT
before the answer was read. Now every Gate tool call carries an `unread_results` field holding
that AI's finished, unread results, so the answer arrives the next time it touches Naota.

The real web chat loop (`main._chat_socket`) runs against a fake OpenRouter. Locked here:
1. A finished, unread result rides on some other Gate tool's result exactly once, with id,
   after_id and a preview.
2. A different AI never sees it; naota_chat_updates keeps its own full list and gets no extra
   field.
3. Work still running, and a job still waiting for its own reply, are left out and stay unread.
4. No more than UNREAD_MAX_ITEMS per call, the rest on the next call; nothing is marked read
   without being shown.
5. A text result (any hub tool) gets a single tagged line; an ERROR result keeps its prefix.
6. GATE_INSTRUCTIONS tells the AI to report these first.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os

os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import tempfile
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-gate-unread-')
os.environ['NAOTA_STATE_DIR'] = _STATE

import main  # noqa: E402
import engine  # noqa: E402
import chat_bridge as CB  # noqa: E402
import mcp_hub  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402

_failures = []


def expect(name, cond, info=None):
    suffix = '' if cond or info is None else f'  ({info})'
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        _failures.append(name)


class FakeResponse:
    def __init__(self, data):
        self.status_code = 200
        self._data = data
        self.text = json.dumps(data)
        self.headers = {}

    def json(self):
        return self._data


REPLY_DELAY = {'s': 0.02}


def last_user_line(messages):
    last = next((m.get('content') for m in reversed(messages) if m.get('role') == 'user'), '')
    text = str(last or '').strip()
    return text.splitlines()[-1] if text else ''


class FakeOpenRouter:
    """Stands in for OpenRouter and answers "DONE: <last line of the owner's message>"."""

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        line = last_user_line((json or {}).get('messages') or [])
        await asyncio.sleep(REPLY_DELAY['s'])
        return FakeResponse(
            {
                'choices': [{'message': {'content': 'DONE: ' + line[:120]}}],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
            }
        )


async def returns_none(*a, **k):
    return None


async def returns_false(*a, **k):
    return False


RUNTIME = ChatRuntime()
main._CHAT_RUNTIME = RUNTIME
main.cfgmod.gate_active = lambda: False
main._chat_provider = lambda _cfg: ('openrouter', 'api', 'test-key', 'test-model')
main._reasoning_level = lambda _cfg: 'off'
main.log_conversation = lambda brain, u, j: None
main.usage_store.record = lambda *a, **k: None
engine.httpx.AsyncClient = FakeOpenRouter
main._schedule_cancel_action = returns_none
main.compaction.maybe_compact = returns_false
main.learn_feature.enqueue = returns_none

bell_rings = []


async def ring_bell(owner_chat, text, **kw):
    bell_rings.append({'chat': owner_chat, 'text': text})
    return {'id': f'n{len(bell_rings)}'}


main._bo_vao_hom_thu = ring_bell
CB.CHO_DOC_S = 3600.0  # keep the bell out of the way; it is tested elsewhere

BRAIN = main._brain_key(str(Path(tempfile.mkdtemp(prefix='brain-gate-unread-')).resolve()))
session_store = main.get_store()
CHATS = [
    session_store.create_session(brain=BRAIN, engine='test', model='test', title=f'Chat {index}')
    for index in range(5)
]

asyncio.set_event_loop(asyncio.new_event_loop())


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def call(name, args, gate=None, mode='full'):
    """Call a hub tool as a Gate client (ChatGPT unless told otherwise): (text, is_error)."""
    rpc = {
        'jsonrpc': '2.0',
        'id': 2,
        'method': 'tools/call',
        'params': {'name': name, 'arguments': args},
    }
    reply = run(mcp_hub._handle_one(rpc, mode, gate=gate or {'source': 'ChatGPT'}))
    return reply['result']['content'][0]['text'], reply['result']['isError']


def parsed(text, is_error):
    return json.loads(text) if not is_error else {}


def wait_finished(sid, limit=10.0):
    async def poll():
        for _ in range(int(limit / 0.05)):
            if not RUNTIME.get_job(sid):
                return True
            await asyncio.sleep(0.05)
        return False

    return run(poll())


def settle(sid):
    wait_finished(sid)
    # Wait past the one-second window that separates a queued message from a finished turn.
    run(asyncio.sleep(1.2))


def send_and_finish(sid, text):
    sent = parsed(*call('naota_chat_send', {'id': sid, 'message': text, 'wait_seconds': 0}))
    settle(sid)
    return sent


def send_direct(sid, text):
    reply = run(CB.gui(sid, text, 'ChatGPT'))
    settle(sid)
    return reply


def attach_to_find(payload='{}'):
    return CB.attach_unread('naota_chat_find', payload, 'ChatGPT')


def unread_block(payload='{}'):
    return json.loads(attach_to_find(payload)).get('unread_results') or {}


def item_ids(block):
    return [item['id'] for item in block.get('items') or []]


# -- 1. A finished, unread result rides on the next Gate call, once --
sent = send_and_finish(CHATS[0], 'Write the Tet ad plan.')
expect('send without waiting: started', sent.get('mode') == 'started', sent)
expect('the chat holds unread Gate work', CB.co_viec(CHATS[0]))

text, is_error = call('naota_chat_find', {'query': 'Chat'}, gate={'source': 'Claude'})
expect(
    "another AI never gets ChatGPT's result",
    not is_error and 'unread_results' not in json.loads(text),
    text[:200],
)

text, is_error = call('naota_chat_find', {'query': 'Chat'})
found = parsed(text, is_error)
extra = found.get('unread_results') or {}
items = extra.get('items') or []
expect(
    'an unrelated Gate tool carries unread_results', not is_error and len(items) == 1, text[:400]
)
item = items[0] if items else {}
expect(
    'the item names the chat, after_id and status done',
    item.get('id') == CHATS[0]
    and item.get('after_id') == sent.get('after_id')
    and item.get('status') == 'done',
    item,
)
expect("the preview holds Naota's answer", 'Tet ad plan' in item.get('preview', ''), item)
hint = extra.get('hint', '')
expect(
    'the hint says tell the owner first and how to read it in full',
    'Tell the owner' in hint and 'naota_chat_result' in hint,
    extra,
)
expect("the tool's own result is still there", isinstance(found.get('results'), list), list(found))
expect('handed over: the chat holds no unread Gate work', not CB.co_viec(CHATS[0]))

text, is_error = call('naota_chat_find', {'query': 'Chat'})
expect(
    'delivered once: the next call has no unread_results',
    not is_error and 'unread_results' not in json.loads(text),
)
text, is_error = call(
    'naota_chat_result', {'id': CHATS[0], 'after_id': sent['after_id'], 'wait_seconds': 0}
)
result = parsed(text, is_error)
expect(
    'the full answer is still one naota_chat_result away',
    result.get('status') == 'done' and 'Tet ad plan' in result.get('answer', ''),
    text[:300],
)

# -- 2. naota_chat_updates keeps its own list and no extra field --
send_and_finish(CHATS[1], 'Plan the Zalo channel.')
text, is_error = call('naota_chat_updates', {})
updates = parsed(text, is_error)
expect(
    'naota_chat_updates: full list, no unread_results field',
    'unread_results' not in updates
    and [entry.get('id') for entry in updates.get('items') or []] == [CHATS[1]],
    text[:300],
)

# -- 3. Work still running, and a job waiting for its own reply, stay unread --
REPLY_DELAY['s'] = 1.5


async def attach_while_running():
    started = await CB.gui(CHATS[2], 'A long job.', 'ChatGPT')
    await asyncio.sleep(0.3)
    return started, attach_to_find(json.dumps({'ok': True}))


long_job, output = run(attach_while_running())
expect('running work does not ride along', 'unread_results' not in json.loads(output), output[:200])
expect('and stays unread', CB.co_viec(CHATS[2]))
wait_finished(CHATS[2])
REPLY_DELAY['s'] = 0.02
run(CB.ket_qua(CHATS[2], long_job['after_id'], 5))

# A queued message whose own turn has not answered yet.
CB._them_viec(session_store.get_session(CHATS[3]), 10**9, 'ChatGPT')
output = attach_to_find(json.dumps({'ok': True}))
expect(
    'a job with no reply after its own message does not ride along',
    'unread_results' not in json.loads(output),
)
expect('and stays unread for naota_chat_updates', CB.co_viec(CHATS[3]))
CB._da_doc(CHATS[3], 0)

# -- 4. At most UNREAD_MAX_ITEMS per call, the rest next time --
CB.UNREAD_MAX_ITEMS = 2
for index in (0, 1, 4):
    # Straight into the bridge, not via the hub: each hub call would collect the previous one.
    send_direct(CHATS[index], f'Write draft {index}.')
first_batch = unread_block()
second_batch = unread_block()
after_both = json.loads(attach_to_find())
delivered_ids = item_ids(first_batch) + item_ids(second_batch)
expect(
    'two on the first call, the third on the next',
    len(first_batch.get('items') or []) == 2
    and len(second_batch.get('items') or []) == 1
    and sorted(delivered_ids) == sorted([CHATS[0], CHATS[1], CHATS[4]]),
    delivered_ids,
)
expect('then nothing', 'unread_results' not in after_both)
all_items = (first_batch.get('items') or []) + (second_batch.get('items') or [])
expect(
    'every preview is bounded',
    all(len(entry.get('preview', '')) <= CB.UNREAD_PREVIEW_CHARS + 2 for entry in all_items),
)

# -- 5. Plain text and ERROR results --
send_direct(CHATS[4], 'One more.')
output = CB.attach_unread('pos_report', 'ERROR: the POS is offline', 'ChatGPT')
expect(
    'an ERROR result keeps its prefix and gets one tagged line',
    output.startswith('ERROR: the POS is offline') and '\n\n[unread_results] {' in output,
    output[:300],
)
tag = '[unread_results] '
tagged = json.loads(output.split(tag, 1)[1]) if tag in output else {}
expect('the tagged line is JSON with the item', item_ids(tagged) == [CHATS[4]], tagged)
expect(
    'nothing unread: a result is returned unchanged',
    CB.attach_unread('pos_report', 'plain text', 'ChatGPT') == 'plain text',
)
expect('no source: unchanged', CB.attach_unread('pos_report', 'plain text', '') == 'plain text')

# PR review caught that the hub only attached unread work to the Gate's chat tools; for any
# other tool the line was added after the Gate had already returned. So call a non-chat tool
# through the hub itself, exactly as ChatGPT would.
send_direct(CHATS[4], 'And another.')
text, _ = call('naota_list_dir', {'path': '.'})
expect(
    'a non-chat Naota tool called through the Gate carries unread_results',
    '[unread_results] {' in text or '"unread_results"' in text,
    text[:300],
)
expect('and only once', 'unread_results' not in call('naota_list_dir', {'path': '.'})[0])

# -- 6. The instructions, and no long dashes --
expect(
    'GATE_INSTRUCTIONS tells the AI to report unread_results first',
    'unread_results' in CB.GATE_INSTRUCTIONS and 'before anything else' in CB.GATE_INSTRUCTIONS,
)
for module_file in ('chat_bridge.py', 'mcp_hub.py'):
    source = (SERVER / module_file).read_text(encoding='utf-8')
    expect(
        f'{module_file}: no em dash or en dash',
        chr(0x2014) not in source and chr(0x2013) not in source,
    )
expect('no bell rang during this file', bell_rings == [], bell_rings)

print()
print('ALL PASS' if not _failures else f'{len(_failures)} FAIL: {_failures}')
raise SystemExit(1 if _failures else 0)
