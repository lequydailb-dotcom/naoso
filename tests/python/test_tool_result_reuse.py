"""Slimmer tool results in the API engines' tool loop, without the model losing anything
(2026-11-17).

    python tests/run.py tool_result_reuse      (no network: the model is a fake localhost server)

The owner asked on 17/11/2026 to save tokens "mà vừa không ảnh hưởng đến chất lượng kết quả".
Pinned here:
  1. Repeating the very same call (same tool, same arguments, same bytes) inside one turn turns
     into a one-line reference. The tool still runs each time, so changed data always reaches
     the model in full.
  2. No reference is given when the earlier copy was trimmed, and when a trim cuts an earlier
     copy that references lead to, the full text moves back into the newest reference.
  3. Compact JSON holds the same value, turns \\uXXXX escapes into characters, and never touches
     content tools (files, terminal, web, skills) whose output a model might copy or edit exactly.
  4. The Off saving level and the dedicated switch both disable references.
  5. All three tool loops (Chat Completions, Anthropic Messages, Responses) are wired in, and the
     request after a repeat really is smaller.
  6. CLI engines (Claude Code, Codex) save the same way at the hub, one record per turn (a warm
     engine's lane key included): whole, reference, whole again. The record is dropped when
     Claude Code compacts (PreCompact, via a wrapper that leaves claude_sdk_engine.py byte for
     byte) or Codex does (contextCompaction).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import copy
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reuse-')
# plain JSON rounds keep the fake server simple
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
SWITCH = 'NAOTA_RESULT_REPEAT_REFS'
for leftover in (SWITCH, 'NAOTA_TOOL_RESULT_SHAPING', 'NAOTA_TOOL_LOOP_BUDGET_CHARS'):
    os.environ.pop(leftover, None)

import engine  # noqa: E402
import mcp_client  # noqa: E402
import tool_result_reuse as reuse_mod  # noqa: E402
from tool_result_reuse import REFERENCE_MARK, RepeatResults, compact_json  # noqa: E402

failed = []


def check(label, passed, info=None):
    note = '' if passed or info is None else f'  [{info}]'
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed.append(label)


# roughly 4.3k characters each
BIG = 'Báo cáo tuần: ' + 'dòng dữ liệu bán hàng 123.456 đồng\n' * 120
OTHER = 'Tài liệu khác: ' + 'nội dung khác hẳn\n' * 120
DOC_A = {'path': 'a.md'}


def is_ref(text):
    return text.startswith(REFERENCE_MARK)


def feed(repeats, cell, text, args=DOC_A):
    """Hand `text` to the tracker as read_doc's result and store what it returns in `cell`."""
    cell['content'] = repeats.text_for('read_doc', args, text)
    repeats.remember('read_doc', args, cell, 'content')
    return cell['content']


# === 1. RepeatResults by itself
repeats = RepeatResults(enabled=True)
cells = [{}, {}]
first = feed(repeats, cells[0], BIG)
check('the first result is sent whole', first == BIG)
second = feed(repeats, cells[1], BIG)
check(
    'an exact repeat turns into a short reference',
    is_ref(second) and len(second) < 300,
    second[:80],
)
check('the reference names the tool', 'read_doc' in second)
check(
    'the saving is counted',
    (repeats.reused, repeats.saved_chars) == (1, len(BIG) - len(second)),
    (repeats.reused, repeats.saved_chars),
)
check(
    'the same text from other arguments is still sent whole',
    repeats.text_for('read_doc', {'path': 'b.md'}, BIG) == BIG,
)
check(
    'the order of arguments makes no difference',
    RepeatResults.args_key({'a': 1, 'b': 2}) == RepeatResults.args_key({'b': 2, 'a': 1}),
)
check(
    'new data from the same call is sent whole', repeats.text_for('read_doc', DOC_A, OTHER) == OTHER
)
check(
    'a small result is never swapped out',
    RepeatResults(enabled=True).text_for('t', {}, 'ok') == 'ok',
)

# a nudge the loop adds to the original's cell is not damage
cells[0]['content'] += '\n\n(nudge from the loop guard)'
check(
    'text added after the original leaves it intact',
    is_ref(repeats.text_for('read_doc', DOC_A, BIG)),
)

