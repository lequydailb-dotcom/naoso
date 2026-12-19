"""A provider reporting "overloaded" INSIDE its stream gets retried; a channel turn moves on if it stays busy.

    python tests/run.py stream_overload_retry      (no network)

Field report: the inbox "A.I. reply" button instantly showed "ChatGPT: Our servers are currently
overloaded. Please try again later." ChatGPT sends that sentence as a `response.failed` event
inside a 200 stream, and only HTTP errors were marked temporary, so the turn was never retried.
Covered here:
  1. `engine.ev_stream_error`: busy-server sentences and codes are temporary; a usage limit or a
     plain failure is not;
  2. the retry wrapper reruns a turn that hit such an error and returns the next try's answer;
  3. the tool-less ChatGPT stream flags that same event as temporary;
  4. a channel turn reads the final "overloaded" string as busy, and the next route skips the
     busy card's own accounts.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-stream-overload-'))

import engine  # noqa: E402

failures = []
OVERLOADED = {
    'code': 'server_error',
    'message': 'Our servers are currently overloaded. Please try again later.',
}
TRIES = 3


def check(label, passed, detail=''):
    shown = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


def stream_error(error):
    return engine.ev_stream_error('ChatGPT', error)


def of_type(events, kind):
    return [event for event in events if event['type'] == kind]


# ---- 1. The detector ----
overload_event = stream_error(OVERLOADED)
check(
    'overloaded sentence: temporary, with the overload code',
    overload_event.get('tam_thoi') is True and overload_event.get('ma') == 529,
    overload_event,
)
check(
    "the chat line keeps the provider's sentence",
    overload_event['content']
    == 'ChatGPT: Our servers are currently overloaded. Please try again later.',
    overload_event['content'],
)
check(
    'a bare server_error code is temporary', stream_error({'code': 'server_error'}).get('tam_thoi')
)
usage_limit = {'code': 'rate_limit_exceeded', 'message': "You've hit your usage limit."}
check(
    'a usage limit is NOT retried in place (account rotation and the quota hop handle it)',
    not stream_error(usage_limit).get('tam_thoi'),
)
check('a plain failure is not temporary', not stream_error({'message': 'failed'}).get('tam_thoi'))
check('a string error works too', stream_error('currently overloaded').get('tam_thoi'))
check('an empty error still says something', stream_error({})['content'].startswith('ChatGPT: '))

# ---- 2. The retry wrapper ----
engine._jittered_backoff = lambda _attempt, **_kw: 0.001  # no real waiting between tries
attempts = []


async def answers_on_last_try():
    """Overloaded on every try but the last, which finally answers."""
    attempts.append(1)
    yield {'type': 'meta', 'model': 'gpt'}
    if len(attempts) >= TRIES:
        yield {'type': 'text', 'content': 'Dạ em lên đơn ạ'}
    else:
        yield stream_error(OVERLOADED)


async def never_answers():
    attempts.append(1)
    yield stream_error(OVERLOADED)


def run_with_retries(make_stream):
    async def collect():
        return [
            event
            async for event in engine.thu_lai_khi_tam_thoi(
                make_stream, so_lan=TRIES, nhan='ChatGPT'
            )
        ]

    return asyncio.run(collect())


events = run_with_retries(answers_on_last_try)
check('the turn ran again until the provider answered', len(attempts) == TRIES, len(attempts))
check(
    'the answer of the last try comes out, no error',
    of_type(events, 'text') and not of_type(events, 'error'),
    events,
)

attempts.clear()
final_error = run_with_retries(never_answers)[-1]
check(
    'still busy after every try: one error, no retry invitation left',
    final_error['type'] == 'error' and not final_error.get('tam_thoi') and len(attempts) == TRIES,
    final_error,
)
check(
    'the error says it was retried and that the provider is overloaded',
    ('retried 3' in final_error['content'] or 'đã thử lại 3' in final_error['content'])
    and engine._qua_tai(final_error),
    final_error['content'],
)


# ---- 3. The plain ChatGPT stream marks the same event ----
class AsyncScope:
    """`async with` support for the HTTP doubles below."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None


class SSEResponse(AsyncScope):
    """A 200 streaming response that replays `events` as SSE `data:` lines."""

    status_code = 200
    headers = {}

    def __init__(self, events):
        self.events = events

    async def aiter_lines(self):
        for event in self.events:
            yield f'data: {json.dumps(event)}'


class StreamingClient(AsyncScope):
    def __init__(self, events):
        self.replay = events

    def stream(self, *_args, **_kwargs):
        return SSEResponse(self.replay)


async def plain_stream():
    return [
        event
        async for event in engine._openai_responses_stream_once(
            'tok', '', 'gpt', [{'role': 'user', 'content': 'hi'}]
        )
    ]


failed_response = [{'type': 'response.failed', 'response': {'error': OVERLOADED}}]
with patch.object(engine.httpx, 'AsyncClient', return_value=StreamingClient(failed_response)):
    plain_events = asyncio.run(plain_stream())
check(
    'plain ChatGPT stream: the overloaded event is temporary',
    plain_events and plain_events[-1].get('tam_thoi'),
    plain_events,
)

# ---- 4. Channel turns ----
import main  # noqa: E402

check(
    "a channel turn's final overloaded string reads as busy",
    main._tg_busy_out('⚠ ' + final_error['content']),
)
check(
    'a usage limit string does not read as busy',
    not main._tg_busy_out("⚠ ChatGPT: You've hit your usage limit."),
)
check(
    'an answer (not an error string) never reads as busy',
    not main._tg_busy_out({'text': 'overloaded'}),
)

model_settings = {
    'order': ['openai-oauth', 'groq'],
    'main': {'provider': 'openai-oauth', 'model': 'gpt-5.5'},
    'groq_api_key': 'gsk_test',
    'profiles': {'groq': {'model': 'llama-4', 'reasoning': 'off'}},
}
with (
    patch.object(main.cfgmod, 'read_settings', lambda: {'model': model_settings}),
    patch.object(main, '_routing_connected_ids', lambda _s: ['openai-oauth', 'groq']),
    patch.object(main.plan_accounts, 'has_extra', lambda *_a, **_k: True),
):
    next_route = main._chat_next_route(model_settings, 'openai-oauth', reason='overload')
check(
    'overload: the next CARD takes the turn, not another account of the busy one',
    bool(next_route) and next_route['route'][0] == 'groq',
    next_route,
)
check(
    'overload: the status line says the card is overloaded',
    bool(next_route)
    and ('quá tải' in next_route['status'] or 'overloaded' in next_route['status']),
    (next_route or {}).get('status'),
)

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'a customer bot hops on overload only when the owner allowed the next model',
    'bot_may_hop = not bot or chatbot_store.quota_fallback_on(bot)' in main_source
    and 'elif bot_may_hop and _tg_busy_out(out):' in main_source,
)
check('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())

summary = f'{len(failures)} FAILED' if failures else 'ALL OK'
print(f'\n{summary}')
raise SystemExit(1 if failures else 0)
