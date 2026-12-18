"""Ollama (Local) carries its own thinking level, off unless the owner picks one,
and independent of the shared Effort button.

    python tests/run.py ollama_local_thinking      (NO network, NO Ollama: httpx MockTransport)

What went wrong on a Mac mini running qwen3 through Ollama:
  1. qwen3 thinks unless told not to. Naota never sent a thinking switch to
     Ollama (Local), with tools or without, so counting rows in a CSV burned the
     whole turn on thinking (69 s) and ended with "Ollama (Local) returned
     nothing"; a second try was still thinking five minutes later.
  2. Every model shares the Effort button: "Medium" chosen for Claude made the
     local model ramble, and "Off" chosen for the local model starved Claude.
  3. A turn that only thought was reported as "returned nothing", which sends the
     owner looking for a broken connection rather than the real cause.
One more guard: switching local thinking on must not cost the turn when the
model has no thinking support at all."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ollama-think-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import localefmt  # noqa: E402

localefmt.dat_ngon_ngu_yeu_cau('vi')

import config as cfgmod  # noqa: E402
import engine  # noqa: E402

failed_labels = []


def expect(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{str(note)[:300]}]'))
    if not passed:
        failed_labels.append(label)


cfgmod.update_settings({'model': {'ollama_local_endpoint': 'http://127.0.0.1:11434'}})

ANSWER = 'Có 11 dòng.'
MODEL = 'qwen3.8:27b'
QUESTION = [{'role': 'user', 'content': 'file khách có bao nhiêu dòng?'}]
READ_FILE_TOOL = [
    {
        'fn': 'naota_read_file',
        'description': 'đọc file',
        'schema': {'type': 'object', 'properties': {}},
    }
]

# Request bodies the fake server received, and how the fake server behaves.
sent_bodies = []
server_mode = {'mode': 'answer'}  # answer | no_think_model | think_only


def as_sse(chunks):
    return ''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks) + 'data: [DONE]\n\n'


def streamed_reply(mode):
    if mode == 'think_only':
        chunks = [
            {'choices': [{'delta': {'reasoning': 'Đếm dòng 1, 2, 3...'}}]},
            {'choices': [{'delta': {}, 'finish_reason': 'length'}]},
        ]
    else:
        chunks = [{'choices': [{'delta': {'content': ANSWER}}]}]
    return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=as_sse(chunks))


def whole_reply(mode):
    if mode == 'think_only':
        message = {'role': 'assistant', 'content': '', 'reasoning': 'Nghĩ mãi...'}
    else:
        message = {'role': 'assistant', 'content': ANSWER}
    return httpx.Response(
        200,
        json={
            'choices': [{'message': message, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 5, 'completion_tokens': 3},
        },
    )


def fake_ollama(request):
    body = json.loads(request.content.decode('utf-8'))
    sent_bodies.append(body)
    mode = server_mode['mode']
    # A model with no thinking support refuses any request that asks it to think.
    if mode == 'no_think_model' and body.get('reasoning_effort') not in (None, 'none'):
        return httpx.Response(
            400, json={'error': {'message': '"llama3.2" does not support thinking'}}
        )
    return streamed_reply(mode) if body.get('stream') else whole_reply(mode)


RealAsyncClient = httpx.AsyncClient
mock_transport = httpx.MockTransport(fake_ollama)


class MockedAsyncClient(RealAsyncClient):
    def __init__(self, *args, **kwargs):
        kwargs['transport'] = mock_transport
        super().__init__(*args, **kwargs)


async def collect(events):
    return [event async for event in events]


def run_plain(effort):
    """A turn with no tools: the streaming path."""
    return asyncio.run(collect(engine.ollama_local_stream('', MODEL, QUESTION, effort)))


def run_with_tools(effort):
    """A turn with one tool offered: the tool loop path."""
    return asyncio.run(
        collect(engine.ollama_local_chat_with_mcp('', MODEL, QUESTION, effort, READ_FILE_TOOL, {}))
    )


def answer_text(events):
    return ''.join(e.get('content') or '' for e in events if e.get('type') == 'text')


def error_texts(events):
    return [e.get('content') or '' for e in events if e.get('type') == 'error']


def efforts_sent():
    return [body.get('reasoning_effort') for body in sent_bodies]


engine.httpx.AsyncClient = MockedAsyncClient
try:
    # ---- 1. Out of the box thinking is off, sent explicitly, whatever Effort says ----
    expect('default level is off', engine.ollama_local_reasoning() == 'off')
    for effort in ('off', 'medium', 'ultra'):
        sent_bodies.clear()
        events = run_plain(effort)
        expect(
            f'no tools, Effort={effort}: thinking switched OFF explicitly (reasoning_effort=none) and the answer arrives',
            sent_bodies
            and sent_bodies[-1].get('reasoning_effort') == 'none'
            and answer_text(events) == ANSWER,
            (sent_bodies[-1:], events),
        )
        sent_bodies.clear()
        events = run_with_tools(effort)
        expect(
            f'with tools, Effort={effort}: thinking switched OFF explicitly too',
            sent_bodies
            and all(body.get('reasoning_effort') == 'none' for body in sent_bodies)
            and answer_text(events) == ANSWER,
            (sent_bodies, events),
        )

    # ---- 2. A level the owner set for the local model wins over the shared button ----
    cfgmod.update_settings({'model': {'ollama_local_reasoning': 'high'}})
    sent_bodies.clear()
    run_plain('off')
    expect(
        "own level 'high' is sent even when the shared Effort button is off",
        sent_bodies[-1].get('reasoning_effort') == 'high',
        sent_bodies[-1:],
    )
    sent_bodies.clear()
    run_with_tools('off')
    expect(
        'own level reaches the tool loop too',
        sent_bodies and sent_bodies[0].get('reasoning_effort') == 'high',
        sent_bodies[:1],
    )

    # ---- 3. Thinking is on but the model cannot think: the turn must still answer ----
    server_mode['mode'] = 'no_think_model'
    sent_bodies.clear()
    events = run_plain('off')
    expect(
        'no tools: a 400 about thinking is asked again with thinking off, and answers',
        efforts_sent() == ['high', 'none']
        and answer_text(events) == ANSWER
        and not error_texts(events),
        (efforts_sent(), events),
    )
    sent_bodies.clear()
    events = run_with_tools('off')
    expect(
        'with tools: a 400 about thinking drops to thinking off for the rest of the turn, and answers',
        sent_bodies[0].get('reasoning_effort') == 'high'
        and sent_bodies[-1].get('reasoning_effort') == 'none'
        and answer_text(events) == ANSWER,
        (efforts_sent(), events),
    )

    # ---- 4. The model thought the whole turn away: the error names that cause ----
    server_mode['mode'] = 'think_only'
    turns = (('no tools', run_plain('off')), ('with tools', run_with_tools('off')))
    for path_name, events in turns:
        errors = error_texts(events)
        expect(
            f"{path_name}: thinking without an answer says so and what to change, not just 'returned nothing'",
            len(errors) == 1
            and 'suy nghĩ hết lượt' in errors[0]
            and 'chia việc nhỏ hơn' in errors[0]
            and 'rỗng' not in errors[0],
            errors,
        )
    cfgmod.update_settings({'model': {'ollama_local_reasoning': ''}})
    expect('an empty level falls back to off', engine.ollama_local_reasoning() == 'off')
finally:
    engine.httpx.AsyncClient = RealAsyncClient

# ---- 5. Other providers still read the shared Effort button ----
expect(
    "DeepSeek still follows the shared Effort level, Ollama 'off' maps to reasoning_effort=none",
    engine._deepseek_thinking('medium').get('thinking', {}).get('type') == 'enabled'
    and engine._ollama_thinking('off') == {'reasoning_effort': 'none'},
)
for path in (SERVER / 'engine.py', Path(__file__)):
    expect(f'no em dash in {path.name}', chr(0x2014) not in path.read_text(encoding='utf-8'))

print()
if failed_labels:
    print(f'ĐỎ {len(failed_labels)} mục: ' + ', '.join(failed_labels))
    sys.exit(1)
print('Tất cả xanh.')