# When the loop trims the original there is no reference any more, and the newest reference gets
# the full text back.
trimmed = RepeatResults(enabled=True)
row = [{} for _ in range(3)]
for cell in row:
    feed(trimmed, cell, BIG)
check(
    'two repeats give two references',
    [is_ref(cell['content']) for cell in row] == [False, True, True],
)
row[0]['content'] = BIG[:1200] + '\n\n… [Naota đã rút gọn kết quả tool cũ này …]'
row[2]['content'] += '\n(nudge)'
restored = trimmed.after_trim()
check(
    'a trimmed original comes back inside the newest reference',
    restored == 1 and row[2]['content'] == BIG + '\n(nudge)' and is_ref(row[1]['content']),
    (restored, row[2]['content'][:40]),
)
check(
    'the next repeat points to the restored copy', is_ref(trimmed.text_for('read_doc', DOC_A, BIG))
)
row[2]['content'] = BIG[:1200] + '\n… [Naota đã rút gọn kết quả tool cũ này]'
check(
    'no ping-pong: older references are not filled back in',
    trimmed.after_trim() == 0 and is_ref(row[1]['content']),
)
check(
    'once both copies are trimmed, a repeat is sent whole again',
    trimmed.text_for('read_doc', DOC_A, BIG) == BIG,
)

# A reference stays tied to the text it repeated, not to a newer, different result.
tied = RepeatResults(enabled=True)
row = [{} for _ in range(3)]
for cell, text in zip(row, (BIG, BIG, OTHER)):
    feed(tied, cell, text)
row[0]['content'] = 'trimmed'
tied.after_trim()
check(
    'a reference to older data is refilled with that data, not the newer result',
    (row[1]['content'], row[2]['content']) == (BIG, OTHER),
)

switched_off = RepeatResults(enabled=False)
switched_off.remember('read_doc', {}, {'content': BIG}, 'content')
check('turned off: a repeat is sent whole', switched_off.text_for('read_doc', {}, BIG) == BIG)

# === 2. the switches
for value, wanted in (('0', False), ('1', True)):
    os.environ[SWITCH] = value
    state = 'off' if value == '0' else 'on'
    check(f'{SWITCH}={value} turns references {state}', RepeatResults().enabled is wanted)
os.environ.pop(SWITCH)
indented = json.dumps({'rows': list(range(400))}, indent=2)
with patch.object(reuse_mod, '_shaping_on', return_value=False):
    check('the Off saving level disables references', RepeatResults().enabled is False)
    check(
        'the Off saving level leaves JSON untouched', compact_json(indented, 'crm_list') == indented
    )
with patch.object(reuse_mod, '_shaping_on', return_value=True):
    check('references are on by default', RepeatResults().enabled is True)

# === 3. compact JSON
order = {'khach': 'Nguyễn Thị Hồng', 'ghi_chu': 'giao buổi chiều'}
data = {'orders': [{'id': i, **order, 'tong': 125000 + i} for i in range(30)]}
escaped = json.dumps(data, indent=2)  # json.dumps escapes as \u by default
out = compact_json(escaped, 'crm_list_orders', on=True)
check(
    'indented, escaped JSON is compacted', len(out) < len(escaped) * 0.6, (len(out), len(escaped))
)
check('the value is the same after compacting', json.loads(out) == data)
check('Vietnamese letters return as real characters', 'Nguyễn Thị Hồng' in out and '\\u' not in out)
out = compact_json(
    'HTTP 200\n' + json.dumps(data, indent=2, ensure_ascii=False), 'pos_report', on=True
)
check(
    'a short header in front of the JSON is kept',
    out.startswith('HTTP 200\n') and json.loads(out[9:]) == data,
)
lines = '\n'.join(json.dumps(o, indent=2, ensure_ascii=False) for o in data['orders'])
out = compact_json(lines, 'pos_rows', on=True)
check(
    'several JSON values in a row remain several values',
    [json.loads(line) for line in out.split('\n')] == data['orders'],
)
readable = json.dumps(data, indent=2, ensure_ascii=False)
CONTENT_TOOLS = (
    'naota_read_file',
    'naota_terminal',
    'naota_web_fetch',
    'naota_use_skill',
    'naota_edit_file',
)
for tool in CONTENT_TOOLS:
    check(
        f'{tool}: its output is never reformatted',
        compact_json(readable, tool, on=True) == readable,
    )
