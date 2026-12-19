"""Fast mode on the API brains: with the bolt on each provider gets its own parameter, with it off
nothing is sent, and a provider that refuses gets exactly one retry without it.

Run: python tests/run.py fast_mode_api

No network: engine.httpx.AsyncClient is swapped for a fake that writes down every request.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
from tempfile import mkdtemp

# Tool loops call the model as a stream by default. This file exercises the tool-loop logic on the
# non-stream path instead (a faked client.post, the server answering with JSON), which is still the
# fallback path. The stream path has its own file: test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
os.environ.setdefault('NAOTA_STATE_DIR', mkdtemp(prefix='naota-fastapi-'))

import engine  # noqa: E402
import fast_mode  # noqa: E402

failures = []


def check(name, cond, extra=''):
    tail = f'  [{extra}]' if extra and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{tail}")
    if not cond:
        failures.append(name)


class AsyncContext:
    """`async with obj` hands back obj itself and never swallows an exception."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class ScriptedReply(AsyncContext):
    """One canned HTTP reply, usable both as a plain response and as a stream context."""

    def __init__(self, status, body='', data=None, lines=None):
        self.status_code, self.text, self.headers = status, body, {}
        self.payload, self.stream_lines = data, list(lines or [])

    async def aread(self):
        return self.text.encode('utf-8')

    async def aiter_lines(self):
        for row in self.stream_lines:
            yield row

    def json(self):
        if self.payload is None:
            return json.loads(self.text or '{}')
        return self.payload


class RecordingClient(AsyncContext):
    """Stands in for httpx.AsyncClient: each request takes the next scripted reply and is logged."""

    replies: list = []
    log: list = []

    def __init__(self, *args, **kwargs):
        """Accepts whatever engine passes (timeouts, limits) and ignores it."""

    @classmethod
    def _take(cls, url, headers, body):
        cls.log.append({'url': url, 'headers': dict(headers or {}), 'json': dict(body or {})})
        return cls.replies.pop(0)

    def stream(self, method, url, headers=None, json=None, **kwargs):
        return self._take(url, headers, json)

    async def post(self, url, headers=None, json=None, **kwargs):
        return self._take(url, headers, json)


engine.httpx.AsyncClient = RecordingClient


async def collect(events):
    return [event async for event in events]


def run(make_stream, replies, on):
    """Run one engine call with the bolt `on`; return (events, requests sent)."""
    RecordingClient.replies, RecordingClient.log = list(replies), []
    token = fast_mode.use(on)
    try:
        events = asyncio.run(collect(make_stream()))
    finally:
        fast_mode.CURRENT.reset(token)
    return events, list(RecordingClient.log)


def ok_stream(lines=()):
    return ScriptedReply(200, lines=list(lines))


def retried_without(sent, field):
    """Exactly two requests went out, and the retry no longer carries `field`."""
    return len(sent) == 2 and field not in sent[1]['json']


MSG = [{'role': 'user', 'content': 'hi'}]
SSE_DONE = ['data: [DONE]']


def tier(sent):
    return sent[0]['json'].get('service_tier')


def last_state(brain):
    return fast_mode.states().get(brain, {}).get('state')


# 1. Anthropic API without tools: the beta header and speed when on; a refusal retries with
# neither.
events, sent = run(
    lambda: engine.anthropic_stream('k', 'claude-opus-5-5', MSG),
    [ScriptedReply(400, 'This model does not support the `speed` parameter.'), ok_stream()],
    True,
)
check(
    'Anthropic: first request carries speed and the beta header',
    bool(sent)
    and sent[0]['json'].get('speed') == 'fast'
    and sent[0]['headers'].get('anthropic-beta') == fast_mode.ANTHROPIC_BETA,
    sent[:1],
)
check(
    'Anthropic: refused, so one retry without speed and without the beta header',
    retried_without(sent, 'speed') and 'anthropic-beta' not in sent[1]['headers'],
    sent,
)
check(
    'Anthropic: the refusal is not shown as an error',
    all(event.get('type') != '_fast_refused' for event in events),
)
check(
    'Anthropic: the fallback is remembered for the tooltip',
    last_state('anthropic-api') == 'fallback',
)
_, sent = run(lambda: engine.anthropic_stream('k', 'claude-opus-5-5', MSG), [ok_stream()], False)
check(
    'Anthropic: bolt off sends neither',
    len(sent) == 1
    and 'speed' not in sent[0]['json']
    and 'anthropic-beta' not in sent[0]['headers'],
)
_, sent = run(lambda: engine.anthropic_stream('k', 'claude-sonnet-5-5', MSG), [ok_stream()], True)
check('Anthropic: unsupported model sends neither', 'speed' not in sent[0]['json'])
_, sent = run(lambda: engine.anthropic_stream('k', '', MSG), [ok_stream()], True)
check(
    'Anthropic: empty model falls back to Sonnet, so no speed is sent',
    'speed' not in sent[0]['json'],
    sent[0]['json'].get('model'),
)

