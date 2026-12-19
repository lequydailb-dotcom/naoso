"""Which path a microphone press takes to reach Naota (voice-call-spec section 3.1).

Pressing the mic starts a call. Three paths exist, tried in this order when the owner leaves it on auto:

- ``chatgpt``: ChatGPT Live on the owner's ChatGPT plan (the Codex app-server, no key needed);
- ``api``: a Live provider paid by API key (Gemini Live, OpenAI Realtime, GPT-Live);
- ``basic``: browser speech recognition, the listening ear, the fast lane or main brain, and an Edge voice.

The setting ``voice.call_engine`` holds auto, chatgpt, api or basic (missing means auto). A path picked by hand
that cannot run falls through to the next one with a reason, the same way voice_ear.select_ear behaves. An older
setting ``voice.mode = live`` with an API provider means the owner already chose Live API, so that choice is kept:
auto must not quietly swap the voice and provider they are used to.
"""

from __future__ import annotations

import codex_realtime
import model_routing
import voice_brain

ENGINES = ('auto', 'chatgpt', 'api', 'basic')
API_PROVIDERS = ('gemini', 'openai', 'gpt-live')
PLAN = 'openai-oauth'

# settings key under "model" that holds each API provider's key
_KEY_FIELD_OF = {
    'gemini': 'gemini_api_key',
    'openai': 'openai_api_key',
    'gpt-live': 'openai_api_key',
}
_LIVE_PATHS = ('chatgpt', 'api')
_ANY_ACCOUNT = {'id': 'main', 'label': '', 'enabled': True}


def _section(cfg, name: str) -> dict:
    return (cfg or {}).get(name) or {}


def setting(cfg: dict) -> str:
    """The call path the owner asked for, reading the older ``voice.mode = live`` form too."""
    voice = _section(cfg, 'voice')
    picked = voice.get('call_engine')
    if picked in ENGINES:
        return picked
    if voice.get('mode') != 'live':
        return 'auto'
    legacy = str(voice.get('live_provider') or '')
    if legacy == 'chatgpt':
        return 'chatgpt'
    return 'api' if legacy in API_PROVIDERS else 'auto'


def _keyed_live_provider(cfg: dict) -> str:
    """First API Live provider that has a key, starting with the one the owner chose; '' when none has one."""
    model = _section(cfg, 'model')
    preferred = str(_section(cfg, 'voice').get('live_provider') or '')
    candidates = [name for name in API_PROVIDERS if name != preferred]
    if preferred in API_PROVIDERS:
        candidates.insert(0, preferred)
    for name in candidates:
        if str(model.get(_KEY_FIELD_OF[name]) or '').strip():
            return name
    return ''


def _basic_lane(cfg: dict) -> str:
    """'fast' when the basic path has a voice brain (picked earlier, or voice_brain.auto_brain found one on a
    plan); otherwise 'standard', which sends the words to the main brain."""
    if _section(cfg, 'voice').get('mode') == 'standard':
        return 'standard'
    has_brain = voice_brain.config_from_settings(cfg).get('provider')
    return 'fast' if has_brain else 'standard'


def chatgpt_account(cfg: dict):
    """The ChatGPT account a Live call would use now (a dict with 'id' and more), or None when every account on
    the ChatGPT card is resting after its quota ran out, switched off or signed out.

    Without this check a spent plan kept opening ChatGPT Live, which failed on the usage limit and stayed failed,
    instead of moving on to the next account or the next path. An account that runs dry in a call or a chat rests
    until its reset time (model_routing.mark_rest), and plan_accounts.pick skips it."""
    model = _section(cfg, 'model')
    try:
        import plan_accounts

        return plan_accounts.pick(model, PLAN)
    except Exception:  # noqa: BLE001 - picking an account must never block a call
        return dict(_ANY_ACCOUNT)


