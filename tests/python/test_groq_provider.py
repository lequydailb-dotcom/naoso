"""Regression guard: the Groq provider is wired into EVERY layer, with no spot forgotten.

A new provider has to appear in seven separate places: PROVIDER_DEFS, the default config, the
list of secret keys, _api_stream, _api_stream_mcp, aux_engine and the KEYFIELD table of the UI.
Missing any one fails silently: the provider shows on the Models page but chat falls through to
the default branch, or the key is stored unencrypted, or choosing it for background work raises
KeyError once a background job runs.

Groq speaks the OpenAI compatible API, so it shares `_openai_compat_stream` / `_cc_tool_loop`
with OpenAI and Gemini. This file pins the WIRING only; the shared loop has its own tests.

Run it with:
    .venv/Scripts/python.exe tests/python/test_groq_provider.py
"""

import asyncio
import json
import os
import re

# Tool loops stream from the model by default. Here the loop is exercised on the non streaming
# path instead (a fake server answering plain JSON), which still exists as the fallback. The
# streaming path is covered by test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-groq-test-'))

import aux_engine  # noqa: E402
import config as cfgmod  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402

MODEL = 'llama-3.3-70b-versatile'
KEY = 'gsk_test'
CONSOLE_JS = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
failures = []


def check(label: str, passed: bool) -> None:
    print(('PASS: ' if passed else 'FAIL: ') + label)
    if not passed:
        failures.append(label)


def user_says(text):
    return [{'role': 'user', 'content': text}]


# 1. Wiring: Groq is present in every table
by_id = {provider['id']: provider for provider in main.PROVIDER_DEFS}
check('listed in PROVIDER_DEFS', 'groq' in by_id)
groq_def = by_id.get('groq') or {}
check('kind=api (talks to the API directly)', groq_def.get('kind') == 'api')
check('declares the right key_field', groq_def.get('key_field') == 'groq_api_key')
check(
    'ships default models so the picker is not empty before any network call',
    len(groq_def.get('default_models') or []) > 0,
)

model_defaults = cfgmod._DEFAULT['model']
check('config has a groq_api_key slot', 'groq_api_key' in model_defaults)
check('config has a groq catalog', 'groq' in model_defaults['catalog'])
check(
    'the Groq key is on the ENCRYPTED list (otherwise it lands on disk in plain text)',
    'model.groq_api_key' in cfgmod._SECRET_PATHS,
)

check('aux_engine treats groq as an API provider', 'groq' in aux_engine.API_PROVIDERS)
check('aux_engine maps its key field', aux_engine._KEY_FIELD.get('groq') == 'groq_api_key')

key_field_entry = re.search(r'[\'"]groq[\'"]: [\'"]groq_api_key[\'"]', CONSOLE_JS)
check('the UI knows which key field belongs to groq', key_field_entry is not None)

check('_api_label gives a readable name', main._api_label('groq') == 'Groq')
picked = {'model': {}}
main._set_main_model(picked, 'groq', MODEL)
check(
    '_set_main_model writes both engine and main',
    picked['model']['engine'] == 'groq'
    and picked['model']['main'] == {'provider': 'groq', 'model': MODEL},
)


# 2. A real round trip against a fake Groq server
SEEN = []

TOOL_CALL_REPLY = {
    'role': 'assistant',
    'content': None,
    'tool_calls': [
        {
            'id': 'c1',
            'type': 'function',
            'function': {'name': 'naota_connections', 'arguments': '{}'},
        }
    ],
}
FINAL_REPLY = {'role': 'assistant', 'content': 'Đã gọi tool xong'}


class _FakeGroq(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _stream_greeting(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        for piece in ('Xin ', 'chào ', 'từ Groq'):
            chunk = {'choices': [{'delta': {'content': piece}}]}
            self.wfile.write(b'data: ' + json.dumps(chunk).encode() + b'\n\n')
        self.wfile.write(b'data: [DONE]\n\n')

    def _send_json(self, payload):
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        SEEN.append({'auth': self.headers.get('Authorization'), 'body': body})
        if body.get('stream'):
            self._stream_greeting()
            return
        # Ask for the tool on the first tool round, answer in words once a tool result is in.
        wants_tool = bool(body.get('tools')) and not any(
            message.get('role') == 'tool' for message in body['messages']
        )
        self._send_json(
            {
                'choices': [
                    {
                        'message': TOOL_CALL_REPLY if wants_tool else FINAL_REPLY,
                        'finish_reason': 'tool_calls' if wants_tool else 'stop',
                    }
                ],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5},
            }
        )


fake_server = HTTPServer(('127.0.0.1', 0), _FakeGroq)
threading.Thread(target=fake_server.serve_forever, daemon=True).start()
fake_port = fake_server.server_address[1]
engine.GROQ_URL = f'http://127.0.0.1:{fake_port}/openai/v1/chat/completions'

TOOLS = [
    {
        'fn': 'naota_connections',
        'server': 'naota',
        'name': 'naota_connections',
        'description': 'liệt kê nguồn',
        'schema': {'type': 'object', 'properties': {}, 'required': []},
    }
]


async def _list_connections(_args):
    return 'Kết nối: POS, Lịch'


ROUTE = {'naota_connections': {'call': _list_connections}}


async def _round_trips():
    streamed = ''
    async for event in engine.groq_stream(KEY, MODEL, user_says('chào'), 'off'):
        if event['type'] == 'text':
            streamed += event['content']
    check(f'plain chat streams text (got {streamed!r})', streamed == 'Xin chào từ Groq')

    event_types = []
    tools_called = []
    async for event in engine.groq_chat_with_mcp(
        KEY, MODEL, user_says('có nguồn nào'), 'off', TOOLS, ROUTE
    ):
        event_types.append(event['type'])
        if event['type'] == 'tool_call':
            tools_called.append(event.get('name'))
    check('the MCP tool loop calls the tool', tools_called == ['naota_connections'])
    check('and answers in text once the tool result is back', 'text' in event_types)

    # Groq rejects reasoning_effort with a 400 on ordinary models, so it is sent per model.
    for model, expected in ((MODEL, None), ('qwen3-32b', 'high')):
        SEEN.clear()
        async for _ in engine.groq_chat_with_mcp(KEY, model, user_says('x'), 'high', TOOLS, ROUTE):
            pass
        sent = SEEN[0]['body'].get('reasoning_effort')
        check(f'reasoning_effort for {model} = {expected!r} (got {sent!r})', sent == expected)
    check('the key travels as a Bearer header', SEEN[0]['auth'] == 'Bearer gsk_test')


asyncio.run(_round_trips())


def _close(generator):
    if hasattr(generator, 'aclose'):
        generator.aclose()


# _api_stream / _api_stream_mcp must reach the Groq function and not the fallback branch (the
# last branch of _api_stream_goc is anthropic_stream: a miss would send Groq chats to Anthropic).
raw_stream = main._api_stream_goc('groq', 'k', 'm', user_says('x'), 'off')
check('_api_stream picks the Groq generator', raw_stream.__qualname__.startswith('groq_stream'))
_close(raw_stream)

# A real chat turn must also go through the retry layer, not the bare generator: giving up on a
# single 429 from the provider really happened to a dedicated bot.
wrapped = main._api_stream('groq', 'k', 'm', user_says('x'), 'off')
check(
    '_api_stream is wrapped in the retry on temporary failure layer',
    wrapped.__qualname__.startswith('thu_lai_khi_tam_thoi'),
)
_close(wrapped)


if failures:
    raise SystemExit(f'\nFAIL - test_groq_provider: {len(failures)} lỗi')
print('\nOK - test_groq_provider: tất cả pass')
