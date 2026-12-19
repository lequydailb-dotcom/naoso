"""Groq enforces FOUR limits at once, and Naota used to lump all four together.

Run with `python tests/run.py groq_bon_han_muc`.

The sentence a user actually got on screen:

    "groq báo request quá lớn. Naota đã tự rút gọn ngữ cảnh và thử lại một lần nhưng vẫn
     không vừa. Lượt này cần khoảng 0 token, trong khi groq giới hạn 12,000 token mỗi phút."

That one sentence is wrong three times:

  1. "request quá lớn" is a guess. A Groq plan caps tokens per minute, REQUESTS per minute,
     tokens per DAY and requests per day, and every one of them opens with "Rate limit reached".
     The old code read that very phrase as "too large", so three of the four got the wrong label.
  2. "cần khoảng 0 token": the 0 means nothing could be read out of the error.
  3. "12,000 token mỗi phút": Groq never said that number; it came from the model_limits lookup
     table. Pairing an unreadable number with a looked up one, in a sentence that sounds like it
     understood, is the worst kind of failure: wrong, and it hides the evidence of being wrong.

The knock on effect: no number read means shrink_to = 0, and with shrink_to = 0 _shrink_messages
only drops history and returns without touching the system prompt, which is the part that grew.
So "đã tự rút gọn" barely trimmed anything.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-groq4-')

import adaptive_context_runtime as acr  # noqa: E402
import config as cfg  # noqa: E402
import limit_learner as ll  # noqa: E402
import main  # noqa: E402

MODEL = 'llama-3.3-70b-versatile'
TPM = 'tokens per minute (TPM)'
RPM = 'requests per minute (RPM)'
TPD = 'tokens per day (TPD)'
RPD = 'requests per day (RPD)'
failed = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


def rate_limited(dimension, limit, used, requested, retry='Please try again in 2s.'):
    """Groq's "Rate limit reached" wording, word for word; only the dimension part differs."""
    return (
        f'Rate limit reached for model `{MODEL}` in organization `org_01` service tier '
        f'`on_demand` on {dimension}: Limit {limit}, Used {used}, Requested {requested}. {retry}'
    )


TOO_LARGE_FULL = (
    f'Request too large for model `{MODEL}` in organization `org_01` service tier `on_demand` '
    'on tokens per minute (TPM): Limit 12000, Requested 21446, please reduce your message size '
    'and try again.'
)
TOO_LARGE_SHORT = (
    'Request too large for model `x` on tokens per minute (TPM): Limit 12000, Requested 21446'
)


def learned_budget(settings, model):
    return acr.AdaptiveContextCanary._learned_quota(settings, 'groq', model)


def learn(model, status, body):
    ll.remember('groq', model, ll.parse_limit_error(status, body))


# 1. Each of the four limits leads to its own conclusion
# (label, error body, expected kind, expected remedy)
SAMPLES = [
    ('token mỗi phút, lượt này quá to', TOO_LARGE_FULL, 'tpm', 'shrink'),
    (
        'token mỗi phút, cửa sổ đã đầy',
        rate_limited(TPM, 12000, 8812, 4701, 'Please try again in 7.5s.'),
        'tpm',
        'wait',
    ),
    ('SỐ LƯỢT mỗi phút', rate_limited(RPM, 30, 30, 1), 'rpm', 'wait'),
    (
        'token mỗi NGÀY',
        rate_limited(TPD, 100000, 100000, 3200, 'Please try again in 6h12m.'),
        'tpd',
        'wait_long',
    ),
    (
        'SỐ LƯỢT mỗi ngày',
        rate_limited(RPD, 14400, 14400, 1, 'Please try again in 3h.'),
        'rpd',
        'wait_long',
    ),
]
for label, body, kind, remedy in SAMPLES:
    fact = ll.parse_limit_error(429, body)
    check(f'[{label}] is recognised', fact is not None)
    check(f"[{label}] is classified as '{kind}'", fact is not None and fact.kind == kind)
    check(f"[{label}] remedy is '{remedy}'", fact is not None and fact.remedy == remedy)

# The heart of the fix: limits other than tokens per minute are NOT a size error.
for label, body, _kind, _remedy in SAMPLES[2:]:
    fact = ll.parse_limit_error(429, body)
    check(
        f'CANARY: [{label}] is NOT labelled a size error',
        fact is not None and fact.kind != 'context' and fact.source != 'unparsed_size_error',
    )

