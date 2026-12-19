"""The voice brain picks ITSELF, and the Voice card is trimmed down (voice-call-spec part 5).

    python tests/run.py voice_brain_auto

Offline, and no real binaries are probed: plan_brain_available is swapped for a stub. Pinned:
  - Fast lane with no voice brain chosen takes the first brain the plan has ready, in the order
    antigravity, codex, claude, grok; with none ready it falls back to the main brain as before;
  - a brain chosen in an older version still wins; Standard mode never auto-picks;
  - the old mode=live key counts as Fast lane (Live is now its own call path);
  - the mic button's Basic path is fast when an auto brain exists;
  - the probe result is cached for 60 seconds (the function runs on every utterance);
  - GET /voice/options?brains=0 skips `agy models` and returns the call path, the TTS voice and
    the voice brain.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-brain-auto-'))

import codex_realtime  # noqa: E402
import main  # noqa: E402
import voice_brain as vb  # noqa: E402
import voice_call  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


ready_brains = set()
probed = []


def stub_plan_brain_available(provider_id, cfg):
    probed.append(provider_id)
    return provider_id in ready_brains


vb.plan_brain_available = stub_plan_brain_available


def only_ready(*provider_ids):
    """Mark exactly these brains as ready and forget the 60-second cache."""
    ready_brains.clear()
    ready_brains.update(provider_ids)
    vb._AUTO_CACHE.update(at=0.0, key=None, value='')


def voice_settings(**voice):
    return vb.config_from_settings({'voice': voice})


@contextlib.contextmanager
def patched_server(settings, models_stub):
    """Serve `settings` from read_settings and `models_stub` as `agy models` while inside."""
    saved_settings = main.cfgmod.read_settings
    saved_models = main.antigravity_cli.list_models
    main.cfgmod.read_settings = lambda: settings
    main.antigravity_cli.list_models = models_stub
    try:
        yield
    finally:
        main.antigravity_cli.list_models = saved_models
        main.cfgmod.read_settings = saved_settings


def get_json(url):
    return client.get(url).json()


# ---- auto_brain follows the plan order ----
only_ready('claude', 'grok')
check('plan order: claude comes before grok', vb.auto_brain({}) == 'claude')
only_ready('grok', 'codex', 'antigravity')
check('plan order: antigravity is first', vb.auto_brain({}) == 'antigravity')
only_ready()
check('nothing ready: empty, meaning the main brain', vb.auto_brain({}) == '')

# ---- the 60-second cache ----
only_ready('codex')
vb.auto_brain({})
probed.clear()
ready_brains.clear()
check('inside 60 seconds nothing is probed again', vb.auto_brain({}) == 'codex' and probed == [])
vb.auto_brain({'model': {'openai_oauth': {'access_token': 'a'}}})
check('connecting or dropping ChatGPT forces a new probe', probed != [])

# ---- config_from_settings ----
only_ready('codex')
cfg = voice_settings(mode='fast', brain_provider='')
check(
    'Fast lane without a chosen brain picks one',
    cfg['mode'] == 'fast' and cfg['provider'] == 'codex',
)
cfg = voice_settings(mode='fast', brain_provider='grok')
check('a brain saved by an older version still wins', cfg['provider'] == 'grok')
cfg = voice_settings(mode='standard')
check('Standard mode picks nothing', cfg['mode'] == 'standard' and cfg['provider'] == '')
cfg = voice_settings(mode='live', live_provider='gemini')
check('old mode=live is treated as Fast lane', cfg['mode'] == 'fast' and cfg['provider'] == 'codex')
only_ready()
cfg = voice_settings(mode='fast')
check(
    'nothing ready: Fast lane is skipped for the main brain',
    cfg['provider'] == '' and main._bao_lan_nhanh_bo_qua(cfg) is True,
)

# ---- the mic button's Basic path ----
codex_realtime.realtime_available = lambda cfg: (False, 'no_cli')
fast_call = {'model': {}, 'voice': {'mode': 'fast'}}
only_ready('antigravity')
engine = voice_call.select_call_engine(fast_call)
check(
    'Basic with an auto brain runs fast',
    engine['engine'] == 'basic'
    and engine['voice_mode'] == 'fast'
    and engine['basic_mode'] == 'fast',
)
only_ready()
engine = voice_call.select_call_engine(fast_call)
check('Basic with no brain ready runs standard', engine['voice_mode'] == 'standard')
engine = voice_call.select_call_engine(
    {'model': {}, 'voice': {'mode': 'standard', 'brain_provider': 'codex'}}
)
check('a saved Standard mode stays Standard', engine['voice_mode'] == 'standard')

# ---- /voice/options?brains=0 ----
only_ready('claude')
OPTIONS_SETTINGS = {
    'model': {'openai_api_key': 'k'},
    'voice': {
        'mode': 'fast',
        'tts_provider': 'openai',
        'openai_tts_voice': 'nova',
        'elevenlabs_key': '',
        'call_engine': 'basic',
    },
}
EXPECTED_TTS = {
    'provider': 'openai',
    'edge_voice': '',
    'openai_voice': 'nova',
    'openai_key_set': True,
    'elevenlabs_voice': '',
    'elevenlabs_model': '',
    'elevenlabs_key_set': False,
}
agy_calls = []
with patched_server(OPTIONS_SETTINGS, lambda: agy_calls.append(1) or []):
    body = get_json('/voice/options?brains=0')
    check('brains=0: agy models is not run', agy_calls == [])
    check('brains=0: no voice brain list', body.get('brain_providers') == [])
    call = body.get('call') or {}
    check(
        'the current call path is returned',
        call.get('engine') == 'basic' and body['call'].get('setting') == 'basic',
    )
    tts = body.get('tts') or {}
    tts_fields = {key: value for key, value in tts.items() if key != 'elevenlabs_models'}
    first_eleven = (body['tts'].get('elevenlabs_models') or [{}])[0]
    check(
        'the Basic path TTS voice is returned',
        tts_fields == EXPECTED_TTS and first_eleven.get('id') == 'eleven_flash_v2_5',
    )
    auto = body.get('voice_brain') or {}
    check(
        'the auto voice brain comes with its label',
        auto.get('id') == 'claude' and 'Claude' in body['voice_brain'].get('label', ''),
    )
    check(
        'ChatGPT Live voices and Live providers are still returned',
        body.get('chatgpt_voice') and body.get('live_providers'),
    )
    # The "quick reply brain" box under Advanced; it needs no `agy models`.
    availability = {item['id']: item['available'] for item in body.get('brain_choices') or []}
    check(
        'brain_choices: every brain, no empty main-brain row',
        '' not in availability and set(availability) == {key for key in vb.BRAIN_PROVIDERS if key},
    )
    check(
        'brain_choices: plans use plan_brain_available, APIs a saved key',
        availability.get('claude') is True
        and availability.get('codex') is False
        and availability.get('openai') is True
        and availability.get('groq') is False,
    )
    check('brain_auto: the brain the machine picked', body.get('brain_auto') == 'claude')
    claude_choice = next(item for item in body['brain_choices'] if item['id'] == 'claude')
    check(
        "brain_choices: carries the vendor's default model",
        claude_choice['default_model'] == 'haiku',
    )
    check(
        'voice.brain_models: empty until a model is chosen', body['voice'].get('brain_models') == {}
    )
    body = get_json('/voice/options')
    check(
        'by default the brain list is still there (old clients)',
        len(body.get('brain_providers') or []) > 0 and agy_calls == [1],
    )

# ---- brain_available ----
only_ready('grok')
check('brain_available: a ready plan', vb.brain_available('grok', {}) is True)
check('brain_available: a plan not ready', vb.brain_available('codex', {}) is False)
check(
    'brain_available: an API with a key',
    vb.brain_available('gemini', {'model': {'gemini_api_key': 'k'}}) is True,
)
check(
    'brain_available: an empty or unknown id is no',
    vb.brain_available('', {}) is False and vb.brain_available('xyz', {}) is False,
)

# ---- GET /voice/brain-models ----
MODELS_SETTINGS = {
    'model': {'catalog': {'openai-oauth': [{'id': 'gpt-a', 'label': 'GPT A'}, 'gpt-b']}},
    'voice': {'brain_models': {'codex': 'gpt-b'}},
}
AGY_MODELS = [{'id': 'gemini-3.8-flash-high', 'label': 'Gemini 3.8 Flash (High)'}]
agy_model_calls = []
with patched_server(MODELS_SETTINGS, lambda: agy_model_calls.append(1) or AGY_MODELS):
    body = get_json('/voice/brain-models?provider=codex')
    check(
        'brain-models codex: list from the ChatGPT plan catalog plus the chosen model',
        body.get('ok')
        and body['models'] == [{'id': 'gpt-a', 'label': 'GPT A'}, {'id': 'gpt-b', 'label': 'gpt-b'}]
        and body['current'] == 'gpt-b'
        and agy_model_calls == [],
    )
    body = get_json('/voice/brain-models?provider=antigravity')
    check(
        'brain-models antigravity: asks agy models, only for this brain',
        body['models'][0]['id'] == 'gemini-3.8-flash-high'
        and agy_model_calls == [1]
        and body['current'] == '',
    )
    body = get_json('/voice/brain-models?provider=groq')
    check(
        'brain-models API: no list yet, but a default model',
        body['models'] == [] and body['default_model'],
    )
    check(
        'brain-models with an unknown brain: an error',
        get_json('/voice/brain-models?provider=xyz').get('ok') is False,
    )

# ---- a model per brain ----
check(
    'brain_model_for: the matching brain',
    vb.brain_model_for({'brain_models': {'codex': 'gpt-a'}}, 'codex') == 'gpt-a',
)
check(
    'brain_model_for: another brain and the old key do not leak over',
    vb.brain_model_for({'brain_model': 'gpt-a', 'brain_models': {'codex': 'gpt-a'}}, 'antigravity')
    == '',
)
only_ready('antigravity')
cfg = voice_settings(
    mode='fast',
    brain_model='gpt-6-luna',
    brain_models={'antigravity': 'gemini-3.8-flash-low'},
)
check(
    'Auto: the model chosen for the brain the machine picked is used',
    cfg['provider'] == 'antigravity' and cfg['model'] == 'gemini-3.8-flash-low',
)

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - bộ não giọng tự chọn')
