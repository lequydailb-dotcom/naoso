"""Regression guard: DeepSeek is wired through every layer, and its thinking mode can never break a
chat turn.

Wiring: a new provider touches many separate tables (PROVIDER_DEFS, config defaults, the list of
encrypted secrets, _api_stream, _api_stream_mcp, aux_engine, the dashboard KEYFIELD and
MCP_PROVIDERS). Forgetting one fails quietly: the card appears on the Models page while chat falls
through to some other provider, or the key is written to disk in clear text.

Thinking mode is where DeepSeek parts ways with the other OpenAI-compatible providers here:
  - it is ON unless told otherwise, so "off" has to send `thinking: {type: disabled}`;
  - when `tools` are sent, each earlier assistant message needs its `reasoning_content`, or 400;
  - forcing a tool (a named tool_choice or "required") is a 400 while thinking.
The fake server further down enforces those three rules as the DeepSeek docs state them.

Run:
    .venv/Scripts/python.exe tests/python/test_deepseek_provider.py
"""

import asyncio
import inspect
import json
import os
import re

# The tool loop calls the model in streaming mode by default. This file exercises the tool loop
# on the non-streaming path (a fake server answering plain JSON), which remains the fallback; the
# streaming path is covered by test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-deepseek-test-'))

import aux_engine  # noqa: E402
import config as cfgmod  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402
import resonance  # noqa: E402
import vision_input  # noqa: E402

CONSOLE_JS = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
DISABLED = {'type': 'disabled'}

failures = []


def check(label: str, passed: bool) -> None:
    print(('PASS: ' if passed else 'FAIL: ') + label)
    if not passed:
        failures.append(label)


def mcp_provider_ids(source):
    """Provider ids in console.js's MCP_PROVIDERS array, in their order."""
    found = re.search(r'const MCP_PROVIDERS = \[([^\]]*)\];', source)
    if not found:
        return []
    return re.findall(r'[\'"]([\w-]+)[\'"]', found.group(1))


# Part 1: wiring.
provider_defs = {entry['id']: entry for entry in main.PROVIDER_DEFS}
check('in PROVIDER_DEFS', 'deepseek' in provider_defs)
deepseek_def = provider_defs.get('deepseek') or {}
offline_models = deepseek_def.get('default_models') or []
check('kind=api', deepseek_def.get('kind') == 'api')
check('key_field is deepseek_api_key', deepseek_def.get('key_field') == 'deepseek_api_key')
check('offline default models exist', len(offline_models) > 0)
check(
    'retired model ids are not offered',
    not {'deepseek-chat', 'deepseek-reasoner'} & set(offline_models),
)
check(
    'default model is in the offline list',
    engine.DEEPSEEK_DEFAULT_MODEL in deepseek_def.get('default_models', []),
)

model_defaults = cfgmod._DEFAULT['model']
check('config has deepseek_api_key', 'deepseek_api_key' in model_defaults)
check('config has a deepseek catalog', 'deepseek' in model_defaults['catalog'])
check(
    'key is in the ENCRYPTED list (otherwise it lands on disk in plaintext)',
    'model.deepseek_api_key' in cfgmod._SECRET_PATHS,
)
check('key is saved/masked through PROVIDER_DEFS', 'deepseek_api_key' in main._PROVIDER_KEY_FIELDS)

check('aux_engine treats deepseek as an API provider', 'deepseek' in aux_engine.API_PROVIDERS)
check('aux_engine maps the key field', aux_engine._KEY_FIELD.get('deepseek') == 'deepseek_api_key')
usable, reason = aux_engine.availability({'provider': 'deepseek'}, {'model': {}})
check('background work without a key says so up front', usable is False and bool(reason))
usable, _ = aux_engine.availability(
    {'provider': 'deepseek'}, {'model': {'deepseek_api_key': 'sk-x'}}
)
check('background work with a key is available', usable is True)
check('agents can run on deepseek', 'deepseek' in main.AGENT_PROVIDERS)

