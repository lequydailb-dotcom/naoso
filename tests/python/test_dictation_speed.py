"""Finishing a dictation is quick again and drops nothing (2026-11-13).

    python tests/run.py dictation_speed

The owner, 2026-11-13: "phần đang viết lại câu cho đúng nó rất chậm" and "phần chép lời real time
thì nó lại thường bị sai". No network here, every model is a fake. What is pinned:
  - the word rules return the same result as before, far faster (similar_from never alters one);
  - an everyday run of words is not mistaken for a name ("đã viết" is not "Naota", "cần và" is not
    "Canva");
  - MCP connection names reach the model's prompt but never the fuzzy rules;
  - the quick API key is called with thinking turned down and room for the whole sentence, per
    vendor;
  - an answer cut off at the token limit is rejected rather than used as the sentence;
  - a long dictation keeps every word, both in the rewrite and in POST /stt/fix (which used to cut
    at 2000 characters);
  - all attempts together fit inside the time the browser waits;
  - main.py lowers the thinking of the CLI doing the rewrite (Claude Code flag, Codex config).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import random
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-dictation-speed-'))

import main  # noqa: E402
import nghe_sua  # noqa: E402
import transcript_fix  # noqa: E402
import voice_ear  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def fresh_rewrite(ask):
    """Point the rewrite at `ask` and forget cached results."""
    transcript_fix._ASK = ask
    transcript_fix._rewrite_cache.clear()


# similar_from: a cheap 0 for pairs that cannot reach the floor, the exact score otherwise.
FLOOR = 0.8


def random_word(rng, alphabet='davitkgsnmore'):
    return ''.join(rng.choice(alphabet) for _ in range(rng.randint(1, 9)))


def similar_from_matches_full_score(pairs=3000):
    random.seed(3)
    for _ in range(pairs):
        left, right = random_word(random), random_word(random)
        exact = nghe_sua.do_giong(left, right)
        fast = nghe_sua.similar_from(left, right, FLOOR)
        expected = exact if exact >= FLOOR else 0.0
        if fast != expected:
            return False
    return True


check(
    'similar_from: the full score at or above the floor, 0 below it (3000 random pairs)',
    similar_from_matches_full_score(),
)
check(
    'similar_from: equal keys are 1.0, an empty one is 0.0',
    nghe_sua.similar_from('davit', 'davit', FLOOR) == 1.0
    and nghe_sua.similar_from('', 'davit', FLOOR) == 0.0,
)

# Speed of the rule pass.
SPOKEN = (
    'phần nhận voice khi mà ấn tạm dừng ấy nó rất chậm và khi mà ấn dừng ghi để sửa nó rất chậm và ngay cả cái '
    'phần nhận voice này thì nó thường xuyên bị sai ví dụ anh đọc ravist OS thì nó bị sai em giúp anh tối ưu '
    'tốc độ và cải thiện cái phần chép lời này nhé'
)
CONNECTION_NAMES = [
    'Gmail',
    'Google Calendar',
    'Google Drive',
    'Meta ADS',
    'Supabase',
    'Webcake MCP',
    'Pancake POS',
    'Notion',
    'Slack',
    'Zalo',
    'Shopee',
    'Haravan',
    'KiotViet',
    'TikTok Ads',
]
filler_terms = ['Từ khoá %d' % i for i in range(60)]
ninety_terms = (CONNECTION_NAMES + nghe_sua.fix_vocabulary({}) + filler_terms)[:90]
started = time.perf_counter()
nghe_sua.sua(' '.join([SPOKEN] * 5), ninety_terms)
elapsed = time.perf_counter() - started
print(f'     (400 words, 90 terms: {elapsed * 1000:.0f} ms; it took about 17800 ms before)')
check('rules: a 400-word dictation with 90 terms takes well under two seconds', elapsed < 2.0)

# Everyday words are not names.
vocab = nghe_sua.fix_vocabulary({'voice': {'hotwords': 'Canva, Pancake'}})
EVERYDAY = [
    'em làm rồi đã viết xong',
    'thôi đã viết rồi',
    'anh cần và em cũng cần',
    'ừ đã việc gì đâu',
    'anh thấy cần va chạm ít thôi',
]
for sentence in EVERYDAY:
    check(f'everyday words stay: {sentence!r}', nghe_sua.sua(sentence, vocab) == sentence)
check(
    'a misheard name is still fixed: Nauta ơi',
    nghe_sua.sua('Nauta ơi, mở lịch', vocab) == 'Naota ơi, mở lịch',
)
check(
    'a name split in two is still fixed: Nau ta ơi',
    nghe_sua.sua('Nau ta ơi, tóm tắt email', vocab).startswith('Naota ơi'),
)
check(
    'an everyday group spelled like the term is still the term',
    nghe_sua.sua('mở Naota giúp anh', vocab) == 'mở Naota giúp anh',
)

# MCP names go to the prompt, not into the rules.
prompts_seen = []


async def echo_transcript(prompt):
    """Answer with exactly the machine transcript the prompt carries."""
    prompts_seen.append(prompt)
    return prompt.split('<cau_may_chep>\n', 1)[1].split('\n</cau_may_chep>', 1)[0]


real_labels = voice_ear._mcp_labels
voice_ear._mcp_labels = lambda: ['Canva', 'Webcake MCP']
real_ask, real_quick = transcript_fix._ASK, transcript_fix._ask_quick_api
transcript_fix._ask_quick_api = None
fresh_rewrite(echo_transcript)
asyncio.run(transcript_fix.rewrite_transcript({}, 'anh cần và em làm trang này', []))
last_prompt = prompts_seen[-1]
check(
    'rules: an MCP name does not rewrite everyday words',
    '<cau_may_chep>\nanh cần và em làm trang này\n' in last_prompt,
)
check(
    'prompt: the MCP names are there for the model',
    'Canva' in last_prompt and 'Webcake MCP' in last_prompt,
)
voice_ear._mcp_labels = real_labels


# The request body for the quick key, per vendor.
def quick_body(vendor, model, sentence='một hai'):
    return transcript_fix.quick_api_body(vendor, model, 'sys', 'p', sentence)


QUICK_BODY_CASES = [
    (
        'Groq gpt-oss: thinking low, room for the sentence and the thinking',
        ('groq', 'openai/gpt-oss-120b', 'một ' * 100),
        lambda body: body.get('reasoning_effort') == 'low'
        and body['max_tokens'] >= 6 * 100 + 200 + 1000,
    ),
    (
        'Groq qwen3: thinking off',
        ('groq', 'qwen/qwen3-32b'),
        lambda body: body.get('reasoning_effort') == 'none',
    ),
    (
        'Groq llama: no thinking field (it would refuse one)',
        ('groq', 'llama-3.3-70b-versatile'),
        lambda body: 'reasoning_effort' not in body and body['max_tokens'] > 0,
    ),
    (
        'Gemini 2.5 flash: thinking off',
        ('gemini', 'gemini-2.5-flash'),
        lambda body: body.get('reasoning_effort') == 'none',
    ),
    (
        'DeepSeek: thinking switched off out loud',
        ('deepseek', 'deepseek-flash'),
        lambda body: body.get('thinking') == {'type': 'disabled'},
    ),
    (
        'OpenAI gpt-5: low, max_completion_tokens, no temperature',
        ('openai', 'gpt-5-mini'),
        lambda body: body.get('reasoning_effort') == 'low'
        and 'max_completion_tokens' in body
        and 'temperature' not in body
        and 'max_tokens' not in body,
    ),
    (
        'OpenAI gpt-4o-mini: as before (temperature 0, max_tokens, no thinking field)',
        ('openai', 'gpt-4o-mini'),
        lambda body: body.get('temperature') == 0
        and 'max_tokens' in body
        and 'reasoning_effort' not in body,
    ),
]
for label, call, expectation in QUICK_BODY_CASES:
    check(label, expectation(quick_body(*call)))
check(
    'quick timeout: 5 s for a short sentence, more for a long one, capped',
    transcript_fix.quick_timeout('một hai') < 5.1
    and 5.1 < transcript_fix.quick_timeout('một ' * 300) <= transcript_fix.QUICK_TIMEOUT_MAX_S,
)


# An answer cut at the token limit is rejected.
class CannedResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class CannedHttpClient:
    """httpx.AsyncClient stand-in: replies with `answer`, remembers the JSON it was sent."""

    answer = None

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        CannedHttpClient.sent = json
        return CannedResponse(CannedHttpClient.answer)


def completion(content, finish_reason):
    return {'choices': [{'message': {'content': content}, 'finish_reason': finish_reason}]}


real_http_client = transcript_fix.httpx.AsyncClient
transcript_fix.httpx.AsyncClient = CannedHttpClient
QUICK_PICK = ('groq', 'gk', 'openai/gpt-oss-120b', 'https://example.invalid')
CannedHttpClient.answer = completion('Câu bị cắt ở', 'length')
try:
    asyncio.run(real_quick(QUICK_PICK, 'p', 'câu bị cắt ở giữa chừng'))
    truncated_rejected = False
except RuntimeError:
    truncated_rejected = True
check('an answer stopped at the token limit is a failure, not the sentence', truncated_rejected)
CannedHttpClient.answer = completion('Câu đầy đủ.', 'stop')
check(
    'a finished answer is the sentence',
    asyncio.run(real_quick(QUICK_PICK, 'p', 'câu đầy đủ')) == 'Câu đầy đủ.',
)
check(
    'the request sent is the one quick_api_body builds',
    CannedHttpClient.sent.get('reasoning_effort') == 'low',
)
transcript_fix.httpx.AsyncClient = real_http_client

# A long dictation keeps every word.
VERY_LONG = ' '.join(
    ['anh nói một đoạn dài về việc tối ưu tốc độ của phần chép lời'] * 160
)  # ~9800 chars
model_calls = []


async def must_not_be_asked(prompt):
    model_calls.append(prompt)
    return 'x'


fresh_rewrite(must_not_be_asked)
outcome = asyncio.run(transcript_fix.rewrite_transcript({}, VERY_LONG, []))
check(
    'longer than MAX_REWRITE_CHARS: every word kept, no model asked',
    len(VERY_LONG) > transcript_fix.MAX_REWRITE_CHARS
    and outcome['text'] == VERY_LONG
    and not model_calls
    and outcome['source'] == 'rules',
)

MEDIUM = ' '.join(['anh nói một đoạn dài về việc tối ưu tốc độ'] * 70)  # ~3000 chars
fresh_rewrite(echo_transcript)
response = client.post('/stt/fix', json={'text': MEDIUM, 'final': True, 'context': []})
check(
    'POST /stt/fix no longer cuts at 2000 characters',
    len(MEDIUM) > 2000 and response.json().get('text') == MEDIUM,
)
response = client.post('/stt/fix', json={'text': MEDIUM})
check(
    'POST /stt/fix without final: a long text keeps every word',
    response.json().get('text') == MEDIUM,
)

# The whole rewrite fits inside the browser's wait.
attempts = []


async def quick_key_hangs(*a, **k):
    attempts.append('quick')
    await asyncio.sleep(30)


async def main_model_too_late(prompt):
    attempts.append('main')
    return 'x'


transcript_fix._ask_quick_api = quick_key_hangs
real_budget = transcript_fix.BUDGET_S
transcript_fix.BUDGET_S = 1.5
fresh_rewrite(main_model_too_late)
settings = {'model': {'main': {'provider': 'anthropic-cli'}, 'groq_api_key': 'gk'}}
started = time.monotonic()
outcome = asyncio.run(transcript_fix.rewrite_transcript(settings, 'kiểm tra giúp anh', []))
elapsed = time.monotonic() - started
transcript_fix.BUDGET_S = real_budget
check(
    'a quick key that hangs is cut at the budget, the CLI is not started too late, the words stay',
    1.3 < elapsed < 3.0
    and attempts == ['quick']
    and outcome == {'text': 'kiểm tra giúp anh', 'source': 'rules', 'ai': False},
)
check("the budget fits inside the browser's 25-second wait", transcript_fix.BUDGET_S < 25)

transcript_fix._ASK, transcript_fix._ask_quick_api = real_ask, real_quick

# main.py: the CLI doing the rewrite thinks at the lowest level.
main_src = open(os.path.join(SERVER, 'main.py'), encoding='utf-8').read()
rewrite_ask_src = main_src[
    main_src.index('async def _transcript_rewrite_ask') : main_src.index(
        'transcript_fix.wire(ask=_transcript_rewrite_ask)'
    )
]
check(
    'Claude Code rewrites at effort low, only where the CLI has the flag',
    'claude_cli.co_co("--effort")' in rewrite_ask_src and 'sandbox.effort = "low"' in rewrite_ask_src,
)
check(
    'Codex links of the rewrite get a low effort',
    '_rewrite_low_effort_codex(engine)' in rewrite_ask_src,
)


class CodexCLI:  # must share the real engine's class name
    def __init__(self):
        self.model = 'gpt-5.5-codex'
        self.extra_config = ['model_reasoning_effort=high', 'other=1']


def lowered_config(effort_for):
    main._codex_effort = effort_for
    codex = CodexCLI()
    main._rewrite_low_effort_codex(codex)
    return codex.extra_config


real_effort = main._codex_effort
check(
    'Codex: its effort becomes low, other config kept',
    lowered_config(lambda model, level: 'low' if level == 'low' else '')
    == ['other=1', 'model_reasoning_effort=low'],
)
check(
    'Codex model without a low level: left at its own',
    lowered_config(lambda model, level: '') == ['model_reasoning_effort=high', 'other=1'],
)
main._codex_effort = real_effort
main._rewrite_low_effort_codex(object())  # another kind of engine: nothing happens, nothing raised
check('another engine is left alone', True)

if failures:
    print(f'\nFAIL - test_dictation_speed: {len(failures)}')
    raise SystemExit(1)
print('\nOK - test_dictation_speed: all pass')