trailing = readable + '\nWarning: rate limit close'
check(
    'JSON with other text after it is left as is',
    compact_json(trailing, 'pos_report', on=True) == trailing,
)
tiny = json.dumps({'a': [1, 2]}, indent=2)
check('small JSON is left as is', compact_json(tiny, 'x', on=True) == tiny)
tight = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
check('already compact JSON stays byte for byte', compact_json(tight, 'x', on=True) == tight)
check('plain text is left as is', compact_json('x' * 5000, 'x', on=True) == 'x' * 5000)

# === 4. through the real tool loops
requests_seen = []
replies_planned = []


class FakeModelServer(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers['Content-Length'])
        requests_seen.append(json.loads(self.rfile.read(length)))
        raw = json.dumps(replies_planned.pop(0), ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


server = ThreadingHTTPServer(('127.0.0.1', 0), FakeModelServer)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f'http://127.0.0.1:{server.server_address[1]}'
engine.OPENAI_URL = BASE + '/v1/chat/completions'
engine.ANTHROPIC_URL = BASE + '/v1/messages'

tool_runs = []
live_version = [0]


async def read_doc(args):
    tool_runs.append(args)
    path = args.get('path')
    if path == 'live.md':
        # data that changes between two identical calls
        live_version[0] += 1
        return BIG + f'\nphiên bản {live_version[0]}'
    return OTHER if path == 'b.md' else BIG


TOOLS = [
    {
        'fn': 'read_doc',
        'server': 'naota',
        'name': 'read_doc',
        'description': 'read a document',
        'schema': {'type': 'object', 'properties': {'path': {'type': 'string'}}},
    }
]
ROUTE = {'read_doc': {'call': read_doc}}
ASK = [{'role': 'user', 'content': 'tóm tắt tài liệu'}]


def openai_tool_call(i, path):
    call = {
        'id': f't{i}',
        'type': 'function',
        'function': {'name': 'read_doc', 'arguments': json.dumps({'path': path})},
    }
    message = {'role': 'assistant', 'content': '', 'tool_calls': [call]}
    return {'choices': [{'message': message}]}


def openai_answer(text):
    return {
        'choices': [{'message': {'role': 'assistant', 'content': text}}],
        'usage': {'prompt_tokens': 10, 'completion_tokens': 2},
    }


async def drain(stream):
    return [event async for event in stream]


def last_text(events):
    return [event for event in events if event['type'] == 'text'][-1]['content']


def plan(rounds):
    requests_seen.clear()
    tool_runs.clear()
    replies_planned[:] = rounds


def chat_completions(paths):
    plan([openai_tool_call(i, path) for i, path in enumerate(paths)] + [openai_answer('Xong.')])
    stream = engine.openai_chat_with_mcp('k', 'gpt-test', ASK, 'off', TOOLS, ROUTE)
    return asyncio.run(drain(stream))


def tool_messages(body):
    return [m['content'] for m in body['messages'] if m.get('role') == 'tool']


def chars_sent():
    return sum(len(json.dumps(body, ensure_ascii=False)) for body in requests_seen)


ONE_REPEAT = ['a.md', 'a.md', 'b.md']
events = chat_completions(ONE_REPEAT)
sent = tool_messages(requests_seen[-1])
check(
    'Chat Completions: the tool runs on each call', [run['path'] for run in tool_runs] == ONE_REPEAT
)
check(
    'Chat Completions: the repeat reaches the model as a reference',
    sent[0] == BIG and is_ref(sent[1]) and sent[2] == OTHER,
    [s[:30] for s in sent],
)
check('Chat Completions: the answer is the same', last_text(events) == 'Xong.')
with_refs = chars_sent()

os.environ[SWITCH] = '0'
chat_completions(ONE_REPEAT)
os.environ.pop(SWITCH)
without_refs = chars_sent()
check(
    'Chat Completions: turned off, each copy is sent whole',
    tool_messages(requests_seen[-1]) == [BIG, BIG, OTHER],
)
check(
    'Chat Completions: references make the turn send fewer characters',
    with_refs < without_refs - len(BIG),
    (with_refs, without_refs),
)

chat_completions(['live.md', 'live.md'])
sent = tool_messages(requests_seen[-1])
check(
    'Chat Completions: data that changed between two identical calls is sent whole',
    len(sent) == 2 and sent[1].endswith('phiên bản 2') and not is_ref(sent[1]),
)


def anthropic_tool_use(i, path):
    use = {'type': 'tool_use', 'id': f'u{i}', 'name': 'read_doc', 'input': {'path': path}}
    return {
        'content': [use],
        'stop_reason': 'tool_use',
        'usage': {'input_tokens': 10, 'output_tokens': 2},
    }


def tool_result_texts(body):
    texts = []
    for message in body['messages']:
        if message.get('role') != 'user' or not isinstance(message.get('content'), list):
            continue
        for block in message['content']:
            if block.get('type') != 'tool_result':
                continue
            content = block.get('content')
            if not isinstance(content, str):
                content = ''.join(part.get('text', '') for part in content)
            texts.append(content)
    return texts


anthropic_done = {
    'content': [{'type': 'text', 'text': 'Xong.'}],
    'stop_reason': 'end_turn',
    'usage': {'input_tokens': 10, 'output_tokens': 2},
}
plan([anthropic_tool_use(0, 'a.md'), anthropic_tool_use(1, 'a.md'), anthropic_done])
events = asyncio.run(
    drain(engine.anthropic_chat_with_mcp('k', 'claude-test', ASK, 'off', TOOLS, ROUTE))
)
results = tool_result_texts(requests_seen[-1])
check('Anthropic: the tool runs on each call', len(tool_runs) == 2)
check(
    'Anthropic: the repeat reaches the model as a reference',
    len(results) == 2 and results[0] == BIG and is_ref(results[1]),
    [s[:30] for s in results],
)
check('Anthropic: the answer is the same', last_text(events) == 'Xong.')


# Responses API (ChatGPT plan / Codex backend), faked the way test_responses_tool_stream.py does.
def item_done(item):
    return {'type': 'response.output_item.done', 'output_index': 0, 'item': item}


def response_completed(output):
    return {'type': 'response.completed', 'response': {'output': output}}


class SseStream:
    status_code = 200

    def __init__(self, events):
        self.events = events

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def aiter_lines(self):
        for event in self.events:
            yield 'data: ' + json.dumps(event)


class ResponsesClient:
    def __init__(self, rounds):
        self.rounds = iter(rounds)
        self.inputs = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    def stream(self, *a, **kw):
        self.inputs.append(copy.deepcopy(kw['json']['input']))
        return SseStream(next(self.rounds))


def function_call(i, path):
    return {
        'type': 'function_call',
        'id': f'fc{i}',
        'call_id': f'call{i}',
        'name': 'read_doc',
        'arguments': json.dumps({'path': path}),
    }


async def responses_turn():
    final = [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'Xong.'}]}]
    client = ResponsesClient(
        [
            [item_done(function_call(0, 'a.md')), response_completed([])],
            [item_done(function_call(1, 'a.md')), response_completed([])],
            [response_completed(final)],
        ]
    )

    async def routed(_route, name, args):
        tool_runs.append(args)
        return BIG

    with (
        patch.object(engine.httpx, 'AsyncClient', return_value=client),
        patch.object(mcp_client, 'call_route', side_effect=routed),
    ):
        stream = engine.responses_with_mcp(
            't', '', 'gpt-test', ASK, 'off', [{'fn': 'read_doc'}], {}
        )
        events = await drain(stream)
    return events, client


