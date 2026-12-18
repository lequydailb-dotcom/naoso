"""Astra 6.3 sends the reasoning effort and has a published, nonzero API-equivalent price estimate.

No network and no model calls: the test captures the real OpenAI tool-loop request."""

from _paths import ROOT, SERVER  # noqa: E402,F401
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


class Response:
    status_code = 200
    headers = {}
    text = ''

    def json(self):
        return {
            'choices': [
                {'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}
            ],
            'usage': {},
        }


class Client:
    sent = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None, **kwargs):
        self.sent.append(dict(json or {}))
        return Response()


def build_request(model_id, effort):
    Client.sent.clear()

    async def collect():
        async for _ in engine.openai_chat_with_mcp(
            'test-key', model_id, [{'role': 'user', 'content': 'hi'}], effort, [], {}
        ):
            pass

    with patch.object(engine.httpx, 'AsyncClient', Client):
        asyncio.run(collect())
    assert len(Client.sent) == 1
    return Client.sent[0]


for model_id in ('gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-5.5', 'o3'):
    request_body = build_request(model_id, 'low')
    assert request_body['model'] == model_id
    assert request_body.get('reasoning_effort') == 'low', request_body
assert 'reasoning_effort' not in build_request('gpt-4o-mini', 'high')
assert 'reasoning_effort' not in build_request('gpt-6.3-astra', 'off')

price_table = usage_parsers.load_prices()
for model_id in (
    'gpt-6.3-astra',
    'gpt-6.3-astra-2026-12-11',
    'openai/gpt-6.3-astra',
    'gpt-6.2-astra',
):
    assert usage_parsers.cost_or_none(model_id, 1_000_000, 1_000_000, price_table) == 48.0
    assert math.isclose(
        usage_parsers.estimate_cost({'model': model_id, 'cache_read': 1_000_000}, price_table), 0.4
    )
    assert (
        usage_parsers.estimate_cost({'model': model_id, 'cache_create': 1_000_000}, price_table)
        == 10.0
    )
assert usage_parsers.cost_or_none('gpt-6.3-unknown', 1_000_000, 1_000_000, price_table) is None
assert usage_parsers.cost_or_none('gpt-4o-mini', 1_000_000, 1_000_000, price_table) == 0.75


# The savings card on the dashboard has to use the same input rate as the Usage page.
price_row = next(
    ast.literal_eval(stmt.value)
    for stmt in ast.parse((SERVER / 'main.py').read_text()).body
    if isinstance(stmt, ast.Assign)
    and any(getattr(assign_target, 'id', '') == '_GIA_INPUT_1M' for assign_target in stmt.targets)
)
assert price_row['gpt-6.3-astra'] == price_row['gpt-6.2-astra'] == 8.0
print('PASS: Astra reasoning payloads, cached costs, unknown prices and savings estimates')
