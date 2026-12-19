"""Gemini 4 and the newer Gemini 3 models on the Gemini API brain (owner's report, 15/11/2026).

When Gemini 4 (Hydrogen, Argon, Carbon) shipped, two gaps opened without any error:

1. The Effort level never reached Gemini 4. `engine._gemini_is_reasoning` spelled versions out by
   hand ("2.5", "gemini-3"), so a `gemini-4-*` id looked like a model that cannot think and no
   `reasoning_effort` was sent.
2. The cost estimate dropped to the bare "gemini" price row (0.30 USD per 1M input tokens), which
   made Gemini 4 look several times cheaper than it is, while Gemini 3.5 Flash-Lite was priced as
   Gemini 3 Pro.

Run with: python tests/run.py gemini_new_models

Offline: engine.httpx.AsyncClient becomes a fake that records every request.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import asyncio
import os
import sys
import tempfile

# Keep the tool loop on its non-streaming path, so each round is exactly one POST.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-gemini-new-'))
import engine  # noqa: E402
import usage_parsers  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


# Part 1: which Gemini models accept reasoning_effort.
REASONING_MODELS = [
    'gemini-4-hydrogen',
    'gemini-4-argon',
    'gemini-4-carbon',
    'gemini-3.5-flash-lite',
    'gemini-3.1-pro',
    'gemini-3.1-pro-preview',
    'gemini-3.8-flash',
    'gemini-3-pro',
    'gemini-2.5-flash',
    'gemini-2.5-pro',
    'gemini-2.5-flash-lite',
    'models/gemini-4-argon',
    'google/gemini-4-hydrogen',
    'gemini-5-neon',
    'gemini-10-xenon',
    'gemini-flash-latest',
    'gemini-2.0-flash-thinking-exp',
    'GEMINI-4-ARGON',
]
PLAIN_MODELS = [
    'gemini-2.0-flash',
    'gemini-2.0-flash-001',
    'gemini-1.5-pro',
    'gemini-1.5-flash-8b',
    'gemma-3-27b-it',
    'learnlm-2.0-flash-experimental',
    '',
    None,
]
for model_id in REASONING_MODELS:
    check(f'reasons, so Effort is sent: {model_id}', engine._gemini_is_reasoning(model_id))
for model_id in PLAIN_MODELS:
    check(
        f'does not reason, so no Effort (it would be a 400): {model_id!r}',
        not engine._gemini_is_reasoning(model_id),
    )


# Part 2: the actual request. Gemini 4 carries the Effort level, Gemini 2.0 does not.
class StopReply:
    status_code = 200
    headers = {}
    text = ''

    def json(self):
        choice = {'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}
        return {'choices': [choice], 'usage': {}}


class RecordingClient:
    bodies = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None, **kwargs):
        RecordingClient.bodies.append(dict(json or {}))
        return StopReply()


engine.httpx.AsyncClient = RecordingClient


def first_request(model, effort):
    RecordingClient.bodies = []

    async def drain():
        messages = [{'role': 'user', 'content': 'hi'}]
        async for _event in engine.gemini_chat_with_mcp('k', model, messages, effort, [], {}):
            pass

    asyncio.run(drain())
    return RecordingClient.bodies[0] if RecordingClient.bodies else {}


body = first_request('gemini-4-hydrogen', 'low')
check(
    'Gemini 4 Hydrogen at Effort low: reasoning_effort=low is sent',
    body.get('reasoning_effort') == 'low',
    body,
)
body = first_request('gemini-4-argon', 'high')
check(
    'Gemini 4 Argon at Effort high: reasoning_effort=high is sent',
    body.get('reasoning_effort') == 'high',
    body,
)
body = first_request('gemini-2.0-flash', 'high')
check(
    'Gemini 2.0 Flash: no reasoning_effort even at Effort high',
    'reasoning_effort' not in body,
    body,
)
body = first_request('gemini-4-argon', 'off')
check(
    'Effort off: nothing is sent, the same as every provider', 'reasoning_effort' not in body, body
)


# Part 3: the price table (usage_pricing.json) gives each newest model its own row.
prices = usage_parsers.load_prices()


def price_row(model):
    return prices.get(usage_parsers._khoa_gia(model, prices), {})


hydrogen = price_row('gemini-4-hydrogen')
check(
    'Gemini 4 Hydrogen: 1.50 in / 7.50 out',
    hydrogen.get('in') == 1.5 and hydrogen.get('out') == 7.5,
    hydrogen,
)
for model_id in ('gemini-4-argon', 'gemini-4-carbon', 'google/gemini-4-argon'):
    row = price_row(model_id)
    check(
        f'{model_id}: the Gemini 4 row (4 in / 20 out), not the bare gemini row',
        row.get('in') == 4.0 and row.get('out') == 20.0,
        row,
    )
flash_lite = price_row('gemini-3.5-flash-lite')
check(
    "Gemini 3.5 Flash-Lite: a price of its own, not Gemini 3 Pro's",
    flash_lite.get('in') == 0.3 and flash_lite.get('out') == 2.5,
    flash_lite,
)
pro_preview = price_row('gemini-3.1-pro-preview')
check(
    'Gemini 3.1 Pro (and -preview): 2 in / 12 out',
    pro_preview.get('in') == 2.0 and pro_preview.get('out') == 12.0,
    pro_preview,
)
check(
    'older rows stay as they were: gemini-2.5-flash is still 0.30',
    price_row('gemini-2.5-flash').get('in') == 0.3,
)
usage = {'model': 'gemini-4-hydrogen', 'input': 1_000_000, 'output': 1_000_000}
cost = usage_parsers.estimate_cost(usage, prices)
check('estimate_cost: 1M in + 1M out on Hydrogen costs 9 USD', abs(cost - 9.0) < 1e-9, cost)


# Part 4: the input-price table behind the savings estimate (main._GIA_INPUT_1M) agrees with
# usage_pricing.json. It is read from source, so this file avoids importing the whole server.
def literal_table(source, name):
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign):
            continue
        if any(getattr(target, 'id', '') == name for target in node.targets):
            return ast.literal_eval(node.value)
    return None


input_table = literal_table((SERVER / 'main.py').read_text(encoding='utf-8'), '_GIA_INPUT_1M')
check('main._GIA_INPUT_1M was found', isinstance(input_table, dict))
input_table = input_table or {}


def savings_input_price(model):
    lowered = model.lower()
    for key in sorted(input_table, key=len, reverse=True):
        if key in lowered:
            return input_table[key]
    return None


for model_id in (
    'gemini-4-hydrogen',
    'gemini-4-argon',
    'gemini-4-carbon',
    'gemini-3.5-flash-lite',
    'gemini-3.1-pro',
):
    estimate = savings_input_price(model_id)
    listed = price_row(model_id).get('in')
    check(
        f'the savings estimate matches the price table for {model_id}',
        estimate == listed,
        (estimate, listed),
    )

if failures:
    print(f'\nFAIL - test_gemini_new_models: {len(failures)}')
    sys.exit(1)
print('\nOK - test_gemini_new_models: all pass')