tool_runs.clear()
events, client = asyncio.run(responses_turn())
outputs = [
    item['output'] for item in client.inputs[-1] if item.get('type') == 'function_call_output'
]
check('Responses: the tool runs on each call', len(tool_runs) == 2)
check(
    'Responses: the repeat reaches the model as a reference',
    len(outputs) == 2 and outputs[0] == BIG and is_ref(outputs[1]),
    [s[:30] for s in outputs],
)
check('Responses: the answer is the same', events[-1].get('content') == 'Xong.', events[-1])

# === 5. the meter on the Usage page counts it
reuse_mod._LOG_POOL.submit(lambda: None).result(timeout=5)  # let the queued meter lines land
import mcp_hub  # noqa: E402

stats = mcp_hub.result_size_stats(7)
by_tool = {(item['source'], item['tool']) for item in stats.get('by_tool') or []}
check(
    'savings from repeats appear in the tool result meter',
    ('naota', 'read_doc') in by_tool and stats['saved_chars'] > 0,
    (by_tool, stats.get('saved_chars')),
)

# === 6. CLI engines (Claude Code, Codex) via the hub
import sys  # noqa: E402
import time  # noqa: E402
import turn_context as tc  # noqa: E402
import turn_lane  # noqa: E402
from tool_result_reuse import (  # noqa: E402
    CliRepeatResults,
    cli_text_for,
    current_turn_id,
    forget_current_turn,
    lean_for_cli,
    turn_id_for_key,
)

