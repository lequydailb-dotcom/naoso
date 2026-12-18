"""When a provider fails TEMPORARILY, try again instead of killing the whole reply.

    python tests/run.py thu_lai_tam_thoi      (NO network)

Seen on a dedicated bot while it was on duty: a customer wrote "Tao đang có mấy khách", the bot
answered "Em đang gặp trục trặc kỹ thuật, anh chị nhắn lại giúp em sau ít phút ạ", and the
person on call was woken up with this reason:

    ⚠ Anthropic 429: {"type":"error","error":{"type":"rate_limit_error","message":"Error"}}

A 429 is TEMPORARY. The right move is to wait a beat and ask again, not to give up, apologise
to the customer and wake a human.

Where it went wrong: `engine.py` had the COMPLETE retry kit for a long time (`_RETRY_STATUS`,
`_is_transient_body`, `_parse_retry_after`, `_jittered_backoff`), but only `openrouter_stream`
used it. The seven other model paths and all four tool loops gave up at the first failure.
Nobody noticed because on a clean machine a provider never returns 429.

Three layers are guarded, because missing any one of them brings the bug straight back:

1. **The mark is set at the source.** Only the HTTP call still has the real status, the real
   body and the `Retry-After` header. One level up it has all become a plain string.
2. **Retrying is CONDITIONAL.** Once text has gone out, stop (the reply would show twice); once
   a tool has run, all the more so (that turn already sent a message, wrote a file, set a
   schedule).
3. **All eight brains.** Fixing Anthropic and leaving the other seven is exactly the kind of
   break being fixed.
"""

from _paths import SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import os

# The tool loop calls the model in streaming mode by default. This file exercises the tool loop
# logic on the non-streaming path (a fake client.post / a server answering JSON), which remains
# the fallback. The streaming path is covered by test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import sys
import tempfile
from datetime import datetime
from datetime import timedelta
from datetime import timezone

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-thulai-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402
import engine  # noqa: E402
import limit_learner  # noqa: E402

EM_DASH = chr(0x2014)

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


# A real retry waits 1 to 3 seconds each time. The test only needs to know a wait WAS asked for.
backoff_requests = []


def record_backoff(attempt, **kwargs):
    backoff_requests.append((attempt, kwargs))
    return 0.001


engine._jittered_backoff = record_backoff


def drain(make_stream):
    async def collect():
        return [event async for event in make_stream()]

    return asyncio.run(collect())


# The exact body Anthropic returned in the real incident, kept verbatim: `limit_learner` reads
# the body to extract limits, and this one has NO number in it, so it must return None. If it
# extracted a "fact", the turn would count as a real quota exhaustion and never be retried.
BODY_429 = (
    '{"type":"error","error":{"type":"rate_limit_error","message":"Error"},'
    '"request_id":"req_011CdkmsAc4h815zVMMP33vs"}'
)

# ------------------------------------------------------------------
# 1. The "temporary" mark is set at the source
# ------------------------------------------------------------------
check(
    'an Anthropic-style 429 yields no limit -> must be treated as temporary',
    limit_learner.parse_limit_error(429, BODY_429) is None,
)

event = engine.ev_loi_http('Anthropic', 429, BODY_429)
check('429 -> marked temporary', event.get('tam_thoi') is True)
check(
    'and the original error text is kept for whoever reads it',
    'Anthropic 429' in event['content'] and 'rate_limit_error' in event['content'],
)

for status in (408, 429, 502, 503, 504, 529):
    check(
        f'{status} is a temporary error',
        engine.ev_loi_http('X', status, 'bận').get('tam_thoi') is True,
    )
# Bad token, bad model, out of money: retrying gives the same answer and only burns calls.
for status in (400, 401, 403, 404, 422):
    check(
        f'{status} is NOT a temporary error',
        engine.ev_loi_http('X', status, 'sai khoá').get('tam_thoi') is None,
    )

check(
    'a status off the list whose body says overloaded is still temporary',
    engine.ev_loi_http('X', 400, 'server is Overloaded, try again').get('tam_thoi') is True,
)


# The provider has just stated the account's REAL limit. That is no passing glitch, and an
# identical retry only earns the same error; the payload has to shrink or the window has to pass.
class LearnedLimit:
    kind = 'context'
    limit = 200000
    requested = 300000
    remedy = 'shrink'
    raw = ''


