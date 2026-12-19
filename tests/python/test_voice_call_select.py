"""Which call path the mic button takes (voice_call.select_call_engine).

    python tests/run.py voice_call_select

Offline. Pinned from voice-call-spec part 3.1:
  - auto: ChatGPT Live when it works, then Live through an API key, then Basic;
  - a hand-picked path that cannot run drops to the next one and says why;
  - old keys: mode=live with an API provider means the user CHOSE Live API, and that is kept;
  - Basic uses Fast lane when a voice brain exists, otherwise Standard;
  - /voice/call returns the choice, and POST /settings can save call_engine;
  - /ws/voice-live builds the provider from the chosen path, not from the old live_provider key;
  - Automatic opens ChatGPT Live only when ChatGPT is MAIN or signed in on the Models page (so it
    is in the usage order); a Codex login that exists only on the machine keeps the earlier path,
    while a hand-picked ChatGPT Live still runs on it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import re
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-call-'))

import codex_realtime  # noqa: E402
import main  # noqa: E402
import plan_accounts  # noqa: E402
import voice_call  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


CHATGPT_SIGNED_IN = {'openai_oauth': {'refresh_token': 'r'}}
realtime_state = {'value': (True, '')}
codex_realtime.realtime_available = lambda cfg: realtime_state['value']


def set_realtime(ok, reason=''):
    realtime_state['value'] = (ok, reason)


def pick(model=None, **voice):
    return voice_call.select_call_engine({'model': model or {}, 'voice': voice})


def saved_setting(**voice):
    return voice_call.setting({'voice': voice})


# ---- setting() ----
check('no key at all means auto', voice_call.setting({}) == 'auto')
check('old mode=fast means auto', saved_setting(mode='fast') == 'auto')
check(
    'old mode=live with gemini means api (Live API was chosen)',
    saved_setting(mode='live', live_provider='gemini') == 'api',
)
check(
    'old mode=live with chatgpt means chatgpt',
    saved_setting(mode='live', live_provider='chatgpt') == 'chatgpt',
)
check(
    'the new key beats the old ones',
    saved_setting(call_engine='basic', mode='live', live_provider='gemini') == 'basic',
)

# ---- select_call_engine ----
choice = pick(CHATGPT_SIGNED_IN)
check(
    'auto with ChatGPT usable: chatgpt, voice_mode live',
    choice['engine'] == 'chatgpt'
    and choice['live_provider'] == 'chatgpt'
    and choice['voice_mode'] == 'live',
)
set_realtime(False, 'no_login')
choice = pick({'gemini_api_key': 'g'}, live_provider='chatgpt')
check(
    'auto, ChatGPT not connected, a Gemini key: api gemini',
    choice['engine'] == 'api'
    and choice['live_provider'] == 'gemini'
    and choice['voice_mode'] == 'live',
)
choice = pick(brain_provider='antigravity')
check(
    'auto with no Live at all: basic, Fast lane when there is a voice brain',
    choice['engine'] == 'basic'
    and choice['voice_mode'] == 'fast'
    and choice['live_provider'] == '',
)
choice = pick()
check(
    'basic without a voice brain is Standard',
    choice['engine'] == 'basic' and choice['voice_mode'] == 'standard',
)
check(
    'auto falling to basic explains that ChatGPT is not connected',
    choice['reason'] == 'auto_basic' and choice['detail'] == 'no_login',
)
choice = pick({'openai_api_key': 'k'}, call_engine='chatgpt')
check(
    'ChatGPT picked by hand but unusable: falls to api, reason chosen_unavailable',
    choice['engine'] == 'api'
    and choice['live_provider'] == 'openai'
    and choice['reason'] == 'chosen_unavailable',
)
set_realtime(True)
choice = pick(CHATGPT_SIGNED_IN, call_engine='basic', mode='fast', brain_provider='codex')
check(
    'Basic picked by hand stays basic even with ChatGPT ready',
    choice['engine'] == 'basic' and choice['reason'] == 'chosen' and choice['voice_mode'] == 'fast',
)
choice = pick({'gemini_api_key': 'g'}, mode='live', live_provider='gemini')
check(
    'the old Live Gemini key stays on Gemini even with ChatGPT ready',
    choice['engine'] == 'api' and choice['live_provider'] == 'gemini',
)

# ---- Automatic uses ChatGPT Live only when ChatGPT is one of the owner's brains ----
# Here Codex is logged in on the machine (`codex login`), but Naota itself has no ChatGPT login.
CLAUDE_ONLY = ['anthropic-cli']
choice = pick({'order': CLAUDE_ONLY})
check(
    'auto, Codex signed in on the machine only, ChatGPT not in the order -> previous path, connect hint',
    choice['engine'] == 'basic'
    and choice['reason'] == 'auto_basic'
    and choice['detail'] == 'no_login',
)
choice = pick({'order': CLAUDE_ONLY, 'gemini_api_key': 'g'})
check(
    'same with a Gemini key -> Live with the API key',
    choice['engine'] == 'api' and choice['live_provider'] == 'gemini',
)
choice = pick({'order': ['openai-oauth', 'anthropic-cli']})
check(
    'auto, ChatGPT is MAIN -> ChatGPT Live',
    choice['engine'] == 'chatgpt' and choice['reason'] == 'auto',
)
check(
    'settings without an order, ChatGPT is MAIN -> ChatGPT Live',
    pick({'main': {'provider': 'openai-oauth'}})['engine'] == 'chatgpt',
)
check(
    'settings without an order, Claude Code is MAIN, machine-only Codex -> not ChatGPT Live',
    pick()['engine'] == 'basic',
)
check(
    'auto, ChatGPT signed in on the Models page as a fallback card -> ChatGPT Live (spec 3.1)',
    pick(dict(CHATGPT_SIGNED_IN, order=['anthropic-cli', 'openai-oauth']))['engine'] == 'chatgpt',
)
check(
    'signed in on the Models page but not yet in the saved order (the page lists it last) -> ChatGPT Live',
    pick(dict(CHATGPT_SIGNED_IN, order=CLAUDE_ONLY))['engine'] == 'chatgpt',
)
choice = pick({'order': CLAUDE_ONLY}, call_engine='chatgpt')
check(
    "ChatGPT Live chosen by hand still runs on the machine's Codex sign-in",
    choice['engine'] == 'chatgpt' and choice['reason'] == 'chosen',
)
check(
    'old key mode=live + chatgpt counts as chosen by hand',
    pick({'order': CLAUDE_ONLY}, mode='live', live_provider='chatgpt')['engine'] == 'chatgpt',
)

# ---- routes ----
real_read = main.cfgmod.read_settings
real_write = main.cfgmod.write_settings
main.cfgmod.read_settings = lambda: {'model': CHATGPT_SIGNED_IN, 'voice': {}}
body = client.get('/voice/call').json()
check(
    '/voice/call returns engine and voice_mode',
    body.get('ok') and body['engine'] == 'chatgpt' and body['voice_mode'] == 'live',
)

saved = {'model': {}, 'voice': {}}
main.cfgmod.read_settings = lambda: saved
main.cfgmod.write_settings = lambda cfg: saved.update(cfg)


def post_voice_settings(values):
    client.post('/settings', data={'section': 'voice', 'data': json.dumps(values)})


try:
    post_voice_settings({'call_engine': 'basic'})
    check('POST /settings saves call_engine', saved['voice'].get('call_engine') == 'basic')
    post_voice_settings({'call_engine': 'lạ'})
    check('an unknown call_engine is ignored', saved['voice'].get('call_engine') == 'basic')
finally:
    main.cfgmod.write_settings = real_write
main.cfgmod.read_settings = real_read

# ---- /ws/voice-live builds its provider from the chosen path ----
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
# Take the whole handler, up to the next top-level definition.
start = main_src.index('async def voice_live_ws')
next_top = re.search(r'\n(?:@|async def |def )', main_src[start + 1 :]).start()
handler = main_src[start : start + next_top + 1]
check(
    '/ws/voice-live picks its provider via voice_call.live_settings',
    'voice_call.live_settings(' in handler,
)
GEMINI_KEY_CHATGPT_SAVED = {'model': {'gemini_api_key': 'g'}, 'voice': {'live_provider': 'chatgpt'}}
live_cfg = voice_call.live_settings(GEMINI_KEY_CHATGPT_SAVED)  # first with ChatGPT still usable
set_realtime(False, 'no_cli')
live_cfg = voice_call.live_settings(GEMINI_KEY_CHATGPT_SAVED)
check(
    'live_settings overwrites live_provider with the chosen path',
    live_cfg['voice']['live_provider'] == 'gemini',
)

# Extra ChatGPT accounts added on the Models page count as connected, even without main tokens.
real_has_extra = plan_accounts.has_extra


def has_extra_from_settings(model, provider):
    return provider == 'openai-oauth' and bool(((model or {}).get('accounts') or {}).get(provider))


plan_accounts.has_extra = has_extra_from_settings
try:
    check(
        'extra ChatGPT account on the Models page counts as in use',
        voice_call.chatgpt_in_use_order({'model': {'accounts': {'openai-oauth': [{'id': 'a2'}]}}}),
    )
    check(
        'no ChatGPT tokens and no extra account is not in use',
        not voice_call.chatgpt_in_use_order({'model': {}}),
    )
finally:
    plan_accounts.has_extra = real_has_extra

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - chọn đường gọi')