key_field_entry = re.search(r'[\'"]deepseek[\'"]: [\'"]deepseek_api_key[\'"]', CONSOLE_JS)
check('dashboard knows the key field', key_field_entry is not None)
tool_providers = mcp_provider_ids(CONSOLE_JS)
if 'deepseek' in tool_providers:
    spot = tool_providers.index('deepseek')
    neighbours = tool_providers[spot - 1 : spot + 2]
else:
    neighbours = None
check(
    "dashboard does not show the 'no tools' banner for deepseek",
    neighbours == ['groq', 'deepseek', 'ollama'],
)
check(
    'image input allowed (fallback drops images for text-only models)',
    vision_input.supported('deepseek'),
)
check('Resonance can set goals on deepseek', resonance.engine_support('deepseek')['goal'] is True)

claude_md = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
check(
    'CLAUDE.md names DeepSeek among the brains (it is the system prompt of every chat turn)',
    'Eleven brains' in claude_md and 'Groq, DeepSeek, Ollama' in claude_md,
)
check('CLAUDE.md counts seven API engines', 'The seven API engines' in claude_md)

check('_api_label is human-readable', main._api_label('deepseek') == 'DeepSeek')
settings = {'model': {}}
main._set_main_model(settings, 'deepseek', 'deepseek-flash')
check(
    '_set_main_model writes engine + main',
    settings['model']['engine'] == 'deepseek'
    and settings['model']['main'] == {'provider': 'deepseek', 'model': 'deepseek-flash'},
)

# The owner chat path, the bot path and the tool-less path each have to name DeepSeek. The final
# branch of `_api_stream_mcp` is Ollama and that of `_api_stream_goc` is Anthropic, so a missing
# branch ships a DeepSeek key and model name to another company.
mcp_stream_source = inspect.getsource(main._api_stream_mcp)
branch_at = mcp_stream_source.find('if prov == "deepseek":\n')
branch_text = mcp_stream_source[branch_at : branch_at + 200]
check(
    '_api_stream_mcp has its own deepseek branch calling deepseek_chat_with_mcp',
    branch_at >= 0 and branch_text.find('engine.deepseek_chat_with_mcp(') > 0,
)
# The bot path keeps each API provider's tool loop in one table that `_bot_stream_co_tool` reads.
check(
    '_bot_stream_co_tool has its own deepseek entry calling deepseek_chat_with_mcp',
    main._BOT_API_TOOL_LOOPS.get('deepseek') == 'deepseek_chat_with_mcp'
    and callable(getattr(main.engine, 'deepseek_chat_with_mcp', None))
    and '_BOT_API_TOOL_LOOPS.get(prov)' in inspect.getsource(main._bot_stream_co_tool),
)
check(
    '_api_stream_mcp discovers hub tools for deepseek',
    'deepseek' in main._API_TOOL_PROVIDERS
    and 'wants_tools = prov in _API_TOOL_PROVIDERS' in mcp_stream_source,
)
plain_generator = main._api_stream_goc(
    'deepseek', 'k', 'm', [{'role': 'user', 'content': 'x'}], 'off'
)
check(
    '_api_stream picks the DeepSeek generator',
    plain_generator.__qualname__.startswith('deepseek_stream'),
)

# Part 2: the thinking switch.
check(
    'off sends thinking disabled explicitly (DeepSeek thinks by default)',
    engine._deepseek_thinking('off') == {'thinking': DISABLED},
)
check('empty level counts as off', engine._deepseek_thinking('') == {'thinking': DISABLED})
LEVEL_TO_EFFORT = (
    ('low', 'low'),
    ('medium', 'high'),
    ('high', 'high'),
    ('xhigh', 'max'),
    ('ultra', 'max'),
)
for level, effort in LEVEL_TO_EFFORT:
    check(
        f'{level} -> thinking enabled, effort {effort}',
        engine._deepseek_thinking(level)
        == {'thinking': {'type': 'enabled'}, 'reasoning_effort': effort},
    )

# Part 3: runs against a fake DeepSeek server.
REQUESTS = []
TOOL_CHOICE_ERROR = 'tool_choice is not supported in thinking mode'
MISSING_REASONING_ERROR = (
    'The reasoning_content in the thinking mode must be passed back to the API.'
)


def is_thinking(body):
    return (body.get('thinking') or {}).get('type', 'enabled') == 'enabled'