check(
    'a real limit was read -> NO retry',
    engine.ev_loi_http('X', 429, 'quá dài', fact=LearnedLimit()).get('tam_thoi') is None,
)
check(
    "a Retry-After header means following the provider's word",
    engine.ev_loi_http('X', 429, 'bận', headers={'retry-after': '7'}).get('cho') == 7.0,
)
check(
    'a network error -> temporary',
    engine.ev_loi_exc('X lỗi', httpx.ReadTimeout('quá lâu')).get('tam_thoi') is True,
)
check(
    'a programming error -> NOT temporary',
    engine.ev_loi_exc('X lỗi', ValueError('thiếu khoá')).get('tam_thoi') is None,
)


# ------------------------------------------------------------------
# 2. The retry loop: when it runs again and when it gives in
# ------------------------------------------------------------------
def scripted_stream(attempts, call_log):
    """Each attempt is the list of events that call will yield; the last one repeats."""

    def start():
        index = min(len(call_log), len(attempts) - 1)
        call_log.append(1)

        async def events():
            for item in attempts[index]:
                yield item

        return events()

    return start


def with_retry(attempts, call_log, label='t'):
    return drain(
        lambda: engine.thu_lai_khi_tam_thoi(scripted_stream(attempts, call_log), nhan=label)
    )


def errors_in(events):
    return [e for e in events if e['type'] == 'error']


RATE_LIMITED = engine.ev_loi_http('Anthropic', 429, BODY_429)
GOOD_REPLY = [
    {'type': 'text', 'content': 'Dạ bên em còn hàng ạ.'},
    {'type': 'usage', 'input': 9, 'output': 4},
]

call_log = []
events = with_retry([[RATE_LIMITED], [RATE_LIMITED], GOOD_REPLY], call_log)
check(
    'two temporary failures, then success -> still answers',
    any(e['type'] == 'text' for e in events),
)
check('and leaves no error for the layer above', not errors_in(events))
check('three calls were made', len(call_log) == 3)

call_log = []
final_errors = errors_in(with_retry([[RATE_LIMITED]], call_log))
check(
    'all three attempts fail -> the error is reported EXACTLY once',
    len(final_errors) == 1 and len(call_log) == 3,
)
check('the final error keeps the original text', 'Anthropic 429' in final_errors[0]['content'])
check('and states how many retries were made', 'đã thử lại 3 lần' in final_errors[0]['content'])
# Clearing the mark on the last attempt is what stops two nested wrappers from growing into nine
# model calls, and what keeps `openrouter_stream` (which retries internally) from another layer.
check('CANARY: the final error NO longer invites a rerun', final_errors[0].get('tam_thoi') is None)

call_log = []
events = drain(
    lambda: engine.thu_lai_khi_tam_thoi(
        lambda: engine.thu_lai_khi_tam_thoi(
            scripted_stream([[RATE_LIMITED]], call_log), nhan='trong'
        ),
        nhan='ngoài',
    )
)
check('two nested wrappers do NOT grow into nine model calls', len(call_log) == 3)
check('and still only one error comes out', len(errors_in(events)) == 1)

# Condition 1: once text went out, stop. A rerun would make people read the answer twice.
call_log = []
events = with_retry(
    [[{'type': 'text', 'content': 'Dạ bên em'}, RATE_LIMITED], GOOD_REPLY], call_log
)
check('text already went out -> NO rerun', len(call_log) == 1)
check('and the error still reaches the layer above', any(e['type'] == 'error' for e in events))

# Condition 2, far more important: a tool loop may have sent a message, written a file or set a
# schedule. Rerunning the loop would do all of that again.
call_log = []
with_retry(
    [[{'type': 'tool_call', 'name': 'zalo_send_message'}, RATE_LIMITED], GOOD_REPLY], call_log
)
check('CANARY: once a tool has run there is ABSOLUTELY no rerun', len(call_log) == 1)

# When the provider asks for a longer wait than anyone will sit through, report at once rather
# than freezing the screen for half a minute first.
call_log = []
too_long = engine.ev_loi_http(
    'X', 429, 'bận', headers={'retry-after': str(engine._WINDOW_WAIT_MAX + 30)}
)
with_retry([[too_long]], call_log)
check('Retry-After beyond the limit -> report now instead of waiting', len(call_log) == 1)

call_log = []
events = with_retry(
    [
        [{'type': 'meta', 'model': 'opus'}, RATE_LIMITED],
        [{'type': 'meta', 'model': 'opus'}] + GOOD_REPLY,
    ],
    call_log,
)
check(
    'meta is emitted only ONCE across reruns', len([e for e in events if e['type'] == 'meta']) == 1
)

