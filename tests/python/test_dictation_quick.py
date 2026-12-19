"""Pressing stop returns the text immediately when a speech model already heard it.

    python tests/run.py dictation_quick

The rewrite step was slow, while ChatGPT and Claude transcribe with their own model and
finish the moment you stop. Offline: every model below is a fake. Locked in:
  - `quick` (an ear model produced the text) never starts the main brain's subscription CLI;
  - when no model can answer within a second, `quick` returns the rule-based text at once;
  - a main brain on an API key still polishes under `quick`, and so does the quick API key;
  - without `quick` (the browser's own recognition) the CLI remains the final fallback;
  - POST /stt/fix forwards `quick`;
  - a Gemini key acts as an ear for the dashboard mic: after the others in general, first
    when the main brain is Gemini, transcribed through gemini_nghe.
"""

import _paths  # noqa: F401
import asyncio
import contextlib
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-dictation-quick-'))

import main  # noqa: E402
import stt  # noqa: E402
import transcript_fix  # noqa: E402
import voice_ear  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
_fails = []

CLI = {'model': {'main': {'provider': 'anthropic-cli'}}}
CLI_GROQ = {'model': {'main': {'provider': 'anthropic-cli'}, 'groq_api_key': 'gsk'}}
API = {'model': {'main': {'provider': 'openrouter', 'model': 'x'}, 'openrouter_key': 'or'}}
HEARD = 'anh kiểm tra giúp em cái phần chép lời trên điện thoại nhé'
GEM = {'gemini_api_key': 'AIza'}
GPT = {'openai_oauth': {'access_token': 'tok'}}

asked_models = []


def check(name, cond, extra='') -> None:
    detail = f'  ({extra})' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        _fails.append(name)


@contextlib.contextmanager
def swapped(owner, attribute, replacement):
    original = getattr(owner, attribute)
    setattr(owner, attribute, replacement)
    try:
        yield
    finally:
        setattr(owner, attribute, original)


async def fake_main_brain(prompt):
    asked_models.append('main')
    return 'Anh kiểm tra giúp em cái phần chép lời trên điện thoại nhé.'


async def fake_quick_api(pick, prompt, sentence):
    asked_models.append(pick[0])
    return 'Anh kiểm tra giúp em cái phần chép lời trên điện thoại nhé!'


def rewrite(settings, quick):
    transcript_fix._rewrite_cache.clear()
    asked_models.clear()
    return asyncio.run(
        transcript_fix.rewrite_transcript(settings, HEARD, ['ngữ cảnh'], quick=quick)
    )


def voice_settings(*model_parts):
    merged = {}
    for part in model_parts:
        merged.update(part)
    return {'model': merged, 'voice': {}}


def check_try_order():
    tries = transcript_fix.rewrite_tries
    check('quick, CLI main brain, no key: nothing to ask', tries(CLI, quick=True) == [])
    check('quick, CLI main brain, Groq key: only Groq', tries(CLI_GROQ, quick=True) == ['groq'])
    check(
        'quick, main brain on an API key: the main brain still polishes',
        tries(API, quick=True)[0] == 'main',
    )
    check(
        'not quick, CLI main brain, Groq key: Groq, then the CLI as before',
        tries(CLI_GROQ) == ['groq', 'main'],
    )
    check('not quick, CLI main brain, no key: the CLI', tries(CLI) == ['main'])


def check_what_actually_runs():
    outcome = rewrite(CLI, quick=True)
    check('quick with only a CLI: the CLI is never started', asked_models == [], asked_models)
    check(
        '... and the words come back as heard, by the rules',
        outcome['source'] == 'rules'
        and not outcome['ai']
        and outcome['text'].startswith('anh kiểm tra'),
        outcome,
    )
    outcome = rewrite(CLI_GROQ, quick=True)
    check(
        'quick with a Groq key: Groq polishes, the CLI is not asked',
        asked_models == ['groq'] and outcome['source'] == 'groq',
        asked_models,
    )
    outcome = rewrite(CLI, quick=False)
    check(
        "the browser's own words: the CLI rewrites them, as before",
        asked_models == ['main'] and outcome['source'] == 'main',
        asked_models,
    )


def check_endpoint_forwards_quick():
    received = {}

    async def spy_rewrite(cfg, text, ctx, quick=False):
        received['quick'] = quick
        return {'text': text, 'source': 'rules', 'ai': False}

    with swapped(transcript_fix, 'rewrite_transcript', spy_rewrite):
        client.post(
            '/stt/fix', json={'text': 'xin chào', 'final': True, 'quick': True, 'context': []}
        )
        check('/stt/fix: quick true reaches the rewrite', received.get('quick') is True, received)
        client.post('/stt/fix', json={'text': 'xin chào', 'final': True, 'context': []})
        check(
            '/stt/fix: a page from before (no quick) gets the full rewrite',
            received.get('quick') is False,
            received,
        )


def check_gemini_ear():
    check(
        'a Gemini key is an ear of the dashboard mic',
        voice_ear.availability(voice_settings(GEM)).get('gemini') is True,
    )
    picked = voice_ear.select_ear(voice_settings(GEM), 'anthropic-cli')
    check(
        'only a Gemini key: the Gemini ear, upload kind',
        picked['provider'] == 'gemini' and picked['kind'] == 'upload',
        picked,
    )
    picked = voice_ear.select_ear(voice_settings(GEM, GPT), 'anthropic-cli')
    check(
        'Gemini comes after the ChatGPT plan',
        picked['provider'] == 'chatgpt' and picked['fallbacks'] == ['gemini'],
        picked,
    )
    picked = voice_ear.select_ear(voice_settings(GEM, GPT), 'gemini')
    check(
        'a Gemini main brain hears with its own model first',
        picked['provider'] == 'gemini' and picked['reason'] == voice_ear.REASON_SAME_VENDOR,
        picked,
    )
    check("'gemini' is not a settings choice: auto picks it", 'gemini' not in voice_ear.CHOICES)


def check_gemini_upload():
    request = {}

    async def fake_gemini(data, ten_file, api_key, model='', ngon_ngu=None, hotwords=''):
        request.update(key=api_key, lang=ngon_ngu, hotwords=hotwords)
        return {'ok': True, 'text': 'mở trang Models giúp anh', 'model': 'gemini'}

    with swapped(stt, 'gemini_nghe', fake_gemini):
        heard = asyncio.run(
            voice_ear.transcribe_upload(
                voice_settings(GEM), b'x' * 3000, 'voice.webm', 'auto', '', provider='gemini'
            )
        )
    check(
        'the Gemini ear hears the upload with the Gemini key',
        heard.get('ok')
        and request.get('key') == 'AIza'
        and heard.get('text') == 'mở trang Models giúp anh',
        (heard, request),
    )
    check(
        '... with the vocabulary hint, the language left to the model',
        request.get('lang') == '' and 'Naota' in (request.get('hotwords') or ''),
        request,
    )


with (
    swapped(transcript_fix, '_ASK', fake_main_brain),
    swapped(transcript_fix, '_ask_quick_api', fake_quick_api),
):
    check_try_order()
    check_what_actually_runs()
    check_endpoint_forwards_quick()
check_gemini_ear()
check_gemini_upload()

if _fails:
    print(f'\nFAIL - test_dictation_quick: {len(_fails)}')
    raise SystemExit(1)
print('\nOK - test_dictation_quick: all pass')
