"""Naota Gate: finished work the outside AI has not read yet rides along on its next Gate call,
whichever tool that call is.

Run with: python tests/run.py gate_unread_results -v      (no network)

ChatGPT polls naota_chat_result for about 10 minutes, then gives up. Naota finishes later and
rings the owner's phone, but the owner still had to type "check Naota results" in ChatGPT before
it read the answer. Now every Gate tool call carries an `unread_results` field with that AI's
finished, unread results, so the result reaches it the next time it touches Naota. This drives
the real web chat loop (`main._chat_socket`) against a fake OpenRouter and pins:
1. A finished, unread result rides on another Gate tool's result, once, with id, after_id and a
   preview.
2. Another AI never sees it; naota_chat_updates keeps its own full list and gets no extra field.
3. Running work, and a job still waiting for its own reply, are left out and stay unread.
4. At most UNREAD_MAX_ITEMS per call, the rest on the next one; nothing is marked read unseen.
5. A text result (any hub tool) gets one tagged line; an ERROR result keeps its prefix.
6. GATE_INSTRUCTIONS tells the AI to report it first.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os

os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gate-unread-')

import main  # noqa: E402
import engine  # noqa: E402
import chat_bridge as bridge  # noqa: E402
import mcp_hub  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402

failed_checks = []


def check(label, passed, detail=None):
    note = '' if passed or detail is None else f'  ({detail})'
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


class JsonReply:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers = {}

    def json(self):
        return self._payload


model_delay = {'s': 0.02}


class FakeOpenRouter:
    """Behaves like OpenRouter: answers "DONE: <last line of the owner's message>"."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        messages = (json or {}).get('messages') or []
        owner_text = next(
            (m.get('content') for m in reversed(messages) if m.get('role') == 'user'), ''
        )
        stripped = str(owner_text or '').strip()
        last_line = stripped.splitlines()[-1] if stripped else ''
        await asyncio.sleep(model_delay['s'])
        return JsonReply(
            {
                'choices': [{'message': {'content': 'DONE: ' + last_line[:120]}}],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
            }
        )


runtime = ChatRuntime()
main._CHAT_RUNTIME = runtime
main.cfgmod.gate_active = lambda: False
main._chat_provider = lambda _cfg: ('openrouter', 'api', 'test-key', 'test-model')
main._reasoning_level = lambda _cfg: 'off'
main.log_conversation = lambda brain, user, reply: None
main.usage_store.record = lambda *args, **kwargs: None
engine.httpx.AsyncClient = FakeOpenRouter


async def returns_none(*args, **kwargs):
    return None


async def returns_false(*args, **kwargs):
    return False


main._schedule_cancel_action = returns_none
main.compaction.maybe_compact = returns_false
main.learn_feature.enqueue = returns_none

rung_bells = []


async def ring_bell(owner_chat, text, **kwargs):
    rung_bells.append({'chat': owner_chat, 'text': text})
    return {'id': f'n{len(rung_bells)}'}


main._bo_vao_hom_thu = ring_bell
bridge.CHO_DOC_S = 3600.0  # the bell is not under test here

BRAIN = main._brain_key(str(Path(tempfile.mkdtemp(prefix='brain-gate-unread-')).resolve()))
store = main.get_store()
CHATS = [
    store.create_session(brain=BRAIN, engine='test', model='test', title=f'Chat {n}')
    for n in range(5)
]

asyncio.set_event_loop(asyncio.new_event_loop())


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def gate_call(name, args, gate=None, mode='full'):
    request = {
        'jsonrpc': '2.0',
        'id': 2,
        'method': 'tools/call',
        'params': {'name': name, 'arguments': args},
    }
    response = run(mcp_hub._handle_one(request, mode, gate=gate or {'source': 'ChatGPT'}))
    return response['result']['content'][0]['text'], response['result']['isError']