# An error WITHOUT the mark goes straight through; nobody may guess again by scanning its text.
call_log = []
with_retry([[{'type': 'error', 'content': 'Anthropic 429: bận'}]], call_log)
check('an unmarked error -> no rerun', len(call_log) == 1)

# ------------------------------------------------------------------
# 3. All eight brains retry; none is left behind
# ------------------------------------------------------------------
import main  # noqa: E402

main.openai_oauth.valid_creds = lambda: {'access_token': 'tok', 'account_id': 'acc'}

calls_per_engine = {}


def fails_once_then_answers(name):
    def stream(*args, **kwargs):
        calls_per_engine[name] = calls_per_engine.get(name, 0) + 1

        async def events():
            if calls_per_engine[name] == 1:
                yield engine.ev_loi_http('X', 429, BODY_429)
                return
            yield {'type': 'text', 'content': 'xong'}

        return events()

    return stream


ENGINE_STREAMS = (
    'openrouter_stream',
    'openai_stream',
    'gemini_stream',
    'groq_stream',
    'deepseek_stream',
    'ollama_stream',
    'ollama_local_stream',
    'openai_compat_stream',
    'openai_responses_stream',
    'anthropic_stream',
    'anthropic_compat_stream',
    'muse_stream',
)
for stream_name in ENGINE_STREAMS:
    setattr(main.engine, stream_name, fails_once_then_answers(stream_name))
# The Claude Code subscription no longer goes through engine.*: it runs the `claude` binary (the
# borrowed OAuth token path is gone, see claude_auth.py). It still has to sit INSIDE the retry
# loop, which is what this canary watches, so only the fake's plug point moves.
main._claude_sub_stream = fails_once_then_answers('_claude_sub_stream')
# Gemini CLI (the 9th brain) likewise runs the `gemini` binary instead of engine.*, and still
# belongs inside the retry loop like every other brain.
main._gemini_sub_stream = fails_once_then_answers('_gemini_sub_stream')
# Antigravity CLI (the 10th brain) likewise runs the `agy` binary, outside engine.*.
main._antigravity_sub_stream = fails_once_then_answers('_antigravity_sub_stream')
# Grok Build CLI (the 11th brain) likewise runs the `grok` binary, outside engine.*.
main._grok_sub_stream = fails_once_then_answers('_grok_sub_stream')

left_behind = []
for provider in [d['id'] for d in main.PROVIDER_DEFS]:
    calls_per_engine.clear()
    events = drain(
        lambda p=provider: main._api_stream(p, 'k', 'm', [{'role': 'user', 'content': 'hi'}])
    )
    if not any(e['type'] == 'text' for e in events) or sum(calls_per_engine.values()) < 2:
        left_behind.append(provider)
check(
    f'CANARY: all {len(main.PROVIDER_DEFS)} brains retry on their own after a 429',
    left_behind == [],
)
if left_behind:
    print('     left behind: ' + ', '.join(left_behind))

# ------------------------------------------------------------------
# 4. The real incident: a dedicated bot hits a 429 while on duty
# ------------------------------------------------------------------
# This measures that very case: a passing 429 must not become a technical apology to the person
# writing in, and certainly must not wake the person on call.
DUTY_BOT = {
    'id': 'bot_x',
    'name': 'CRM - Coaching',
    'brain': 'brain-bot',
    'muc_quyen': 'suggest',
    'agent': {'brain': 'brain-bot', 'slug': 'coach'},
    '_tai_lieu': {'co': True, 'khoi': '### Lịch\n\nHọc phí 5 triệu', 'nguon': ['gia.md']},
}
bot_calls = []


def anthropic_limited_once(*args, **kwargs):
    bot_calls.append(1)

    async def events():
        if len(bot_calls) == 1:
            yield engine.ev_loi_http('Anthropic', 429, BODY_429)
            return
        yield {'type': 'text', 'content': 'Dạ lớp còn chỗ ạ.'}
        yield {'type': 'usage', 'input': 30, 'output': 9}

    return events()


def anthropic_always_limited(*args, **kwargs):
    bot_calls.append(1)

    async def events():
        yield engine.ev_loi_http('Anthropic', 429, BODY_429)

    return events()