def chatgpt_in_use_order(cfg: dict) -> bool:
    """True when ChatGPT is among the owner's brains: it is the MAIN card, or it is signed in on the Models page,
    which places the card in the usage order (docs/dev/2026-10-model-routing-spec.md 2.1).

    A Codex login that only exists on this machine (``codex login`` or a leftover token file) used to make the
    automatic path answer small talk through ChatGPT although the owner never added it to the order; spec 3.1 wants
    ChatGPT connected on the Models page. The stored ``order`` list is not enough on its own, because an OAuth
    sign-in does not write it while the Models page still lists the card."""
    model = _section(cfg, 'model')
    if model_routing.main_provider(model) == PLAN:
        return True
    tokens = model.get('openai_oauth') or {}
    if tokens.get('access_token') or tokens.get('refresh_token'):
        return True
    # extra ChatGPT accounts added on the Models page are connected as well
    try:
        import plan_accounts

        return bool(plan_accounts.has_extra(model, PLAN))
    except Exception:  # noqa: BLE001 - choosing the path must never block a call
        return False


def _chatgpt_live_state(cfg: dict, choice: str):
    """(usable, why_not) for ChatGPT Live under the given choice."""
    usable, why_not = codex_realtime.realtime_available(cfg)
    if not usable:
        return usable, why_not
    if chatgpt_account(cfg) is None:
        # every ChatGPT account is out of quota until it resets
        return False, 'quota'
    if choice == 'auto' and not chatgpt_in_use_order(cfg):
        # On auto the old path stays unless ChatGPT is one of the owner's brains, which here means "not connected on
        # the Models page" (the settings card then keeps its hint to connect it there). A hand-picked ChatGPT Live
        # still runs on any working Codex login.
        return False, 'no_login'
    return usable, why_not


def _route_for(choice: str, chatgpt_ok: bool, keyed: str):
    """(engine, reason, live_provider) for the requested path and what is actually available."""
    if choice == 'basic':
        return 'basic', 'chosen', ''
    if choice == 'chatgpt':
        if chatgpt_ok:
            return 'chatgpt', 'chosen', 'chatgpt'
        return (
            ('api', 'chosen_unavailable', keyed) if keyed else ('basic', 'chosen_unavailable', '')
        )
    if choice == 'api':
        return ('api', 'chosen', keyed) if keyed else ('basic', 'chosen_unavailable', '')
    if chatgpt_ok:
        return 'chatgpt', 'auto', 'chatgpt'
    return ('api', 'auto_api', keyed) if keyed else ('basic', 'auto_basic', '')


def select_call_engine(cfg: dict) -> dict:
    """The chosen path as {"engine", "live_provider", "voice_mode", "basic_mode", "setting", "reason", "detail"}.

    ``voice_mode`` is what the browser runs: "live" for chatgpt and api, "fast" or "standard" for basic.
    ``reason`` is auto, auto_api, auto_basic, chosen or chosen_unavailable. ``detail`` says why ChatGPT Live is not
    usable (no_cli, no_login, old_cli, quota, locked) whenever that pushed the call onto another path.
    """
    choice = setting(cfg)
    chatgpt_ok, why_not = _chatgpt_live_state(cfg, choice)
    engine, reason, provider = _route_for(choice, chatgpt_ok, _keyed_live_provider(cfg))
    # the basic lane is also the fallback the browser switches to when Live fails mid-call
    lane = _basic_lane(cfg)
    return {
        'engine': engine,
        'live_provider': provider,
        'voice_mode': 'live' if engine in _LIVE_PATHS else lane,
        'basic_mode': lane,
        'setting': choice,
        'reason': reason,
        'detail': '' if chatgpt_ok else why_not,
    }


def live_settings(cfg: dict) -> dict:
    """Settings for /ws/voice-live with live_provider taken from the chosen path, not from the older key."""
    provider = select_call_engine(cfg)['live_provider']
    if not provider:
        return cfg
    patched = dict(cfg or {})
    patched['voice'] = {**_section(cfg, 'voice'), 'live_provider': provider}
    return patched