def wait_until_idle(session_id, limit=10.0):
    async def poll():
        for _ in range(int(limit / 0.05)):
            if not runtime.get_job(session_id):
                return True
            await asyncio.sleep(0.05)
        return False

    return run(poll())


def settle(session_id):
    wait_until_idle(session_id)
    # Wait past the one-second look that tells a queued message from a finished turn.
    run(asyncio.sleep(1.2))


def send_via_gate(session_id, text):
    reply, is_error = gate_call(
        'naota_chat_send', {'id': session_id, 'message': text, 'wait_seconds': 0}
    )
    sent = {} if is_error else json.loads(reply)
    settle(session_id)
    return sent


def send_directly(session_id, text):
    result = run(bridge.gui(session_id, text, 'ChatGPT'))
    settle(session_id)
    return result


def attach(tool, result):
    return bridge.attach_unread(tool, result, 'ChatGPT')


# Part 1: a finished, unread result rides on the next Gate call, exactly once.
sent = send_via_gate(CHATS[0], 'Write the Tet ad plan.')
check('sent without waiting: started', sent.get('mode') == 'started', sent)
check('the chat holds unread Gate work', bridge.co_viec(CHATS[0]))

reply, is_error = gate_call('naota_chat_find', {'query': 'Chat'}, gate={'source': 'Claude'})
check(
    "another AI never receives ChatGPT's result",
    not is_error and 'unread_results' not in json.loads(reply),
    reply[:200],
)

reply, is_error = gate_call('naota_chat_find', {'query': 'Chat'})
payload = {} if is_error else json.loads(reply)
unread = payload.get('unread_results') or {}
unread_items = unread.get('items') or []
check(
    'an unrelated Gate tool carries unread_results',
    not is_error and len(unread_items) == 1,
    reply[:400],
)
item = unread_items[0] if unread_items else {}
check(
    'the item names the chat, its after_id and status done',
    item.get('id') == CHATS[0]
    and item.get('after_id') == sent.get('after_id')
    and item.get('status') == 'done',
    item,
)
check("the preview holds Naota's answer", 'Tet ad plan' in item.get('preview', ''), item)
hint = unread.get('hint', '')
check(
    'the hint says to tell the owner first and how to read it in full',
    'Tell the owner' in hint and 'naota_chat_result' in hint,
    unread,
)
check(
    "the tool's own result is still there", isinstance(payload.get('results'), list), list(payload)
)
check('once handed over, the chat holds no unread Gate work', not bridge.co_viec(CHATS[0]))

reply, is_error = gate_call('naota_chat_find', {'query': 'Chat'})
check(
    'delivered once: the next call has no unread_results',
    not is_error and 'unread_results' not in json.loads(reply),
)
reply, is_error = gate_call(
    'naota_chat_result', {'id': CHATS[0], 'after_id': sent['after_id'], 'wait_seconds': 0}
)
result = {} if is_error else json.loads(reply)
check(
    'the full answer is still one naota_chat_result away',
    result.get('status') == 'done' and 'Tet ad plan' in result.get('answer', ''),
    reply[:300],
)

# Part 2: naota_chat_updates keeps its own list, without the extra field.
send_via_gate(CHATS[1], 'Plan the Zalo channel.')
reply, is_error = gate_call('naota_chat_updates', {})
updates = {} if is_error else json.loads(reply)
check(
    'naota_chat_updates: the full list and no unread_results field',
    'unread_results' not in updates
    and [entry.get('id') for entry in updates.get('items') or []] == [CHATS[1]],
    reply[:300],
)

# Part 3: running work, and a job still waiting for its reply, stay unread.
model_delay['s'] = 1.5


async def attach_while_running():
    started = await bridge.gui(CHATS[2], 'A long job.', 'ChatGPT')
    await asyncio.sleep(0.3)
    return started, attach('naota_chat_find', json.dumps({'ok': True}))


started, attached = run(attach_while_running())
check(
    'running work does not ride along', 'unread_results' not in json.loads(attached), attached[:200]
)
check('and it stays unread', bridge.co_viec(CHATS[2]))
wait_until_idle(CHATS[2])
model_delay['s'] = 0.02
run(bridge.ket_qua(CHATS[2], started['after_id'], 5))