ORDERS_TODAY = {'d': 'today'}
cli = CliRepeatResults()
sequence = [cli.text_for('pos_orders', ORDERS_TODAY, BIG) for _ in range(4)]
check(
    'CLI: whole, reference, whole again, reference',
    [s == BIG for s in sequence] == [True, False, True, False] and is_ref(sequence[1]),
    [s[:20] for s in sequence],
)
check(
    'CLI: the reference explains how to get the text again',
    'call again with the same arguments' in sequence[1],
)
check('CLI: new data is sent whole', cli.text_for('pos_orders', ORDERS_TODAY, OTHER) == OTHER)
check(
    'CLI: without a turn there is no record, so whole',
    cli_text_for(None, 'pos_orders', {}, BIG) == BIG,
)


def owner_turn():
    return tc.bind(tc.make('dashboard', la_chu=True))


def lean(turn_id, text=BIG, tool='pos_orders', args=None):
    return lean_for_cli(text, tool, args or {}, turn_id)


with patch.object(reuse_mod, '_shaping_on', return_value=True):
    reuse_mod._switch_cache['ts'] = 0
    token = owner_turn()
    key = tc.issue_key()
    turn_id = turn_id_for_key(key)
    check(
        'CLI: the hub and the compaction signals refer to the same turn',
        bool(turn_id) and turn_id == current_turn_id(),
        turn_id,
    )
    once, twice = lean(turn_id), lean(turn_id)
    check('CLI: a repeat within the turn turns into a reference', once == BIG and is_ref(twice))
    forget_current_turn()
    check('CLI: once the engine has compacted, a repeat is sent whole', lean(turn_id) == BIG)
    indented = json.dumps(data, indent=2)
    check(
        'CLI: plugin JSON is compacted on the CLI path as well',
        json.loads(lean(turn_id, indented, 'crm_list')) == data
        and len(lean(turn_id, indented, 'crm_list', {'x': 1})) < len(indented) * 0.6,
    )
    tc.reset(token)
    check('CLI: a key ends together with its turn', turn_id_for_key(key) is None)

    # A warm engine reuses one lane key over several turns; each turn still has its own record.
    lane = turn_lane.Lane()
    token = owner_turn()
    lane.attach()
    id1 = turn_id_for_key(lane.key)
    lean(id1)
    check('CLI: warm engine, first turn: the repeat is a reference', is_ref(lean(id1)))
    lane.detach()
    tc.reset(token)
    time.sleep(0.01)
    token = owner_turn()
    lane.attach()
    id2 = turn_id_for_key(lane.key)
    check(
        'CLI: warm engine, following turn: a new record, so whole again',
        id2 and id2 != id1 and lean(id2) == BIG,
        (id1, id2),
    )
    lane.detach()
    tc.reset(token)

    # The real hub endpoint, called the way Claude Code and Codex call it.
    async def any_doc(args):
        return BIG

    async def fake_discover(*a, **k):
        spec = {
            'fn': 'pos_orders',
            'server': 'pos',
            'name': 'pos_orders',
            'description': 'orders',
            'schema': {'type': 'object', 'properties': {}},
        }
        return [spec], {'pos_orders': {'call': any_doc}}

    class HubRequest:
        def __init__(self, turn_key, body):
            self.headers = {
                'authorization': f'Bearer {mcp_hub.hub_token()}',
                'x-naota-mode': 'full',
            }
            if turn_key:
                self.headers['x-naota-turn'] = turn_key
            self.body = body

        async def json(self):
            return self.body

    async def call_hub(turn_key):
        params = {'name': 'pos_orders', 'arguments': ORDERS_TODAY}
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': params}
        reply = json.loads(
            (await mcp_hub.handle_http(HubRequest(turn_key, body))).body.decode('utf-8')
        )
        content = (reply.get('result') or {}).get('content') or [{}]
        return content[0].get('text', json.dumps(reply))

    async def hub_turn():
        token = owner_turn()
        try:
            turn_key = tc.issue_key()
            with patch.object(mcp_hub, 'discover_all', fake_discover):
                keyed = [await call_hub(turn_key) for _ in range(3)]
                keyless = [await call_hub(None) for _ in range(2)]
        finally:
            tc.reset(token)
        return keyed, keyless

    keyed, keyless = asyncio.run(hub_turn())
    head = BIG[:40]
    check(
        'hub: whole, reference, whole for a CLI turn',
        [s.startswith(head) for s in keyed] == [True, False, True] and is_ref(keyed[1]),
        [s[:40] for s in keyed],
    )
    check(
        'hub: without a turn key every call gets the whole result',
        all(s.startswith(head) for s in keyless),
        [s[:40] for s in keyless],
    )

    # Codex announces a compaction in its event stream, which drops the turn's record.
    import claude_cli  # noqa: E402

    token = owner_turn()
    turn_id = turn_id_for_key(tc.issue_key())
    lean(turn_id)
    codex_events = [
        {'type': 'thread.started', 'thread_id': 't-1'},
        {'type': 'item.completed', 'item': {'type': 'context_compaction'}},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Xong.'}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 1}},
    ]
    printer = ['import json']
    printer += [f'print(json.dumps({json.dumps(ev)}), flush=True)' for ev in codex_events]
    codex = claude_cli.CodexCLI(cwd=os.environ['NAOTA_STATE_DIR'])
    codex.cli_path = sys.executable
    codex._build_args = lambda: [sys.executable, '-c', '\n'.join(printer)]

    async def codex_turn():
        return [event async for event in codex.query('tóm tắt')]

    asyncio.run(codex_turn())
    check("Codex: a compaction in the stream drops the turn's record", lean(turn_id) == BIG)
    tc.reset(token)

