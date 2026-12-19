"""ElevenLabs as one of Naota's voices: read-aloud, the Basic call path and voice notes.

The provider had been on the settings page from the start, yet three things kept it unusable:

- The default model `eleven_multilingual_v2` cannot speak Vietnamese (its 29 languages skip it;
  Flash v2.5 adds hu, no and vi, and Eleven v3 covers 70+), so Vietnamese answers came out with a
  foreign accent. Flash v2.5 is the default now, and a stored v2 (written by older versions with
  nobody choosing it) is treated as Flash v2.5 whenever the text is Vietnamese.
- The voice could only be pasted as a raw Voice ID. `list_voices` reads the account's own voices
  (premade, cloned, designed) so the settings page can list them by name.
- Voice notes (`naota_voice_note`) always went through Edge. They use ElevenLabs now when it is
  the chosen voice, and fall back to Edge when ElevenLabs fails (quota, revoked key), so no note
  is ever lost.

Sources: https://elevenlabs.io/docs/overview/models (languages per model) and the API reference
for `POST /v1/text-to-speech/{voice_id}` and `GET /v1/voices`."""

import re
from contextlib import suppress

API = 'https://api.elevenlabs.io'
# Rachel: premade, so every account has her.
DEFAULT_VOICE = '21m00Tcm4TlvDq8ikWAM'
DEFAULT_MODEL = 'eleven_flash_v2_5'

# Model id -> can it speak Vietnamese. The settings page lists them in this order.
MODELS: dict[str, bool] = {
    'eleven_flash_v2_5': True,  # quick (~75 ms), 32 languages with Vietnamese, half the credits
    'eleven_v3': True,  # the most expressive, 70+ languages, slower
    'eleven_turbo_v2_5': True,  # the older quick model, the same 32 languages
    'eleven_multilingual_v2': False,  # 29 languages, Vietnamese not among them
}

_VIETNAMESE_RE = re.compile('[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]', re.IGNORECASE)
_OUTPUT_FORMAT = 'mp3_44100_128'
_SPEAK_TIMEOUT_S = 60
_LIST_TIMEOUT_S = 20


def effective_model(model: str | None, text: str | None) -> str:
    """The model really sent: unknown or blank means the default, and so does a model without
    Vietnamese when the text is Vietnamese."""
    picked = str(model or '').strip()
    speaks_vietnamese = MODELS.get(picked)
    unknown = speaks_vietnamese is None
    wrong_language = speaks_vietnamese is False and bool(_VIETNAMESE_RE.search(text or ''))
    return DEFAULT_MODEL if unknown or wrong_language else picked


def _voice_section(cfg) -> dict:
    return (cfg or {}).get('voice') or {}


def _clean(section: dict, field: str) -> str:
    return str(section.get(field) or '').strip()


def settings(cfg: dict | None) -> dict:
    section = _voice_section(cfg)
    return {
        'key': _clean(section, 'elevenlabs_key'),
        'voice': _clean(section, 'elevenlabs_voice') or DEFAULT_VOICE,
        'model': _clean(section, 'elevenlabs_model'),
    }


def chosen(cfg: dict | None) -> bool:
    """True when ElevenLabs is the selected voice and a key is stored for it."""
    provider = str(_voice_section(cfg).get('tts_provider') or '').lower()
    return provider == 'elevenlabs' and settings(cfg)['key'] != ''


async def synth(text: str, cfg: dict) -> bytes:
    import httpx

    account = settings(cfg)
    if not account['key']:
        raise RuntimeError('no ElevenLabs API key')
    body = {'text': text, 'model_id': effective_model(account['model'], text)}
    endpoint = f'{API}/v1/text-to-speech/{account["voice"]}'
    headers = {'xi-api-key': account['key'], 'accept': 'audio/mpeg'}
    async with httpx.AsyncClient(timeout=_SPEAK_TIMEOUT_S) as client:
        reply = await client.post(
            endpoint, headers=headers, json=body, params={'output_format': _OUTPUT_FORMAT}
        )
        reply.raise_for_status()
        return reply.content


def _text_of(mapping: dict, field: str) -> str:
    return str(mapping.get(field) or '')


def _voice_row(voice: dict) -> dict:
    labels = voice.get('labels') or {}
    return {
        'id': _text_of(voice, 'voice_id'),
        'name': _text_of(voice, 'name'),
        'category': _text_of(voice, 'category'),
        'gender': _text_of(labels, 'gender'),
        'accent': _text_of(labels, 'accent'),
    }


def sort_voices(voices: list | None) -> list:
    """The account's own voices (cloned, designed, professional) come first, premade after, each
    group by name."""
    usable = (voice for voice in voices or [] if isinstance(voice, dict) and voice.get('voice_id'))
    rows = [_voice_row(voice) for voice in usable]
    rows.sort(key=lambda row: (row['category'] == 'premade', row['name'].lower()))
    return rows


def _failed(reason: str) -> dict:
    return {'ok': False, 'reason': reason}


async def list_voices(key: str | None) -> dict:
    """{ok, voices}, or {ok: False, reason} with reason "no_key", "bad_key" or "network"."""
    import httpx

    if not key:
        return _failed('no_key')
    try:
        async with httpx.AsyncClient(timeout=_LIST_TIMEOUT_S) as client:
            reply = await client.get(f'{API}/v1/voices', headers={'xi-api-key': key})
    except httpx.HTTPError:
        return _failed('network')
    status = reply.status_code
    if status in (401, 403):
        return _failed('bad_key')
    if status >= 400:
        return _failed('network')
    # A body that is not JSON counts as a network failure, like a 5xx.
    with suppress(ValueError):
        listing = reply.json() or {}
        return {'ok': True, 'voices': sort_voices(listing.get('voices') or [])}
    return _failed('network')
