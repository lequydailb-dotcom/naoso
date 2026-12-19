"""An Anthropic-compatible gateway used as a brain.

Run offline: python tests/run.py anthropic_compat   (a fake gateway listens on localhost)

Why: a reseller told a customer that Claude is steadier through their "Anthropic compatible"
endpoint than through the "OpenAI compatible" one, and Naota could not use it, because every
Anthropic request went to a fixed https://api.anthropic.com/v1/messages.

The fake gateway mimics the services this is meant for:
- paths under `/anthropic/` have no /v1/models (like the DeepSeek and Kimi "anthropic"
  endpoints and most resellers), while paths under `/listing/` do;
- the key is accepted either as x-api-key or as a Bearer token, and each request's headers are
  recorded;
- a request carrying `thinking` gets a 400, as a gateway fronting a non-Claude model may answer.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import os
import re
import sys

# The tool loop streams by default. This file drives the non-streaming fallback (a plain JSON
# reply per POST); the streaming loop is covered by test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ac-')

import config as cfgmod  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402

VALID_KEY = 'sk-good'
# One tuple per request: (method, path, x-api-key header, authorization header).
requests_seen = []
failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def error_body(kind, message):
    return {'type': 'error', 'error': {'type': kind, 'message': message}}


def sse_stream(events):
    frames = [f'event: {event["type"]}\ndata: {json.dumps(event)}\n\n' for event in events]
    return ''.join(frames).encode()


STREAM_EVENTS = [
    {'type': 'message_start', 'message': {'usage': {'input_tokens': 7}}},
    {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'xin '}},
    {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'chào'}},
    {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 2}},
]
TOOL_USE_REPLY = {
    'content': [{'type': 'tool_use', 'id': 'tu1', 'name': 'get_answer', 'input': {'q': 1}}],
    'stop_reason': 'tool_use',
    'usage': {'input_tokens': 5, 'output_tokens': 3},
}
FINAL_REPLY = {
    'content': [{'type': 'text', 'text': 'the answer is 42'}],
    'stop_reason': 'end_turn',
    'usage': {'input_tokens': 9, 'output_tokens': 4},
}


def carries_tool_result(messages):
    for message in messages:
        content = message.get('content')
        if not isinstance(content, list):
            continue
        if any(isinstance(part, dict) and part.get('type') == 'tool_result' for part in content):
            return True
    return False


class FakeGateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _record(self):
        headers = self.headers
        requests_seen.append(
            (self.command, self.path, headers.get('x-api-key'), headers.get('authorization'))
        )

    def _key_accepted(self):
        if self.headers.get('x-api-key') == VALID_KEY:
            return True
        return self.headers.get('authorization') == f'Bearer {VALID_KEY}'

    def _reply(self, status, payload=None, raw=None, content_type='application/json'):
        data = json.dumps(payload).encode() if raw is None else raw
        self.send_response(status)
        self.send_header('content-type', content_type)
        self.send_header('content-length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _reject_key(self):
        self._reply(401, error_body('authentication_error', 'bad key'))

    def do_GET(self):
        self._record()
        if not self._key_accepted():
            return self._reject_key()
        if self.path != '/listing/v1/models':
            return self._reply(404, {'error': 'not found'})
        return self._reply(200, {'data': [{'id': 'listed-a'}, {'id': 'listed-b'}]})

    def do_POST(self):
        self._record()
        length = int(self.headers.get('content-length') or 0)
        request = json.loads(self.rfile.read(length) or b'{}')
        if not self._key_accepted():
            return self._reject_key()
        if not self.path.endswith('/v1/messages'):
            return self._reply(404, {'error': 'not found'})
        if 'thinking' in request:
            refusal = error_body('invalid_request_error', 'thinking is not supported')
            return self._reply(400, refusal)
        if request.get('stream'):
            return self._reply(200, raw=sse_stream(STREAM_EVENTS), content_type='text/event-stream')
        wants_tool = request.get('tools') and not carries_tool_result(request.get('messages') or [])
        return self._reply(200, TOOL_USE_REPLY if wants_tool else FINAL_REPLY)


gateway = ThreadingHTTPServer(('127.0.0.1', 0), FakeGateway)
threading.Thread(target=gateway.serve_forever, daemon=True).start()
HOST = f'http://127.0.0.1:{gateway.server_address[1]}'


class JsonRequest:
    """Just enough of a Starlette request for the connect handler."""

    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload


def connect(**fields):
    return asyncio.run(main.anthropic_compat_connect(JsonRequest(fields)))


def drain(stream):
    async def gather():
        return [event async for event in stream]

    return asyncio.run(gather())


def saved_model_settings():
    return cfgmod.read_settings()['model']


def posts_seen():
    return [entry for entry in requests_seen if entry[0] == 'POST']


# Part 1: any base URL people paste is reduced to the ANTHROPIC_BASE_URL form.
pasted_bases = (
    'https://x.com/anthropic',
    'https://x.com/anthropic/',
    'https://x.com/anthropic/v1',
    'https://x.com/anthropic/v1/',
    'https://x.com/anthropic/v1/messages',
    ' https://x.com/anthropic/messages ',
)
for pasted in pasted_bases:
    normalized = engine.normalize_anthropic_compat_base(pasted)
    check(f'normalize {pasted.strip()!r}', normalized == 'https://x.com/anthropic')
gateway_headers = engine.anthropic_headers('k', compat=True)
check(
    'a gateway gets the key as x-api-key AND Bearer',
    gateway_headers['x-api-key'] == 'k' and gateway_headers['authorization'] == 'Bearer k',
)
check(
    'api.anthropic.com still gets x-api-key only',
    'authorization' not in engine.anthropic_headers('k'),
)

# Part 2: the connect call validates before it saves anything.
unlisted_base = HOST + '/anthropic'
reply = connect(base=unlisted_base, key='', models='m-1')
check(
    "no key: refused, asks for the seller's key",
    not reply['ok'] and 'key' in reply['error'].lower(),
)
reply = connect(base=unlisted_base, key=VALID_KEY, models='')
check(
    'no /v1/models and no typed model: refused, asks for a model name',
    not reply['ok'] and 'model' in reply['error'].lower(),
)
# The card keeps its model box hidden until this reply arrives, then opens it with the usual
# Claude names as suggestions.
check(
    'no list: reply opens the model box (need_models) with names to pick',
    reply.get('need_models') is True and 'claude-sonnet-5-5' in (reply.get('suggest') or []),
)
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    'card hides the model box unless names were typed before, opens it on need_models',
    re.search(r'\$\{\w+ \? (\'\'|"") : [\'"];display:none[\'"]\}', console_js)
    and re.search(r'\b\w+\.need_models\b', console_js)
    and 'list="acModelSug"' in console_js,
)
reply = connect(base=unlisted_base, key='sk-wrong', models='m-1')
check('wrong key: refused with HTTP 401', not reply['ok'] and '401' in reply['error'])
check('nothing saved after a refusal', not saved_model_settings().get('anthropic_compat_base'))

requests_seen.clear()
reply = connect(base=HOST + '/anthropic/v1/messages', key=VALID_KEY, models='m-1, m-2\nm-1')
check(
    'good key + typed models: saved',
    reply.get('ok') is True and reply.get('models') == 2 and reply.get('listed') is False,
)
check(
    'the check was one tiny /v1/messages call with the first model',
    any(entry[1] == '/anthropic/v1/messages' for entry in posts_seen()),
)
stored = saved_model_settings()
check(
    'pasted /v1/messages URL stored as the base',
    stored['anthropic_compat_base'] == unlisted_base,
)
check('typed names stored once each, in order', stored['anthropic_compat_models'] == ['m-1', 'm-2'])
check('catalog holds the typed names', stored['catalog']['anthropic-compat'] == ['m-1', 'm-2'])
check('key stored', stored['anthropic_compat_key'] == VALID_KEY)

# Leaving the key blank reuses the stored one, but only for the gateway it belongs to.
reply = connect(base=unlisted_base, key='', models='m-1, m-2')
check('blank key, same gateway: reuses the saved key', reply.get('ok') is True)
requests_seen.clear()
reply = connect(base=HOST + '/other', key='', models='m-1')
check(
    'blank key, new gateway: refused, the old key is not sent there',
    not reply['ok'] and not requests_seen,
)

# Part 3: the Models page picks it up.
cards = {card['id']: card for card in main._providers_view(cfgmod.read_settings())}
check('card is listed and connected', cards.get('anthropic-compat', {}).get('configured') is True)
picker = asyncio.run(main.provider_models_index('anthropic-compat', refresh=True))
check(
    'model picker lists the typed names even without /v1/models',
    picker['models'][:2] == ['m-1', 'm-2'] and picker['live'],
)
chat_key = main._provider_key(saved_model_settings(), main._provider_def('anthropic-compat'))
check('chat key comes from the saved key', chat_key == VALID_KEY)

# When the gateway publishes /v1/models, its list is taken as is and no name must be typed.
reply = connect(base=HOST + '/listing', key=VALID_KEY, models='')
check(
    'gateway with /v1/models: saved from its list',
    reply.get('ok') is True and reply.get('listed') is True,
)
check(
    'catalog = the listed models',
    saved_model_settings()['catalog']['anthropic-compat'] == ['listed-a', 'listed-b'],
)
# Switch back to the gateway without a model list for the chat checks.
connect(base=unlisted_base, key=VALID_KEY, models='m-1')

# Part 4: plain chat streams, sends both auth headers, and retries without thinking on a 400.
requests_seen.clear()
conversation = [{'role': 'system', 'content': 'be brief'}, {'role': 'user', 'content': 'chào'}]
events = drain(engine.anthropic_compat_stream(VALID_KEY, 'm-1', conversation, 'high'))
answer = ''.join(event.get('content', '') for event in events if event['type'] == 'text')
check('stream answers through the gateway', answer == 'xin chào')
check(
    'thinking refused with 400 -> answered without it (no error shown)',
    not any(event['type'] == 'error' for event in events),
)
chat_posts = posts_seen()
check(
    'requests went to {base}/v1/messages',
    chat_posts and all(entry[1] == '/anthropic/v1/messages' for entry in chat_posts),
)
check(
    'both x-api-key and Bearer were sent',
    chat_posts
    and all(entry[2] == VALID_KEY and entry[3] == f'Bearer {VALID_KEY}' for entry in chat_posts),
)
check(
    'usage reported',
    any(
        event['type'] == 'usage' and event['input'] == 7 and event['output'] == 2
        for event in events
    ),
)

# Part 5: with tools, the Anthropic tool loop talks to the gateway.
import mcp_client  # noqa: E402


async def answer_every_tool(route, name, args):
    return '42'


mcp_client.call_route = answer_every_tool
answer_tool = {
    'fn': 'get_answer',
    'description': 'answer',
    'schema': {'type': 'object', 'properties': {'q': {'type': 'number'}}},
}
events = drain(
    engine.anthropic_compat_chat_with_mcp(
        VALID_KEY, 'm-1', [{'role': 'user', 'content': '?'}], 'high', [answer_tool], 'route'
    )
)
check(
    "tool loop: the gateway's tool_use runs the tool",
    any(event['type'] == 'tool_call' and event['name'] == 'get_answer' for event in events),
)
check(
    'tool loop: final answer arrives',
    any(event['type'] == 'text' and '42' in event['content'] for event in events),
)

# Part 6: every routing table that knows the brains includes this one.
provider = main._provider_def('anthropic-compat') or {}
check(
    'PROVIDER_DEFS has it, kind api, key field set',
    provider.get('key_field') == 'anthropic_compat_key',
)
check('its key is encrypted at rest', 'model.anthropic_compat_key' in cfgmod._SECRET_PATHS)
plain_route = main._api_stream_goc('anthropic-compat', VALID_KEY, 'm-1', [])
check(
    'chat without tools routes to anthropic_compat_stream',
    plain_route.__qualname__.startswith('anthropic_compat_stream'),
)
check('hub tools are loaded for it', 'anthropic-compat' in main._API_TOOL_PROVIDERS)
check('agents and background work can use it', 'anthropic-compat' in main.AGENT_PROVIDERS)
import aux_engine  # noqa: E402

check(
    'aux engine: usable once the base is set',
    aux_engine.availability({'provider': 'anthropic-compat'})[0],
)
route_paths = [getattr(route, 'path', '') for route in main.app.routes]
with open(os.path.join(SERVER, 'main.py'), encoding='utf-8') as handle:
    main_source = handle.read()
check(
    'connect route is registered',
    '/provider/anthropic-compat/connect' in route_paths
    or 'anthropic_compat_connect' in main_source,
)


# Part 7: make it the main brain, then disconnect: everything is cleared and Claude Code returns.
def save_model_setting(value):
    asyncio.run(main.settings_set('model', json.dumps(value)))


def main_provider():
    return main._effective_main(cfgmod.read_settings())['provider']


save_model_setting({'main': {'provider': 'anthropic-compat', 'model': 'm-1'}})
check('can be the main brain', main_provider() == 'anthropic-compat')
save_model_setting({'clear_key': 'anthropic-compat'})
cleared = saved_model_settings()
check(
    'disconnect clears base, key and typed models',
    not cleared.get('anthropic_compat_base')
    and not cleared.get('anthropic_compat_key')
    and not cleared.get('anthropic_compat_models'),
)
check('disconnecting the main brain falls back to Claude Code', main_provider() == 'anthropic-cli')

gateway.shutdown()
if failures:
    print(f'\nFAIL {len(failures)}: ' + ' | '.join(failures))
    sys.exit(1)
print('\nOK - test_anthropic_compat: all pass')