# Claude Code: a wrapper (never claude_sdk_engine.py itself, which stays the qualified source byte
# for byte) adds a PreCompact hook to the SDK options, and that hook drops the turn's record.
import claude_sdk_engine  # noqa: E402
import claude_result_reuse  # noqa: E402
import claude_secret_hook  # noqa: E402

SDK = claude_sdk_engine.ClaudeSDK
if not SDK.pre_tool_hooks_supported():
    print('skip  SDK without hooks')
else:
    check('Claude Code: the wrapper is installed', claude_result_reuse.install())
    claude_secret_hook.install()
    check(
        'Claude Code: the secret hook remains the outermost wrapper',
        getattr(SDK._options, '_naota_secret_hook', False),
    )
    outermost = SDK._options
    claude_result_reuse.install()
    check('Claude Code: a second install stacks nothing', SDK._options is outermost)
    sdk = SDK(system_prompt='x', cwd=os.environ['NAOTA_STATE_DIR'], tag='chat')
    pre_compact = (getattr(sdk._options(), 'hooks', None) or {}).get('PreCompact') or []
    check(
        'Claude Code: there is a PreCompact hook',
        any(claude_result_reuse.compact_hook in (matcher.hooks or []) for matcher in pre_compact),
    )
    with patch.object(reuse_mod, '_shaping_on', return_value=True):
        token = owner_turn()
        turn_id = turn_id_for_key(tc.issue_key())
        lean(turn_id)
        decided = asyncio.run(
            claude_result_reuse.compact_hook({'hook_event_name': 'PreCompact'}, None, None)
        )
        check(
            "Claude Code: the hook decides nothing and drops the turn's record",
            decided == {} and lean(turn_id) == BIG,
        )
        tc.reset(token)

print()
if failed:
    print(f'{len(failed)} FAIL')
    raise SystemExit(1)
print('all ok')