# A queued message whose own turn has not answered yet.
bridge._them_viec(store.get_session(CHATS[3]), 10**9, 'ChatGPT')
attached = attach('naota_chat_find', json.dumps({'ok': True}))
check(
    'a job with no reply after its own message does not ride along',
    'unread_results' not in json.loads(attached),
)
check('and it stays unread for naota_chat_updates', bridge.co_viec(CHATS[3]))
bridge._da_doc(CHATS[3], 0)

# Part 4: at most UNREAD_MAX_ITEMS per call, the rest next time.
bridge.UNREAD_MAX_ITEMS = 2
for index in (0, 1, 4):
    # Not through the hub: each hub call would collect the result before it.
    send_directly(CHATS[index], f'Write draft {index}.')


def unread_batch():
    return json.loads(attach('naota_chat_find', '{}')).get('unread_results') or {}


first_batch = unread_batch().get('items') or []
second_batch = unread_batch().get('items') or []
third_call = json.loads(attach('naota_chat_find', '{}'))
delivered = [entry['id'] for entry in first_batch + second_batch]
check(
    'two on the first call, the third on the next',
    len(first_batch) == 2
    and len(second_batch) == 1
    and sorted(delivered) == sorted([CHATS[0], CHATS[1], CHATS[4]]),
    delivered,
)
check('and then nothing', 'unread_results' not in third_call)
check(
    'every preview is bounded',
    all(
        len(entry.get('preview', '')) <= bridge.UNREAD_PREVIEW_CHARS + 2
        for entry in first_batch + second_batch
    ),
)

# Part 5: text results and ERROR results.
send_directly(CHATS[4], 'One more.')
attached = attach('pos_report', 'ERROR: the POS is offline')
check(
    'an ERROR result keeps its prefix and gains one tagged line',
    attached.startswith('ERROR: the POS is offline') and '\n\n[unread_results] {' in attached,
    attached[:300],
)
tagged = (
    json.loads(attached.split('[unread_results] ', 1)[1]) if '[unread_results] ' in attached else {}
)
check(
    'the tagged line is JSON holding the item',
    [entry['id'] for entry in tagged.get('items') or []] == [CHATS[4]],
    tagged,
)
check(
    'with nothing unread a result comes back unchanged',
    attach('pos_report', 'plain text') == 'plain text',
)
check(
    'without a source it is unchanged',
    bridge.attach_unread('pos_report', 'plain text', '') == 'plain text',
)

# The PR review found the hub attached unread work only to the Gate's chat tools: the line for any
# other tool sat after the Gate's own return. Call a non-chat tool through the hub, as ChatGPT would.
send_directly(CHATS[4], 'And another.')
reply, _ = gate_call('naota_list_dir', {'path': '.'})
check(
    'a non-chat Naota tool called through the Gate carries unread_results',
    '[unread_results] {' in reply or '"unread_results"' in reply,
    reply[:300],
)
check('and only once', 'unread_results' not in gate_call('naota_list_dir', {'path': '.'})[0])

# Part 6: the instructions, and no dashes.
check(
    'GATE_INSTRUCTIONS tells the AI to report unread_results first',
    'unread_results' in bridge.GATE_INSTRUCTIONS
    and 'before anything else' in bridge.GATE_INSTRUCTIONS,
)
for module_file in ('chat_bridge.py', 'mcp_hub.py'):
    source = (SERVER / module_file).read_text(encoding='utf-8')
    check(
        f'{module_file}: no em dash or en dash',
        chr(0x2014) not in source and chr(0x2013) not in source,
    )
check('no bell rang during this file', rung_bells == [], rung_bells)

print()
print('ALL PASS' if not failed_checks else f'{len(failed_checks)} FAIL: {failed_checks}')
raise SystemExit(1 if failed_checks else 0)