def tool_call_message():
    call = {
        'id': 'c1',
        'type': 'function',
        'function': {'name': 'naota_connections', 'arguments': '{}'},
    }
    return {'role': 'assistant', 'content': '', 'tool_calls': [call]}


class FakeDeepSeek(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply_json(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def reply_stream(self, body):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        deltas = [{'reasoning_content': 'hmm'}] if is_thinking(body) else []
        deltas += [{'content': piece} for piece in ('Xin ', 'chào ', 'từ DeepSeek')]
        for delta in deltas:
            chunk = {'choices': [{'delta': delta}]}
            self.wfile.write(b'data: ' + json.dumps(chunk).encode() + b'\n\n')
        self.wfile.write(b'data: [DONE]\n\n')

    def thinking_rule_broken(self, body):
        """The 400 message DeepSeek would send for this request, or None."""
        if not (is_thinking(body) and body.get('tools')):
            return None
        if body.get('tool_choice') not in (None, 'auto', 'none'):
            return TOOL_CHOICE_ERROR
        for message in body['messages']:
            if message.get('role') == 'assistant' and not message.get('reasoning_content'):
                return MISSING_REASONING_ERROR
        return None

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        REQUESTS.append({'auth': self.headers.get('Authorization'), 'body': body})
        if body.get('stream'):
            self.reply_stream(body)
            return
        problem = self.thinking_rule_broken(body)
        if problem:
            return self.reply_json(400, {'error': {'message': problem}})
        wants_tool = bool(body.get('tools')) and not any(
            message.get('role') == 'tool' for message in body['messages']
        )
        if wants_tool:
            message = tool_call_message()
        else:
            message = {'role': 'assistant', 'content': 'Đã gọi tool xong'}
        if is_thinking(body):
            message['reasoning_content'] = 'nghĩ một chút'
        self.reply_json(
            200,
            {
                'choices': [
                    {'message': message, 'finish_reason': 'tool_calls' if wants_tool else 'stop'}
                ],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5},
            },
        )


fake_server = HTTPServer(('127.0.0.1', 0), FakeDeepSeek)
threading.Thread(target=fake_server.serve_forever, daemon=True).start()
engine.DEEPSEEK_URL = f'http://127.0.0.1:{fake_server.server_address[1]}/chat/completions'

TOOLS = [
    {
        'fn': 'naota_connections',
        'server': 'naota',
        'name': 'naota_connections',
        'description': 'liệt kê nguồn',
        'schema': {'type': 'object', 'properties': {}, 'required': []},
    }
]


async def list_connections(_args):
    return 'Kết nối: POS, Lịch'


ROUTE = {'naota_connections': {'call': list_connections}}


async def collect(generator):
    return [event async for event in generator]


def answer_text(events):
    return ''.join(event.get('content', '') for event in events if event['type'] == 'text')


def has_error(events):
    return any(event['type'] == 'error' for event in events)


def tool_calls(events):
    return [event.get('name') for event in events if event['type'] == 'tool_call']


def bodies():
    return [request['body'] for request in REQUESTS]


def user_turn(text):
    return [{'role': 'user', 'content': text}]


async def stream_once(level):
    REQUESTS.clear()
    return await collect(
        engine.deepseek_stream('sk-test', 'deepseek-flash', user_turn('chào'), level)
    )


async def tool_loop(model, history, level):
    REQUESTS.clear()
    return await collect(
        engine.deepseek_chat_with_mcp('sk-test', model, history, level, TOOLS, ROUTE)
    )


async def fake_server_runs():
    # Plain stream, thinking off: only the answer, the explicit off switch, no effort field.
    events = await stream_once('off')
    check(
        f'plain stream yields the answer (got {answer_text(events)!r})',
        answer_text(events) == 'Xin chào từ DeepSeek',
    )
    sent = REQUESTS[0]['body']
    check(
        'plain stream off: thinking disabled, no reasoning_effort',
        sent.get('thinking') == DISABLED and 'reasoning_effort' not in sent,
    )
    check('key goes in a Bearer header', REQUESTS[0]['auth'] == 'Bearer sk-test')

    # Plain stream, thinking on: reasoning_content stays OUT of the answer.
    events = await stream_once('high')
    check('thinking stream hides reasoning_content', answer_text(events) == 'Xin chào từ DeepSeek')
    sent = REQUESTS[0]['body']
    check(
        'thinking stream sends enabled + effort',
        sent.get('thinking') == {'type': 'enabled'} and sent.get('reasoning_effort') == 'high',
    )

    # Tool loop, thinking off.
    events = await tool_loop('deepseek-flash', user_turn('có nguồn nào'), 'off')
    check('tool loop off: tool called', tool_calls(events) == ['naota_connections'])
    check('tool loop off: final text', answer_text(events) == 'Đã gọi tool xong')
    check(
        'tool loop off: EVERY request says thinking disabled',
        len(REQUESTS) == 2 and all(body.get('thinking') == DISABLED for body in bodies()),
    )

    # Tool loop, thinking on, fresh conversation: reasoning_content has to be sent back.
    events = await tool_loop('deepseek-v4-pro', user_turn('có nguồn nào'), 'high')
    check('tool loop thinking: no error', not has_error(events))
    check('tool loop thinking: final text', answer_text(events) == 'Đã gọi tool xong')
    check(
        'tool loop thinking: stayed in thinking mode (2 requests, no fallback)',
        len(REQUESTS) == 2 and all(is_thinking(body) for body in bodies()),
    )
    replayed = [
        message for message in REQUESTS[1]['body']['messages'] if message.get('role') == 'assistant'
    ]
    check(
        'tool loop thinking: assistant tool-call message carries reasoning_content back',
        replayed and replayed[-1].get('reasoning_content') == 'nghĩ một chút',
    )

    # Tool loop, thinking on, with history from an earlier turn that has no reasoning_content
    # (Naota never kept it). DeepSeek answers 400; Naota must fall back to normal mode instead of
    # failing the turn.
    history = [
        {'role': 'user', 'content': 'chào'},
        {'role': 'assistant', 'content': 'Chào anh'},
        {'role': 'user', 'content': 'có nguồn nào'},
    ]
    events = await tool_loop('deepseek-flash', history, 'high')
    check('old history: no error event', not has_error(events))
    check(
        'old history: says it switched to normal mode', 'naota_thinking_off' in tool_calls(events)
    )
    check(
        'old history: still answers with the tool result', answer_text(events) == 'Đã gọi tool xong'
    )
    check(
        'old history: requests after the 400 have thinking disabled',
        all(body.get('thinking') == DISABLED for body in bodies()[1:]),
    )
    check(
        "old history: caller's history is not mutated",
        history[1] == {'role': 'assistant', 'content': 'Chào anh'},
    )

    # A turn that has to force a tool runs with thinking off from its first request.
    events = await tool_loop(
        'deepseek-flash', user_turn('kiểm tra doanh thu hôm nay trên POS'), 'high'
    )
    first = REQUESTS[0]['body'] if REQUESTS else None
    check(
        'forced tool: first request already has thinking off + tool_choice',
        first is not None
        and first.get('thinking') == DISABLED
        and first.get('tool_choice') is not None,
    )
    check('forced tool: no error', not has_error(events))

    # The single forced-tool planner: thinking off whatever level the user picked.
    REQUESTS.clear()
    tool_spec = {
        'type': 'function',
        'function': {
            'name': 'naota_connections',
            'description': 'x',
            'parameters': {'type': 'object', 'properties': {}},
        },
    }
    plan = await engine.single_tool_plan(
        'deepseek', 'sk-test', 'deepseek-flash', user_turn('x'), 'high', tool_spec
    )
    check(
        f'single_tool_plan works on deepseek (status {plan.get("status")!r})',
        plan.get('status') == 'ok',
    )
    first = REQUESTS[0]['body'] if REQUESTS else None
    check(
        'single_tool_plan sends thinking disabled',
        first is not None and first.get('thinking') == DISABLED and 'reasoning_effort' not in first,
    )


asyncio.run(fake_server_runs())

if failures:
    raise SystemExit(f'\nFAIL - test_deepseek_provider: {len(failures)} failed')
print('\nOK - test_deepseek_provider: all passed')