def customer_asks():
    return asyncio.run(
        main._tg_answer_engine(
            'còn chỗ không em',
            {'chat_id': '1', 'chat_type': 'private'},
            None,
            chat_id='1',
            sess={'last': None, 'sent': set()},
            brain='brain-bot',
            mcfg={},
            prov='anthropic-api',
            kind='api',
            api_key='k',
            api_model='opus',
            bot=DUTY_BOT,
        )
    )


main.engine.anthropic_stream = anthropic_limited_once
outcome = customer_asks()
check(
    'CANARY: the bot hits a single 429 -> still answers the customer normally',
    isinstance(outcome, dict) and 'còn chỗ' in (outcome.get('text') or ''),
)
check(
    'and returns no error string (that string is what wakes the person on call)',
    not isinstance(outcome, str),
)
check('a second call really happened', len(bot_calls) == 2)

# A real outage must still be reported: this is no excuse to swallow errors.
bot_calls.clear()
main.engine.anthropic_stream = anthropic_always_limited
outcome = customer_asks()
check(
    'out of options -> the person on call still gets the error',
    isinstance(outcome, str) and '429' in outcome,
)
check(
    'and it says the retries were already made',
    isinstance(outcome, str) and 'đã thử lại' in outcome,
)
check(
    'NO em dash in the returned error', EM_DASH not in (outcome if isinstance(outcome, str) else '')
)


# ------------------------------------------------------------------
# 5. Waiting at the RIGHT pace: a 429 is not a network hiccup
# ------------------------------------------------------------------
# The same bot card came back, this time with "(đã thử lại 3 lần)". So the machine retried three
# times and still got 429. The numbers show why: the default pace is 1 s, 2 s, 4 s, so all three
# retries fit in seven seconds while Anthropic's limit window is counted in minutes. Three asks
# in seven seconds just collect the same 429 three times.
def utc_stamp(seconds_from_now):
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


# 5a. Anthropic does not always send Retry-After, but ALWAYS sends when the window reopens.
# Ignoring those headers means guessing blind, and guessing 1 second for a window of minutes.
reset_headers = {
    'anthropic-ratelimit-requests-reset': utc_stamp(40),
    'anthropic-ratelimit-tokens-reset': utc_stamp(90),
}
wait = engine._parse_retry_after(reset_headers)
check("without Retry-After, Anthropic's reset stamps are read", wait is not None)
check(
    'and the EARLIEST window is used (too short leaves a retry, too long just idles)',
    wait is not None and 30 < wait <= 45,
)
check(
    'Retry-After still wins when both are present',
    engine._parse_retry_after(dict(reset_headers, **{'retry-after': '3'})) == 3.0,
)
check(
    'a stamp already in the past is dropped (clocks on two machines often differ)',
    engine._parse_retry_after({'anthropic-ratelimit-tokens-reset': utc_stamp(-30)}) is None,
)
check(
    'an unreadable stamp is dropped without raising',
    engine._parse_retry_after({'anthropic-ratelimit-tokens-reset': 'hôm qua'}) is None,
)
check('no headers at all still gives None as before', engine._parse_retry_after({}) is None)

# 5b. When no provider says anything, guess, but guess by the KIND of error.
check(
    'a 429 carries its real status so the layer above can pick a pace',
    engine.ev_loi_http('X', 429, 'bận').get('ma') == 429,
)

backoff_requests.clear()
with_retry([[RATE_LIMITED]], [])
bases_for_429 = [kwargs.get('base') for _, kwargs in backoff_requests]
check(
    'a 429 waits at the quota pace, not the network-hiccup pace',
    bases_for_429 and all(base and base >= 5.0 for base in bases_for_429),
)

backoff_requests.clear()
with_retry([[engine.ev_loi_http('X', 502, 'bận')]], [])
check(
    'a 5xx keeps the old fast pace (a second later it usually works)',
    backoff_requests and all(not kwargs.get('base') for _, kwargs in backoff_requests),
)

# 5c. The last sentence goes straight to the OWNER's bot card. A JSON blob says nothing about
# what to do next.
last_event = with_retry([[RATE_LIMITED]], [])[-1]
check(
    'out of options it says this is a quota limit, not just raw JSON',
    'hạn mức' in last_event['content'],
)
check('and points to the way forward', 'Models' in last_event['content'])
check(
    'the original error is still there for lookup',
    'Anthropic 429' in last_event['content'] and 'rate_limit_error' in last_event['content'],
)
check('no em dash', EM_DASH not in last_event['content'])

