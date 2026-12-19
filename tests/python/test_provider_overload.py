"""When the provider's model is overloaded the chat says so plainly, and retries are spaced out.

    python tests/run.py provider_overload      (no network)

What happened: a chat fixed on Gemini 3.8 Flash printed the raw text
`Gemini 503: [{"error": {"code": 503, "message": "This model is currently experiencing high demand...` once three
retries had burned through a few seconds. Google was at fault (its model was overloaded), yet the owner had no way to
see that or to know what to try next.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-overload-')

import engine  # noqa: E402

failed_labels = []


def check(name, condition, detail=''):
    marker = 'ok   ' if condition else 'FAIL '
    suffix = f'  [{str(detail)[:300]}]' if detail and not condition else ''
    print(marker + name + suffix)
    if not condition:
        failed_labels.append(name)


# Gemini wraps its error object in a JSON list; the body below is what it really sent.
GEMINI_503 = (
    '[{\n  "error": {\n    "code": 503,\n    "message": "This model is currently experiencing high demand. '
    'Spikes in demand are usually temporary. Please try again later.",\n    "status": "UNAVAILABLE"\n  }\n}\n]'
)
anthropic_overload = '{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'
read_message = engine.provider_message

# --- Pulling the human sentence out of each provider's error body ----------------------------
check(
    'the sentence is found inside the list Gemini wraps around its JSON',
    read_message(GEMINI_503).startswith('This model is currently experiencing high demand'),
)
check(
    'the error.message layout of OpenAI and Anthropic is understood',
    read_message(anthropic_overload) == 'Overloaded (overloaded_error)',
)
check('a top level message key is read as is', read_message('{"message":"Bad key"}') == 'Bad key')
check(
    'plain text and malformed JSON come back unchanged',
    read_message('upstream timeout') == 'upstream timeout'
    and read_message('{not json') == '{not json',
)

event = engine.ev_loi_http('Gemini', 503, GEMINI_503)
chat_line = event['content']
check(
    "the chat shows the sentence and Google's status code instead of the JSON",
    chat_line.startswith('Gemini 503: This model is currently')
    and chat_line.endswith('(UNAVAILABLE)')
    and '{' not in chat_line,
    chat_line,
)
check(
    'the event is still flagged as worth retrying', event.get('tam_thoi') and event.get('ma') == 503
)

# --- The retry loop: count, spacing and the last word ----------------------------------------
backoff_calls = []


def record_backoff(attempt, **options):
    backoff_calls.append(options)
    return 0.001


engine._jittered_backoff = record_backoff


def collect(make_stream):
    async def drain():
        stream = engine.thu_lai_khi_tam_thoi(make_stream, so_lan=3, nhan='Gemini')
        return [item async for item in stream]

    return asyncio.run(drain())


attempts = []


async def keeps_overloading():
    attempts.append(1)
    yield engine.ev_loi_http('Gemini', 503, GEMINI_503)


events = collect(keeps_overloading)
final = events[-1] if events else {}
final_text = final.get('content', '')
check(
    'three attempts, then a single closing error',
    len(attempts) == 3 and len(events) == 1 and final.get('type') == 'error',
    (attempts, events),
)
check(
    'between attempts an overload backs off by seconds, not one',
    all(options.get('base') == 4.0 for options in backoff_calls),
    backoff_calls,
)
names_provider = (
    'quá tải phía nhà cung cấp' in final_text or 'overloaded on the provider' in final_text
)
suggests_switch = 'chip model' in final_text or 'model chip' in final_text
check(
    'the closing line blames the provider overload and suggests the next step',
    names_provider and suggests_switch,
    final.get('content'),
)
check('it also mentions how many attempts were made', '3' in final_text)

backoff_calls.clear()


async def rejects_key():
    yield engine.ev_loi_http('Gemini', 400, '{"error":{"message":"API key not valid"}}')


events = collect(rejects_key)
check(
    'a genuine client error gets no retry and no overload wording',
    not backoff_calls
    and len(events) == 1
    and 'quá tải' not in events[0]['content']
    and 'overloaded' not in events[0]['content']
    and events[0]['content'] == 'Gemini 400: API key not valid',
    events,
)

check('this file contains no long dash', chr(0x2014) not in open(__file__, encoding='utf-8').read())
if failed_labels:
    print(f'\nFAIL - test_provider_overload: {len(failed_labels)}: ' + '; '.join(failed_labels))
    raise SystemExit(1)
print('\nOK - test_provider_overload: all pass')