# 2. A limit that counts REQUESTS must never turn into a token budget
# Taking 0.75 of the requests per minute "Limit 30" would mean "shrink the context to 22 tokens".
per_minute_requests = ll.parse_limit_error(429, rate_limited(RPM, 30, 30, 1))
check(
    'CANARY: 30 REQUESTS per minute does not yield a 22 token shrink target',
    ll.shrink_target(per_minute_requests) == 0,
)
check('and cannot serve as a budget', not per_minute_requests.usable_as_budget)

# A DAILY limit does count tokens, yet it is no ceiling for ONE request either.
per_day_tokens = ll.parse_limit_error(429, rate_limited(TPD, 100000, 100000, 3200))
check(
    'a 100k tokens per DAY limit is still recorded as counting tokens', per_day_tokens.counts_tokens
)
check(
    'CANARY: but it is NOT used as the ceiling for one request',
    not per_day_tokens.usable_as_budget and ll.shrink_target(per_day_tokens) == 0,
)


# 3. What the user is told has to match the remedy
def user_message(body):
    fact = ll.parse_limit_error(429, body)
    hit = {}
    if fact:
        fields = ('limit', 'requested', 'used', 'kind', 'remedy', 'retry_after', 'raw')
        hit = {name: getattr(fact, name) for name in fields}
    return main._limit_autoshrink_message('groq', MODEL, hit)


said = user_message(rate_limited(TPD, 100000, 100000, 3200, 'Please try again in 6h12m.'))
check('[day] says it is a DAILY limit', 'NGÀY' in said)
# The old build pointed someone already stuck down the wrong road right here.
check('CANARY: [day] says PLAINLY that shrinking will not help', 'không giúp gì' in said)
check('[day] names the ways out that really exist', 'sang ngày' in said and 'Models' in said)
check('[day] does NOT claim Naota already shrank anything', 'đã tự rút gọn' not in said)

said = user_message(rate_limited(RPM, 30, 30, 1))
check('[requests/min] names the right unit, the number of requests', 'số lượt mỗi phút' in said)
check(
    '[requests/min] says to wait, not to shrink',
    'hỏi lại' in said and 'Rút gọn câu hỏi không giúp' in said,
)

said = user_message(
    'Request too large for model `x` on tokens per minute (TPM): Limit 12000, '
    'Requested 21446, please reduce your message size and try again.'
)
check('[too large] keeps the old route: shrink, then report', 'đã tự rút gọn' in said)
check(
    "[too large] quotes Groq's OWN numbers, not the lookup table",
    '12,000' in said and '21,446' in said,
)

# 4. When the error is not understood, quote it as is instead of inventing a neat sentence
said = user_message('Rate limit reached. Please try again in 12s.')
check("[unknown dimension] carries Groq's original words", 'Rate limit reached' in said)
check('[unknown dimension] still gives the remedy (wait 12 seconds)', '12 giây' in said)
# Traces of the old wrong sentence: any of them left means the bug is still there.
for leftover in ('0 token', 'request quá lớn'):
    check(f"CANARY: the invented phrase '{leftover}' is gone", leftover not in said.casefold())

said = main._limit_autoshrink_message(
    'groq', 'm', {'limit': 0, 'remedy': 'unknown', 'raw': 'Some brand new error text'}
)
check('[completely new] admits it does not know what to do', 'chưa biết' in said)
check('[completely new] and still shows the original text', 'Some brand new error text' in said)
check('no em dash is used', '\u2014' not in said)

# 5. No retry when a retry certainly cannot help
main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
loop_start = main_source.find('if not hit or attempt >= 2:')
# Cut up to the END of the retry loop (the _shrink_messages call) rather than a fixed number of
# characters: with a fixed count a few new lines slide the window off the code that matters and
# the assertion goes red for an unrelated reason.
loop_end = main_source.find('messages = _shrink_messages(messages, target)', loop_start) + 60
retry_loop = main_source[loop_start:loop_end]
check('the retry loop was cut out correctly', 0 < len(retry_loop) < 4000)
check(
    'CANARY: retries happen only when the remedy is shrink or wait',
    'if str(hit.get("remedy") or "") not in ("shrink", "wait"):' in retry_loop
    and retry_loop.count('break') >= 3,
)
# With no number in this error, fall back to the limit LEARNED earlier. This used to be blank:
# target 0 made _shrink_messages drop history only and leave the system prompt alone.
check(
    'CANARY: with no number read, the learned limit is used',
    'limit_learner.learned_token_limit(t.prov, model)' in retry_loop,
)
check(
    'and with no number at all it STOPS instead of resending the same thing',
    'if target <= 0:\n            break' in retry_loop,
)
check(
    'the notice says how far it shrank',
    'rồi thử lại' in retry_loop and '{target:,}' in retry_loop,
)