# When the provider asks for a longer wait than anyone can sit through, say how long is left.
long_wait = engine.ev_loi_http(
    'X', 429, 'bận', headers={'retry-after': str(engine._WINDOW_WAIT_MAX + 40)}
)
last_event = with_retry([[long_wait]], [])[-1]
check(
    'a wait that is too long is reported at once WITH how long is left',
    'cửa sổ mở lại sau' in last_event['content'],
)

# ------------------------------------------------------------------
# 6. A connection cut halfway
# ------------------------------------------------------------------
# A real case on a Windows machine with the OpenAI Compatible brain:
#   ⚠ OpenAI Compatible lỗi: ReadError <- ReadError <- BrokenResourceError <- ConnectionAbortedError(
#     [WinError 1236] The network connection was aborted by the local system)
# The connection opened and was then cut. Before this change `_RETRY_EXC` only held ConnectError,
# so a ReadError was never retried and the turn died on the first hit.
cut = httpx.ReadError('[WinError 1236] The network connection was aborted by the local system')
cut_event = engine.ev_loi_exc('OpenAI Compatible lỗi', cut)
check('ReadError (connection cut) is a temporary error', cut_event.get('tam_thoi') is True)
check('so is WriteError', engine.ev_loi_exc('X', httpx.WriteError('x')).get('tam_thoi') is True)
check(
    'a programming error is still NOT retried',
    engine.ev_loi_exc('X', KeyError('k')).get('tam_thoi') is None,
)

last_event = with_retry([[cut_event]] * 3, [])[-1]
check(
    'a network that keeps dropping ends with what to do, not just the error string',
    'Gửi lại tin' in last_event['content'] and 'WinError 1236' in last_event['content'],
)
check(
    'the last event carries no internal marks',
    'mang' not in last_event and 'tam_thoi' not in last_event,
)


# The tool loop calls the model several times per turn. A network drop in one round resends
# THAT round only, even if a tool ran in an earlier round (the layer above can no longer rerun
# the whole turn).
class ScriptedHttpClient:
    """Each post() takes the next step: an exception is raised, a string becomes the reply."""

    steps = []
    posts = 0

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, *a, **kw):
        ScriptedHttpClient.posts += 1
        step = ScriptedHttpClient.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        body = {
            'choices': [{'message': {'content': step}}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
        }
        return httpx.Response(200, json=body, request=httpx.Request('POST', 'https://x'))


def run_tool_loop(steps):
    ScriptedHttpClient.steps = list(steps)
    ScriptedHttpClient.posts = 0
    real_client = engine.httpx.AsyncClient
    engine.httpx.AsyncClient = ScriptedHttpClient
    try:
        return drain(
            lambda: engine._cc_tool_loop(
                'https://x',
                {},
                'm',
                [{'role': 'user', 'content': 'alo'}],
                [],
                None,
                {},
                'OpenAI Compatible',
            )
        )
    finally:
        engine.httpx.AsyncClient = real_client


events = run_tool_loop([httpx.ReadError('cắt'), 'Dạ em đây'])
check(
    'tool loop: one network drop is resent and answered',
    any(e.get('type') == 'text' and 'Dạ em đây' in e.get('content', '') for e in events)
    and not any(e.get('type') == 'error' for e in events),
)
check('tool loop: exactly two sends', ScriptedHttpClient.posts == 2)

events = run_tool_loop([httpx.ReadError('cắt')] * engine._LAN_GUI_VONG)
loop_errors = [e for e in events if e.get('type') == 'error']
check(
    'tool loop: endless drops stop at the right count, no infinite resend',
    ScriptedHttpClient.posts == engine._LAN_GUI_VONG,
)
check(
    'tool loop: when out of tries the error has the retry count and the advice',
    loop_errors
    and 'đã thử lại' in loop_errors[-1]['content']
    and 'Gửi lại tin' in loop_errors[-1]['content'],
)
check(
    'tool loop: the last error does NOT invite the layer above to rerun the turn (no blow-up)',
    loop_errors and not loop_errors[-1].get('tam_thoi'),
)

run_tool_loop([httpx.ReadTimeout('chậm')])
check(
    'tool loop: a timeout is NOT resent inside the loop (180 seconds x 3 is too long)',
    ScriptedHttpClient.posts == 1,
)

print(('\nFAILED: ' + ', '.join(failures)) if failures else '\nAll passed')
sys.exit(1 if failures else 0)
