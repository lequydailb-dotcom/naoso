"""transcript_fix and its route POST /stt/fix: the live speech bubble is cleaned by fixed rules
first and then, when one is available, by a model.

    python tests/run.py transcript_fix

Offline: `transcript_fix._ask_model` is swapped for small fakes. What must hold:
- the rules always run (Nauta OS becomes NAOTA, Groq stays Groq);
- a Groq key takes priority; without one, the background model is used only if it is an API
  provider whose key is set;
- a model answer that rewrites the sentence, or a model that errors, falls back to the rules;
- since 2026-11-12, a model answer that turns English into Vietnamese is refused as well;
- the route never answers with an error.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-fix-'))

import main  # noqa: E402
import transcript_fix  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
failed_labels = []

NO_KEYS = {'model': {}}
GROQ_ONLY = {'model': {'groq_api_key': 'gk'}}


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def run_fix(settings, text):
    return asyncio.run(transcript_fix.fix_transcript(settings, text))


def by_rules(text):
    return {'text': text, 'source': 'rules', 'ai': False}


def use_model(fake):
    transcript_fix._ask_model = fake


# Which model, if any, gets the second pass.
expect('no key at all: rules only', transcript_fix.pick_model(NO_KEYS) is None)
both_keys = {
    'model': {'groq_api_key': 'gk', 'openai_api_key': 'ok', 'auxiliary': {'provider': 'openai'}}
}
choice = transcript_fix.pick_model(both_keys)
expect(
    'a Groq key wins over the background model',
    choice and choice[0] == 'groq' and choice[1] == 'gk',
)
background_api = {
    'model': {'openai_api_key': 'ok', 'auxiliary': {'provider': 'openai', 'model': 'gpt-x'}}
}
choice = transcript_fix.pick_model(background_api)
expect(
    'no Groq: the background model when it is an API with a key',
    choice and choice[0] == 'openai' and choice[2] == 'gpt-x',
)


def background_only(provider):
    return transcript_fix.pick_model({'model': {'auxiliary': {'provider': provider}}})


expect('background model without its key: rules only', background_only('openai') is None)
expect('background model is Claude Code: rules only', background_only('anthropic-cli') is None)

# The rules on their own.
expect(
    'rules: Nauta OS -> NAOTA',
    run_fix(NO_KEYS, 'tôi hỏi Nauta OS nhé') == by_rules('tôi hỏi NAOTA nhé'),
)
expect(
    'rules: Groq is kept, not turned into Grok',
    run_fix(NO_KEYS, 'tôi dùng Groq')['text'] == 'tôi dùng Groq',
)
expect('empty text stays empty', run_fix(NO_KEYS, '  ')['text'] == '')

# The model pass, with fakes standing in for the provider.
model_calls = []


async def fixes_one_word(pick, sentence, terms):
    model_calls.append((pick[0], sentence, 'Naota' in terms))
    return sentence.replace('Clod', 'Claude')


async def adds_a_paragraph(pick, sentence, terms):
    return sentence + ' và đây là một đoạn giải thích dài model tự thêm vào'


async def translates_to_vietnamese(pick, sentence, terms):
    return 'Tôi không biết vì sao vấn đề này tồn tại'


async def provider_down(pick, sentence, terms):
    raise RuntimeError('down')


use_model(fixes_one_word)
fixed = run_fix(GROQ_ONLY, 'mở Clod giúp Nauta OS')
expect(
    "model: gets the rules' output and the AI terms",
    model_calls and model_calls[-1] == ('groq', 'mở Clod giúp NAOTA', True),
)
expect(
    'model: its fix is returned',
    fixed == {'text': 'mở Claude giúp NAOTA', 'source': 'groq', 'ai': True},
)
calls_so_far = len(model_calls)
run_fix(GROQ_ONLY, 'mở Clod giúp Nauta OS')
expect('model: the same sentence is answered from the cache', len(model_calls) == calls_so_far)

use_model(adds_a_paragraph)
expect(
    'model rewrites the sentence: rules kept',
    run_fix(GROQ_ONLY, 'báo cáo hôm nay') == by_rules('báo cáo hôm nay'),
)

use_model(translates_to_vietnamese)
english = "i don't know why this problem exists"
expect(
    'model translates English into Vietnamese: rules kept',
    run_fix(GROQ_ONLY, english) == by_rules(english),
)
expect('the system prompt says to keep the language', 'không dịch' in transcript_fix.SYSTEM_PROMPT)

use_model(provider_down)
expect('model fails: rules kept, no error', run_fix(GROQ_ONLY, 'Nauta ơi') == by_rules('Naota ơi'))
expect(
    'is_safe_fix: a one-word fix is fine',
    transcript_fix.is_safe_fix('mở Grox giúp tôi', 'mở Grok giúp tôi'),
)
expect('is_safe_fix: empty is refused', not transcript_fix.is_safe_fix('a b', ''))

# The HTTP route.
main.cfgmod.read_settings = lambda: {'model': {}}
response = client.post('/stt/fix', json={'text': 'Nauta OS ơi'})
expected_body = {'ok': True, 'text': 'NAOTA ơi', 'source': 'rules', 'ai': False}
expect(
    '/stt/fix: 200 with the fixed text',
    response.status_code == 200 and response.json() == expected_body,
)
response = client.post(
    '/stt/fix', content=b'not json', headers={'Content-Type': 'application/json'}
)
expect(
    '/stt/fix: broken body -> ok=false, no error',
    response.status_code == 200 and response.json()['ok'] is False,
)

if failed_labels:
    print(f'\nFAIL: {len(failed_labels)} {failed_labels}')
    raise SystemExit(1)
print('\nOK - transcript_fix')
