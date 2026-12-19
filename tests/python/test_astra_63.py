"""Astra 6.3: the request carries reasoning_effort, and the model has a real, nonzero price.

Offline: httpx.AsyncClient is swapped for a recorder, so we only look at the JSON body the
OpenAI tool loop would have posted."""

from _paths import SERVER  # noqa: E402
import ast
import asyncio
import math
import os
import tempfile
from unittest.mock import patch

os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-astra-'))

import engine  # noqa: E402
import usage_parsers  # noqa: E402

captured_bodies = []


class CannedReply:
    """One finished assistant turn, shaped like the httpx response the engine reads."""

    def __init__(self):
        self.status_code = 200
        self.headers = {}
        self.text = ''
        finished_turn = {'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}
        self._payload = {'choices': [finished_turn], 'usage': {}}

    def json(self):
        return self._payload


class RecordingClient:
    """Drop-in for httpx.AsyncClient that keeps each posted JSON body and answers with a stop."""

    def __init__(self, *_args, **_kwargs):
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        self.closed = True

    async def post(self, _url, **request_kwargs):
        captured_bodies.append(dict(request_kwargs.get('json') or {}))
        return CannedReply()


def first_request_body(model_id, effort):
    """Run one chat turn for model_id and return the single body sent to the API."""
    captured_bodies.clear()
    history = [{'role': 'user', 'content': 'hi'}]

    async def drain_stream():
        async for _chunk in engine.openai_chat_with_mcp(
            'test-key', model_id, history, effort, [], {}
        ):
            continue

    with patch.object(engine.httpx, 'AsyncClient', RecordingClient):
        asyncio.run(drain_stream())
    assert len(captured_bodies) == 1
    return captured_bodies[0]


# Reasoning models get the effort field; a plain chat model and effort 'off' do not.
for reasoning_model in ('gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-5.5', 'o3'):
    body = first_request_body(reasoning_model, 'low')
    assert body['model'] == reasoning_model
    assert body.get('reasoning_effort') == 'low', body
assert 'reasoning_effort' not in first_request_body('gpt-4o-mini', 'high')
assert 'reasoning_effort' not in first_request_body('gpt-6.3-astra', 'off')

# Every spelling of the Astra id resolves to the same published per-million rates.
prices = usage_parsers.load_prices()
astra_aliases = (
    'gpt-6.3-astra',
    'gpt-6.3-astra-2026-12-11',
    'openai/gpt-6.3-astra',
    'gpt-6.2-astra',
)
one_million = 1_000_000
for alias in astra_aliases:
    assert usage_parsers.cost_or_none(alias, one_million, one_million, prices) == 48.0
    cache_read_cost = usage_parsers.estimate_cost(
        {'model': alias, 'cache_read': one_million}, prices
    )
    assert math.isclose(cache_read_cost, 0.4)
    cache_write_cost = usage_parsers.estimate_cost(
        {'model': alias, 'cache_create': one_million}, prices
    )
    assert cache_write_cost == 10.0
assert usage_parsers.cost_or_none('gpt-6.3-unknown', one_million, one_million, prices) is None
assert usage_parsers.cost_or_none('gpt-4o-mini', one_million, one_million, prices) == 0.75


def assigned_literal(module_path, name):
    """Value of the first top-level `name = <literal>` in module_path."""
    for node in ast.parse(module_path.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            getattr(target, 'id', '') == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise StopIteration(name)


# The dashboard savings card must price input tokens exactly like the Usage page does.
input_rates = assigned_literal(SERVER / 'main.py', '_GIA_INPUT_1M')
assert input_rates['gpt-6.3-astra'] == input_rates['gpt-6.2-astra'] == 8.0
print('PASS: Astra reasoning payloads, cached costs, unknown prices and savings estimates')