# 6. The router uses a learned limit on its own, without waiting for anyone to declare it
# The old order was backwards: fail closed demanded a declared quota first, so the context
# savings were off exactly when the limit bit. ONE refusal is enough to know.
shipped = {'context_runtime': cfg._DEFAULT['context_runtime']}
ll.reset()
check(
    'no error seen yet means no budget (no guessing)',
    learned_budget(shipped, MODEL) is None,
)

learn(MODEL, 413, TOO_LARGE_SHORT)
budget = learned_budget(shipped, MODEL)
check('CANARY: ONE refusal is enough to have a budget', isinstance(budget, dict))
check(
    'the budget sits below the real limit (room for the sliding window)',
    budget and 0 < budget['hard_input'] < 12000,
)
check('room is kept for the answer', budget and budget['reserved'] > 0)
check(
    'it is marked as learned, not passed off as declared by hand',
    budget and budget['id'].startswith('learned:'),
)

# Limits that count REQUESTS must not get in here.
ll.reset()
learn('m2', 429, rate_limited(RPM, 30, 30, 1))
check(
    'CANARY: a REQUEST counting limit does not become a token budget',
    learned_budget(shipped, 'm2') is None,
)
ll.reset()
learn('m3', 429, rate_limited(TPD, 100000, 100000, 3200))
check(
    'CANARY: a DAILY limit does not become a per request ceiling',
    learned_budget(shipped, 'm3') is None,
)

# It can be switched off in config, and a broken setting returns None instead of failing mid chat.
ll.reset()
learn('m4', 413, 'Request too large on tokens per minute (TPM): Limit 12000, Requested 21446')
switched_off = {'context_runtime': {'learned_quota': {'enabled': False}}}
check('an operator can switch it off', learned_budget(switched_off, 'm4') is None)
broken_settings = (
    {},
    {'context_runtime': {'learned_quota': {'safety_factor': 'abc'}}},
    {'context_runtime': {'learned_quota': {'reserved_output_tokens': 999999}}},
)
for broken in broken_settings:
    outcome = learned_budget(broken, 'm4')
    check(
        f'broken setting {str(broken)[:44]} does not crash',
        outcome is None or isinstance(outcome, dict),
    )

# WIRED INTO THE REAL PATH. A working function is not enough: "right code, green test, nobody
# calls it" kept recurring on this branch, so look at the place that builds the budget itself.
acr_source = (ROOT / 'server' / 'adaptive_context_runtime.py').read_text(encoding='utf-8')
check(
    'CANARY: _prepare REALLY reaches the learned budget',
    'budget = self._learned_quota(settings, provider, model)' in acr_source
    and 'budget = self._pick_budget(conf, provider, model, on_plan)' in acr_source,
)

# The error event must CARRY the remedy and the original text up to the next layer. Without those
# two fields main.py cannot tell the truth when it does not understand an error, even though
# limit_learner did.
engine_source = (ROOT / 'server' / 'engine.py').read_text(encoding='utf-8')
event_builder = engine_source[engine_source.find('def _limit_event(') :][:900]
needed_fields = (
    "'shrink_to': limit_learner.shrink_target(fact)",
    "'remedy': fact.remedy",
    "'raw': fact.raw",
)
reports = engine_source.count('_limit_event(') + engine_source.count('_learn_limit(')
check(
    'CANARY: every over limit report carries the remedy and the original text',
    # A single builder makes every limit_exceeded event and all reports go through it.
    engine_source.count("'type': 'limit_exceeded'") == 1
    and all(field in event_builder for field in needed_fields)
    and reports >= 7,
)

# A quota declared by hand must WIN over a learned one: that is the operator's explicit intent.
order_start = acr_source.find('budget = self._quota(settings, provider, model)')
order_block = acr_source[order_start : order_start + 400]
check(
    'CANARY: a hand declared quota is tried BEFORE the learned one',
    order_block.find('self._quota(') < order_block.find('self._learned_quota('),
)
check(
    'and the learned one before the subscription ceiling',
    order_block.find('self._learned_quota(') < order_block.find('self._subscription_quota('),
)

print()
if failed:
    print(f'THẤT BẠI {len(failed)}: {failed}')
    sys.exit(1)
print('OK - test_groq_bon_han_muc: tất cả pass')
