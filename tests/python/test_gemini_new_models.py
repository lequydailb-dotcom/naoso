"""Gemini 4 and the newer Gemini 3 models on the Gemini API brain (owner report, 15/11/2026).

When Gemini 4 (Hydrogen, Argon, Carbon) arrived, two things went wrong without any error:

1. Effort never reached Gemini 4. `engine._gemini_is_reasoning` named versions one by one
   ("2.5", "gemini-3"), so a `gemini-4-*` id looked like a model without thinking and no
   `reasoning_effort` went out.
2. Cost estimates dropped to the bare "gemini" price row (0.30 USD per 1M input tokens), making
   Gemini 4 look several times cheaper than it is, while Gemini 3.5 Flash-Lite got Gemini 3 Pro's
   price.

    python tests/run.py gemini_new_models

No network: engine.httpx.AsyncClient is swapped for a fake that keeps every request body.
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


def expect(name, cond, extra=''):
    note = '  [' + str(extra) + ']' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


# -- 1. Which Gemini ids accept reasoning_effort --
THINKING_MODELS = [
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
NON_THINKING_MODELS = [
    'gemini-2.0-flash',
    'gemini-2.0-flash-001',
    'gemini-1.5-pro',
    'gemini-1.5-flash-8b',
    'gemma-3-27b-it',
    'learnlm-2.0-flash-experimental',
    '',
    None,
]
for model_id in THINKING_MODELS:
    expect('thinks, so Effort is sent: %s' % model_id, engine._gemini_is_reasoning(model_id))
for model_id in NON_THINKING_MODELS:
    expect(
        'no thinking, so no Effort (a 400 otherwise): %r' % (model_id,),
        not engine._gemini_is_reasoning(model_id),
    )


# -- 2. The request actually sent: Gemini 4 carries Effort, Gemini 2.0 does not --
class FakeResponse:
    status_code = 200
    headers = {}
    text = ''

    def json(self):
        reply = {'role': 'assistant', 'content': 'ok'}
        return {'choices': [{'message': reply, 'finish_reason': 'stop'}], 'usage': {}}


class RecordingClient:
    bodies = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None, **k):
        RecordingClient.bodies.append(dict(json or {}))
        return FakeResponse()


engine.httpx.AsyncClient = RecordingClient


def delivered_payload(model, reasoning):
    """Run one chat turn and return the first request body posted to the API."""
    RecordingClient.bodies = []

    async def drain():
        turn = engine.gemini_chat_with_mcp(
            'k', model, [{'role': 'user', 'content': 'hi'}], reasoning, [], {}
        )
        async for _ in turn:
            pass

    asyncio.run(drain())
    return RecordingClient.bodies[0] if RecordingClient.bodies else {}


SENT_EFFORT = (
    ('Gemini 4 Hydrogen, Effort low: reasoning_effort=low is sent', 'gemini-4-hydrogen', 'low'),
    ('Gemini 4 Argon, Effort high: reasoning_effort=high is sent', 'gemini-4-argon', 'high'),
)
for label, model_id, level in SENT_EFFORT:
    body = delivered_payload(model_id, level)
    expect(label, body.get('reasoning_effort') == level, body)

NO_EFFORT = (
    ('Gemini 2.0 Flash: no reasoning_effort even with Effort high', 'gemini-2.0-flash', 'high'),
    ('Effort off: nothing is sent, as for every provider', 'gemini-4-argon', 'off'),
)
for label, model_id, level in NO_EFFORT:
    body = delivered_payload(model_id, level)
    expect(label, 'reasoning_effort' not in body, body)


# -- 3. Price table (usage_pricing.json): each new model lands on its own row --
prices = usage_parsers.load_prices()


def record(model):
    return prices.get(usage_parsers._khoa_gia(model, prices), {})


def priced(model, price_in, price_out):
    row = record(model)
    return row.get('in') == price_in and row.get('out') == price_out


expect(
    'Gemini 4 Hydrogen: 1.50 in / 7.50 out',
    priced('gemini-4-hydrogen', 1.5, 7.5),
    record('gemini-4-hydrogen'),
)
for model_id in ('gemini-4-argon', 'gemini-4-carbon', 'google/gemini-4-argon'):
    expect(
        '%s: the Gemini 4 row (4 in / 20 out), not the bare gemini row' % model_id,
        priced(model_id, 4.0, 20.0),
        record(model_id),
    )
expect(
    "Gemini 3.5 Flash-Lite: its own price, not Gemini 3 Pro's",
    priced('gemini-3.5-flash-lite', 0.3, 2.5),
    record('gemini-3.5-flash-lite'),
)
expect(
    'Gemini 3.1 Pro (and -preview): 2 in / 12 out',
    priced('gemini-3.1-pro-preview', 2.0, 12.0),
    record('gemini-3.1-pro-preview'),
)
expect(
    'older rows are untouched: gemini-2.5-flash stays 0.30',
    record('gemini-2.5-flash').get('in') == 0.3,
)
one_million_each = {'model': 'gemini-4-hydrogen', 'input': 1_000_000, 'output': 1_000_000}
cost = usage_parsers.estimate_cost(one_million_each, prices)
expect('estimate_cost: 1M in + 1M out on Hydrogen is 9 USD', abs(cost - 9.0) < 1e-9, cost)


# -- 4. The input price table behind the savings estimate (main._GIA_INPUT_1M) agrees with
# usage_pricing.json. It is read from source so this test avoids importing the whole server.
def literal_assignment(source, name):
    found = None
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
            getattr(target, 'id', '') == name for target in node.targets
        ):
            found = ast.literal_eval(node.value)
    return found


main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
savings_table = literal_assignment(main_source, '_GIA_INPUT_1M')
expect('main._GIA_INPUT_1M found', isinstance(savings_table, dict))
savings_table = savings_table or {}


def input_price(model):
    """Longest key contained in the id wins, like the server's lookup."""
    lowered = model.lower()
    for key in sorted(savings_table, key=len, reverse=True):
        if key in lowered:
            return savings_table[key]
    return None


for model_id in (
    'gemini-4-hydrogen',
    'gemini-4-argon',
    'gemini-4-carbon',
    'gemini-3.5-flash-lite',
    'gemini-3.1-pro',
):
    table_price = record(model_id).get('in')
    expect(
        'savings estimate matches the price table for %s' % model_id,
        input_price(model_id) == table_price,
        (input_price(model_id), table_price),
    )

if failures:
    print('\nFAIL - test_gemini_new_models: %d' % len(failures))
    sys.exit(1)
print('\nOK - test_gemini_new_models: all pass')
