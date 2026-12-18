"""Malformed tool-call arguments from API models are repaired, or refused back to the model, never run empty.

    python tests/run.py tool_args_repair     (no network: a fake server runs on localhost)

Before 1.113.0 the API tool loops (Chat Completions and Responses) ran a tool with NO arguments whenever
the model's arguments string was not valid JSON, and kept the broken string in the history.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tar-')

import engine  # noqa: E402
from tool_args_repair import parse_tool_arguments, wire_arguments  # noqa: E402

fails = []


def check(name, ok, extra=None):
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok or extra is None else f'  [{extra}]'))
    if not ok:
        fails.append(name)


# ─────────── 1. The parser on its own ───────────
check('valid JSON passes through', parse_tool_arguments('{"a": 1}') == ({'a': 1}, None))
check('a dict passes through', parse_tool_arguments({'a': 1}) == ({'a': 1}, None))
check(
    "empty, None and 'None' mean no arguments",
    all(parse_tool_arguments(x) == ({}, None) for x in ('', '  ', None, 'None')),
)
check(
    'a dropped comma between members is repaired',
    parse_tool_arguments('{"to": "Lan" "text": "Hello: 9h"}')
    == ({'to': 'Lan', 'text': 'Hello: 9h'}, None),
)
check(
    'several dropped commas are repaired',
    parse_tool_arguments('{"a": 1 "b": 2 "c": [1 2 3]}')
    == ({'a': 1, 'b': 2, 'c': [1, 2, 3]}, None),
)
check(
    'a trailing comma is repaired',
    parse_tool_arguments('{"a": 1, "b": [1, 2,],}') == ({'a': 1, 'b': [1, 2]}, None),
)
check(
    'a raw newline inside a string is accepted',
    parse_tool_arguments('{"text": "line one\nline two"}')
    == ({'text': 'line one\nline two'}, None),
)
args, err = parse_tool_arguments('{"path": "notes.md", "content": "half of the te')
check(
    'truncated arguments are refused, not closed and run',
    args is None and err and 'NOT run' in err,
    err,
)
check('the refusal echoes what was received', '"path": "notes.md"' in (err or ''))
args, err = parse_tool_arguments('[1, 2]')
check(
    'a JSON array is refused as not an object', args is None and 'not a JSON object' in (err or '')
)
args, err = parse_tool_arguments('{"key": "sk-abcdefghijklmnopqrstuvwxyz0123456789" oops')
check(
    'a secret in the echo is masked',
    args is None and 'sk-abcdefghijklmnopqrstuvwxyz0123456789' not in err,
    err,
)
args, err = parse_tool_arguments('{"x": "' + 'a' * 5000)
check('the echo is bounded', args is None and len(err) < 700, len(err or ''))
check('history gets valid JSON for a refused call', wire_arguments('{"a": ', None) == '{}')
check(
    'history gets the repaired object for a repaired call',
    wire_arguments('{"t": "Chào" "n": 1}', {'t': 'Chào', 'n': 1}) == '{"t": "Chào", "n": 1}',
)
check(
    'a valid arguments string is kept byte for byte (prompt cache)',
    wire_arguments('{ "a" :1 }', {'a': 1}) == '{ "a" :1 }',
)


# ─────────── 2. The real tool loops, against a fake server ───────────
SEEN = []
PLAN = []


def sse(h, events):
    h.send_response(200)
    h.send_header('Content-Type', 'text/event-stream')
    h.end_headers()
    for ev in events:
        h.wfile.write(b'data: ' + json.dumps(ev, ensure_ascii=False).encode() + b'\n\n')
    h.wfile.write(b'data: [DONE]\n\n')


class _Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        SEEN.append(body)
        PLAN.pop(0)(self, body)


_srv = ThreadingHTTPServer(('127.0.0.1', 0), _Fake)
threading.Thread(target=_srv.serve_forever, daemon=True).start()
engine.OPENAI_URL = f'http://127.0.0.1:{_srv.server_address[1]}/v1/chat/completions'

TOOLS = [
    {
        'fn': 'send_note',
        'server': 'naota',
        'name': 'send_note',
        'description': 'send a note',
        'schema': {
            'type': 'object',
            'properties': {'to': {'type': 'string'}, 'text': {'type': 'string'}},
        },
    }
]
CALLS = []


async def _call(args):
    CALLS.append(args)
    return 'sent'


ROUTE = {'send_note': {'call': _call}}
ASK = [{'role': 'user', 'content': 'send Lan a note'}]


def cc(*chunks):
    return [{'id': 'c1', 'choices': [{'index': 0, 'delta': d}]} for d in chunks]


def tool_chunk(call_id, arguments):
    return {
        'tool_calls': [
            {
                'index': 0,
                'id': call_id,
                'type': 'function',
                'function': {'name': 'send_note', 'arguments': arguments},
            }
        ]
    }


async def collect(gen):
    return [ev async for ev in gen]


async def run():
    PLAN[:] = [
        lambda h, b: sse(h, cc(tool_chunk('t1', '{"to": "Lan" "text": "Hi"}'))),
        lambda h, b: sse(h, cc({'content': 'Done.'})),
    ]
    SEEN.clear()
    CALLS.clear()
    await collect(engine.openai_chat_with_mcp('k', 'm', ASK, 'off', TOOLS, ROUTE))
    check(
        'Chat Completions: a dropped comma is repaired and the tool runs with the real arguments',
        CALLS == [{'to': 'Lan', 'text': 'Hi'}],
        CALLS,
    )
    asst = [m for m in SEEN[1]['messages'] if m.get('role') == 'assistant'][-1]
    check(
        'Chat Completions: the next request carries valid JSON arguments',
        json.loads(asst['tool_calls'][0]['function']['arguments']) == {'to': 'Lan', 'text': 'Hi'},
        asst,
    )

    PLAN[:] = [
        lambda h, b: sse(h, cc(tool_chunk('t2', '{"to": "Lan", "text": "Meeting at'))),
        lambda h, b: sse(h, cc({'content': 'Sorry.'})),
    ]
    SEEN.clear()
    CALLS.clear()
    evs = await collect(engine.openai_chat_with_mcp('k', 'm', ASK, 'off', TOOLS, ROUTE))
    check('Chat Completions: truncated arguments never run the tool', CALLS == [], CALLS)
    check(
        'Chat Completions: no tool_call event for a refused call',
        not [e for e in evs if e['type'] == 'tool_call'],
    )
    tool_msgs = [m for m in SEEN[1]['messages'] if m.get('role') == 'tool']
    check(
        'Chat Completions: the model is told the call was not run',
        len(tool_msgs) == 1
        and tool_msgs[0]['tool_call_id'] == 't2'
        and 'NOT run' in tool_msgs[0]['content'],
        tool_msgs,
    )
    asst = [m for m in SEEN[1]['messages'] if m.get('role') == 'assistant'][-1]
    check(
        'Chat Completions: the refused call is sent back as {} so the request stays valid',
        asst['tool_calls'][0]['function']['arguments'] == '{}',
        asst,
    )


asyncio.run(run())

# ─────────── 3. The Responses loop uses the same parser ───────────
src = (ROOT / 'server' / 'engine.py').read_text(encoding='utf-8')
check(
    'no tool loop falls back to running a tool with {} on a JSON error',
    'except json.JSONDecodeError:\n                    args = {}' not in src
    and 'except json.JSONDecodeError:\n                        args = {}' not in src,
)
check(
    'the Responses loop parses through tool_args_repair',
    "tool_args_repair.parse_tool_arguments(call.get('arguments'))" in src,
)

_srv.shutdown()
if fails:
    raise SystemExit(f'\nFAIL - test_tool_args_repair: {len(fails)} failures')
print('\nOK - test_tool_args_repair: all pass')