# 2. Streams of the OpenAI-compatible providers.
refusal = ScriptedReply(400, '{"error": {"message": "Unsupported value: service_tier"}}')
_, sent = run(
    lambda: engine.openai_stream('k', 'gpt-6-sol', MSG), [refusal, ok_stream(SSE_DONE)], True
)
check(
    'OpenAI: service_tier fast, then one retry without it after a refusal',
    tier(sent) == 'fast' and retried_without(sent, 'service_tier'),
    sent,
)
_, sent = run(lambda: engine.gemini_stream('k', 'gemini-4-argon', MSG), [ok_stream(SSE_DONE)], True)
check('Gemini: service_tier priority', tier(sent) == 'priority', sent)
_, sent = run(
    lambda: engine.openrouter_stream('k', 'openai/gpt-6', MSG), [ok_stream(SSE_DONE)], True
)
check('OpenRouter: service_tier priority', tier(sent) == 'priority', sent)
_, sent = run(lambda: engine.openai_stream('k', 'gpt-6-sol', MSG), [ok_stream(SSE_DONE)], False)
check('OpenAI: bolt off sends no service_tier', 'service_tier' not in sent[0]['json'])
_, sent = run(lambda: engine.groq_stream('k', 'llama', MSG), [ok_stream(SSE_DONE)], True)
check('Groq has no Fast mode: nothing sent', 'service_tier' not in sent[0]['json'])

# 3. ChatGPT signed in through OAuth (the Responses API).
_, sent = run(
    lambda: engine.openai_responses_stream('tok', 'acc', 'gpt-6.1-sol', MSG),
    [ScriptedReply(400, 'service_tier not allowed for this account'), ok_stream()],
    True,
)
check(
    'ChatGPT OAuth: service_tier priority, retry without after a refusal',
    tier(sent) == 'priority' and retried_without(sent, 'service_tier'),
    sent,
)

# 4. Tool loops, whose rounds do not stream.
ANTH_OK = {
    'content': [{'type': 'text', 'text': 'ok'}],
    'stop_reason': 'end_turn',
    'usage': {'input_tokens': 1, 'output_tokens': 1},
}
CC_OK = {
    'choices': [{'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
    'usage': {},
}
TOOL_ARGS = ('off', [], {})


def anthropic_loop():
    return engine.anthropic_chat_with_mcp('k', 'claude-opus-4-8', MSG, *TOOL_ARGS)


def openai_loop():
    return engine.openai_chat_with_mcp('k', 'gpt-6-sol', MSG, *TOOL_ARGS)


_, sent = run(
    anthropic_loop,
    [
        ScriptedReply(400, 'does not support the `speed` parameter'),
        ScriptedReply(200, data=ANTH_OK),
    ],
    True,
)
check(
    'Anthropic tool loop: speed first, retry without after a refusal',
    sent[0]['json'].get('speed') == 'fast'
    and retried_without(sent, 'speed')
    and 'anthropic-beta' not in sent[1]['headers'],
    sent,
)
_, sent = run(
    openai_loop,
    [ScriptedReply(400, 'invalid service_tier'), ScriptedReply(200, data=CC_OK)],
    True,
)
check(
    'OpenAI tool loop: service_tier fast, retry without after a refusal',
    tier(sent) == 'fast' and retried_without(sent, 'service_tier'),
    sent,
)
fast_mode.remember('openai', 'fallback', 'old')
run(openai_loop, [ScriptedReply(200, data=CC_OK)], True)
check(
    "a successful fast round in a tool loop records 'on', clearing an old fallback",
    last_state('openai') == 'on',
    fast_mode.states(),
)
fast_mode.remember('anthropic-api', 'fallback', 'old')
run(anthropic_loop, [ScriptedReply(200, data=ANTH_OK)], True)
check(
    "Anthropic tool loop success records 'on'",
    last_state('anthropic-api') == 'on',
    fast_mode.states(),
)
_, sent = run(
    lambda: engine.gemini_chat_with_mcp('k', 'gemini-4-argon', MSG, *TOOL_ARGS),
    [ScriptedReply(200, data=CC_OK)],
    True,
)
check('Gemini tool loop: service_tier priority', tier(sent) == 'priority', sent)
_, sent = run(
    lambda: engine.responses_with_mcp('tok', 'acc', 'gpt-6.1-sol', MSG, *TOOL_ARGS),
    [ScriptedReply(400, 'service_tier rejected'), ok_stream()],
    True,
)
check(
    'ChatGPT OAuth tool loop: service_tier priority, retry without after a refusal',
    tier(sent) == 'priority' and len(sent) >= 2 and 'service_tier' not in sent[1]['json'],
    sent,
)

if failures:
    print(f'\nFAIL - test_fast_mode_api: {len(failures)}')
    raise SystemExit(1)
print('\nOK - test_fast_mode_api: all pass')
