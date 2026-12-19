"""The Anthropic tool loop keeps thinking blocks valid after Naota trims old tool results.

Run offline: python tests/run.py anthropic_thinking_binding

Symptom: a few tool rounds into a turn, the Anthropic API brain stopped with "Anthropic 400:
messages.7.content.0: Invalid signature in thinking block. The block is bound to a different
conversation." From Claude Opus 5.5, Sonnet 5.5 and Fable 5.1 on, a thinking block is bound to
all the content before it. Once tool results outgrow their budget the loop trims the old ones in
place, and that edit breaks every thinking block that follows. The earlier fallback for a
thinking-related 400 only turned the thinking settings off and resent the same history, which
failed in exactly the same way.

engine.httpx.AsyncClient is swapped for a stand-in that keeps a deep copy of each request, so
nothing leaves the machine.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import copy
import json
import os
import sys
import tempfile

os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-thinkbind-'))
import engine  # noqa: E402

BINDING_BETA = 'thinking-binding-controls-2026-08-01'
DROP_BLOCK = {'prefix_mismatch_behavior': 'drop_block'}
THINKING_KINDS = ('thinking', 'redacted_thinking')
failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:600] + ']'
    print(line)
    if not passed:
        failures.append(label)


class FakeResponse:
    def __init__(self, status, text='', data=None):
        self.status_code = status
        self.text = text or json.dumps(data or {})
        self._payload = data
        self.headers = {}

    def json(self):
        if self._payload is None:
            return json.loads(self.text or '{}')
        return self._payload


class RecordingClient:
    """Answers each POST from a script; a callable entry decides from the request it got."""

    script = []
    requests = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, headers=None, json=None, **kwargs):
        request = {'headers': dict(headers or {}), 'json': copy.deepcopy(json or {})}
        RecordingClient.requests.append(request)
        planned = RecordingClient.script.pop(0)
        return planned(request) if callable(planned) else planned


async def long_tool_output(route, name, args):
    return {'content': [{'type': 'text', 'text': 'R' * 9000}]}


engine.httpx.AsyncClient = RecordingClient
engine._call_tool_for_model = long_tool_output


def run_turn(model, reasoning, script, compat=False):
    RecordingClient.script = list(script)
    RecordingClient.requests = []
    history = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'do it'}]
    read_tool = {
        'fn': 'read',
        'description': 'read',
        'schema': {'type': 'object', 'properties': {}},
    }

    async def gather():
        loop = engine.anthropic_chat_with_mcp(
            'k', model, history, reasoning, [read_tool], {}, compat=compat
        )
        return [event async for event in loop]

    return asyncio.run(gather()), RecordingClient.requests


def tool_round(n):
    content = [
        {'type': 'thinking', 'thinking': f'plan {n}', 'signature': f'sig{n}'},
        {'type': 'tool_use', 'id': f't{n}', 'name': 'read', 'input': {'n': n}},
    ]
    return FakeResponse(200, data={'stop_reason': 'tool_use', 'usage': {}, 'content': content})


FINISHED = FakeResponse(
    200,
    data={'stop_reason': 'end_turn', 'usage': {}, 'content': [{'type': 'text', 'text': 'done'}]},
)
BOUND_ERROR = (
    'messages.3.content.0: Invalid `signature` in `thinking` block. '
    'The block is bound to a different conversation. '
    'Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to "drop_block". '
    'That setting requires the `thinking-binding-controls-2026-08-01` value in the '
    '`anthropic-beta` header.'
)


def thinking_blocks(request):
    found = []
    for message in request['json']['messages']:
        if message['role'] != 'assistant' or not isinstance(message['content'], list):
            continue
        found.extend(part for part in message['content'] if part.get('type') in THINKING_KINDS)
    return found


def finished_with(events, text='done'):
    return any(event.get('content') == text for event in events)


def binding_for(params, model, compat):
    return engine._anthropic_thinking_binding(params, model, compat)


# Part 1: the helpers on their own.
params = {'thinking': {'type': 'adaptive', 'display': 'summarized'}}
beta = binding_for(params, 'claude-opus-5-5', False)
expected = {'type': 'adaptive', 'display': 'summarized', 'block_binding': DROP_BLOCK}
check(
    'adaptive thinking asks the API to drop bound blocks, with the beta',
    beta == BINDING_BETA and params['thinking'] == expected,
    params,
)
params = {}
check(
    'a model that always thinks gets drop_block even with Effort off',
    binding_for(params, 'claude-sonnet-5-5', False)
    and params['thinking'] == {'type': 'adaptive', 'block_binding': DROP_BLOCK},
    params,
)
params = {}
check(
    'a model that does not think unless asked is left alone',
    binding_for(params, 'claude-opus-4-8', False) == '' and params == {},
    params,
)
params = {'thinking': {'type': 'enabled', 'budget_tokens': 6000}}
check(
    'extended thinking with budget_tokens is left alone (no model takes block_binding with it)',
    binding_for(params, 'claude-haiku-4-5', False) == ''
    and 'block_binding' not in params['thinking'],
    params,
)
params = {'thinking': {'type': 'adaptive'}}
check(
    'a gateway is left alone (it may not know the beta)',
    binding_for(params, 'claude-opus-5-5', True) == ''
    and params == {'thinking': {'type': 'adaptive'}},
    params,
)
merged = engine._with_beta({'anthropic-beta': 'fast-mode-2026-02-01'}, 'x')
check(
    "the beta joins Fast mode's instead of replacing it",
    merged['anthropic-beta'] == 'fast-mode-2026-02-01,x',
)
check('the 400 from the reports is recognised', engine._thinking_bound_elsewhere(400, BOUND_ERROR))
check(
    'an unrelated 400 is not',
    not engine._thinking_bound_elsewhere(400, 'max_tokens: must be at most 128000'),
)
mixed_turn = [
    {'role': 'user', 'content': 'x'},
    {
        'role': 'assistant',
        'content': [
            {'type': 'thinking', 'thinking': 'a', 'signature': 's'},
            {'type': 'redacted_thinking', 'data': 'd'},
            {'type': 'text', 'text': 't'},
            {'type': 'tool_use', 'id': '1'},
        ],
    },
]
removed = engine._strip_thinking(mixed_turn)
remaining = [part['type'] for part in mixed_turn[1]['content']]
check(
    'stripping keeps text and tool_use, removes both thinking kinds',
    removed == 2 and remaining == ['text', 'tool_use'],
    mixed_turn,
)
haiku = engine._anthropic_reasoning('claude-haiku-5-5', 'high')
check(
    'Haiku 5.5 uses adaptive thinking, not budget_tokens (a 400 on it)',
    haiku['thinking']['type'] == 'adaptive',
)


# Part 2: against Anthropic's own API every round sends drop_block plus the beta, and thinking
# blocks are replayed untouched.
def asks_drop_block(request):
    binding = request['json']['thinking'].get('block_binding')
    return binding == DROP_BLOCK and BINDING_BETA in request['headers'].get('anthropic-beta', '')


events, sent = run_turn('claude-opus-5-5', 'high', [tool_round(1), tool_round(2), FINISHED])
check(
    'every round asks for drop_block with the beta header',
    len(sent) == 3 and all(asks_drop_block(request) for request in sent),
    sent,
)
replayed = [block['signature'] for block in thinking_blocks(sent[2])]
check('thinking blocks go back verbatim', replayed == ['sig1', 'sig2'], sent[2])
check(
    'the turn finishes',
    any(event.get('type') == 'text' and event.get('content') == 'done' for event in events),
    events,
)


# Part 3: a gateway may still return 400 for a bound block. Thinking is stripped and the round is
# sent once more. Like the real API, the fake keeps refusing while a bound block remains.
def refuse_while_thinking(request):
    return FakeResponse(400, BOUND_ERROR) if thinking_blocks(request) else FINISHED


gateway_script = [
    tool_round(1),
    tool_round(2),
    FakeResponse(400, BOUND_ERROR),
    refuse_while_thinking,
]
events, sent = run_turn('claude-opus-5-5', 'high', gateway_script, compat=True)
check(
    'a gateway request carries no block_binding and no beta',
    all(
        'block_binding' not in request['json'].get('thinking', {})
        and 'anthropic-beta' not in request['headers']
        for request in sent
    ),
    sent,
)
check(
    'after the 400 the round goes again without any thinking block, other blocks intact',
    len(sent) == 4
    and thinking_blocks(sent[2])
    and not thinking_blocks(sent[3])
    and [part['type'] for part in sent[3]['json']['messages'][1]['content']] == ['tool_use'],
    [len(sent)],
)
retried_thinking = sent[3]['json'].get('thinking')
check(
    'thinking settings stay on for the retried round (Opus 5.5 cannot turn thinking off)',
    sent[3]['json'].get('thinking', {}).get('type') == 'adaptive',
    retried_thinking,
)
check(
    'the turn finishes instead of showing the 400',
    finished_with(events) and not any(event.get('type') == 'error' for event in events),
    events,
)

# Part 4: an endpoint that rejects block_binding loses it for the rest of the process, and the
# turn carries on.
engine._THINKING_BINDING_OFF.clear()
rejects_field = FakeResponse(400, 'thinking.block_binding: Extra inputs are not permitted')
events, sent = run_turn('claude-opus-5-5', 'high', [rejects_field, FINISHED])
check(
    'a refused block_binding is sent again without it and the turn finishes',
    len(sent) == 2
    and 'block_binding' in sent[0]['json']['thinking']
    and 'block_binding' not in sent[1]['json']['thinking']
    and 'anthropic-beta' not in sent[1]['headers']
    and finished_with(events),
    sent,
)
engine._THINKING_BINDING_OFF.clear()

# Part 5: the root cause. Trimming old tool results does rewrite an earlier turn.
long_history = [{'role': 'user', 'content': 'q'}]
for step in range(8):
    call_id = str(step)
    long_history.append({'role': 'assistant', 'content': [{'type': 'tool_use', 'id': call_id}]})
    result = {'type': 'tool_result', 'tool_use_id': call_id, 'content': 'x' * 60000}
    long_history.append({'role': 'user', 'content': [result]})
snapshot = copy.deepcopy(long_history)
check(
    'the trim edits earlier turns (why later thinking blocks lose their binding)',
    engine._gon_ket_qua_cu(long_history) > 0 and long_history[2] != snapshot[2],
)

if failures:
    print('\nFAIL - test_anthropic_thinking_binding: %d' % len(failures))
    sys.exit(1)
print('\nOK - test_anthropic_thinking_binding: all pass')
