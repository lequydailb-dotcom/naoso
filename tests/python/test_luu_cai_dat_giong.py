"""Voice settings must survive a page reload after saving (POST /settings, section=voice).

Run with `python tests/run.py luu_cai_dat_giong`.

Why this exists: the `voice` branch of POST /settings accepts keys from an explicit list. Voice
V2 brought seven new fields (mode, brain_provider, brain_model, stt_provider, live_provider,
live_model, live_voice) and nobody added them to that list. The server took the request,
answered {"ok": true}, the button said "Saved", and nothing was written: a reload wiped it all,
with no error and no log line. The comment on the `locale` branch had warned of exactly this.

Two guards:
  1. A real round trip through TestClient: POST, then read the settings back, field by field.
  2. A tripwire for later: every key console.js sends from the Voice settings card must be
     named in the voice branch of main.py, so a new field the server forgot fails here at once
     instead of being found by an owner.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import re
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-voicecfg-')

from fastapi.testclient import TestClient  # noqa: E402
import config  # noqa: E402
import main  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


# The default "testserver" host is refused with 403 by the DNS-rebinding guard (web_security),
# which would hide the real failure, so use an allowed host.
client = TestClient(main.app, base_url='http://127.0.0.1:7777')


def save_voice(fields: dict):
    return client.post('/settings', data={'section': 'voice', 'data': json.dumps(fields)})


def stored_voice() -> dict:
    return config.read_settings().get('voice') or {}


def voice_options():
    return client.get('/voice/options?brains=0').json()['voice']


V2_FIELDS = {
    'mode': 'fast',
    'brain_provider': 'antigravity',
    'brain_model': 'gemini-3.8-flash-low',
    'stt_provider': 'groq',
    'live_provider': 'openai',
    'live_model': 'gpt-realtime',
    'live_voice': 'cedar',
    'hotwords': 'Pancake, OpenRouter',
}

# These are pick lists, not free text: (field, value outside the list, check name, value kept)
REJECTED_VALUES = (
    ('mode', 'xxx', 'mode lạ không ghi đè mode đang dùng', 'fast'),
    ('stt_provider', 'sai', 'stt_provider lạ không ghi đè', 'groq'),
    ('live_provider', 'sai', 'live_provider lạ không ghi đè', 'openai'),
    (
        'brain_provider',
        'khong-co-nha-cung-cap-nay',
        'brain_provider lạ không ghi đè',
        'antigravity',
    ),
)


def round_trip_and_pick_lists():
    response = save_voice(V2_FIELDS)
    check(
        'POST /settings section=voice trả ok',
        response.status_code == 200 and response.json().get('ok') is True,
    )
    saved = stored_voice()
    for field, wanted in V2_FIELDS.items():
        check(f"lưu rồi đọc lại giữ được '{field}'", saved.get(field) == wanted)
    for field, bad_value, name, kept in REJECTED_VALUES:
        save_voice({field: bad_value})
        check(name, stored_voice().get(field) == kept)


def empty_values_clear_fields():
    # Back to standard mode with no voice brain: an empty string is a real value here.
    save_voice(
        {
            'mode': 'standard',
            'brain_provider': '',
            'brain_model': '',
            'live_model': '',
            'live_voice': '',
        }
    )
    saved = stored_voice()
    check('đổi về chế độ chuẩn được', saved.get('mode') == 'standard')
    check(
        "bỏ bộ não giọng được (rỗng là giá trị thật, không phải 'bỏ qua')",
        saved.get('brain_provider') == '' and saved.get('brain_model') == '',
    )
    check(
        'xoá tên model Live được', saved.get('live_model') == '' and saved.get('live_voice') == ''
    )
    save_voice({'hotwords': ' Zalo ;; pancake\nPancake, '})
    check(
        'từ hay nghe nhầm được chuẩn hoá khi lưu (bỏ trùng, ngăn phẩy)',
        stored_voice().get('hotwords') == 'Zalo, pancake',
    )
    save_voice({'hotwords': ''})
    check(
        'xoá hết từ hay nghe nhầm được (rỗng là giá trị thật)', stored_voice().get('hotwords') == ''
    )


def tts_card_leaves_v2_alone():
    # The read-aloud card and the V2 card both write section 'voice'.
    save_voice({'mode': 'fast', 'brain_provider': 'groq', 'brain_model': 'm1'})
    save_voice({'tts_provider': 'openai', 'openai_tts_voice': 'alloy'})
    saved = stored_voice()
    check(
        'lưu thẻ giọng đọc KHÔNG xoá cài đặt làn nhanh',
        saved.get('mode') == 'fast'
        and saved.get('brain_provider') == 'groq'
        and saved.get('brain_model') == 'm1',
    )
    check('thẻ giọng đọc vẫn lưu được phần của nó', saved.get('tts_provider') == 'openai')


def model_per_brain():
    save_voice({'brain_model_for': 'codex', 'brain_model': 'gpt-a'})
    save_voice({'brain_model_for': 'antigravity', 'brain_model': 'gemini-3.8-flash-high'})
    saved = stored_voice()
    check(
        'model lưu riêng theo từng bộ não',
        saved.get('brain_models') == {'codex': 'gpt-a', 'antigravity': 'gemini-3.8-flash-high'},
    )
    check('lưu model theo bộ não không đụng khoá chung cũ', saved.get('brain_model') == 'm1')
    only_antigravity = {'antigravity': 'gemini-3.8-flash-high'}
    save_voice({'brain_model_for': 'codex', 'brain_model': ''})
    check(
        'model rỗng là về mặc định của bộ não đó',
        stored_voice().get('brain_models') == only_antigravity,
    )
    save_voice({'brain_model_for': 'khong-co', 'brain_model': 'x'})
    check(
        'bộ não lạ không ghi model',
        stored_voice().get('brain_models') == only_antigravity
        and stored_voice().get('brain_model') == 'm1',
    )


def every_card_key_is_handled_by_the_server():
    # The Voice card saves each field on its own through luuGiong({...}); there is no single
    # Save-button payload any more. Collect the keys of every luuGiong call in console.js and
    # look for each one in the voice branch of main.py.
    console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8', errors='replace')
    card_keys = set()
    for call in re.finditer(r'luuGiong\(\{([^}]*)\}\)', console_js):
        card_keys.update(re.findall(r'(\w+):', call.group(1)))
    check(
        'đọc được các ô tự lưu của thẻ Giọng nói trong console.js: ' + ', '.join(sorted(card_keys)),
        len(card_keys) >= 7,
    )
    main_py = (SERVER / 'main.py').read_text(encoding='utf-8', errors='replace')
    voice_branch = main_py[
        main_py.index('def _save_voice_settings(') : main_py.index('def _refuse_password_settings(')
    ]
    unhandled = sorted(key for key in card_keys if f'"{key}"' not in voice_branch)
    check(
        'mọi ô trong thẻ cài đặt giọng nói đều được nhánh voice của main.py xử lý: '
        + (', '.join(unhandled) if unhandled else 'đủ'),
        not unhandled,
    )


def compact_card_fields():
    save_voice({'call_engine': 'basic', 'chatgpt_voice': 'maple', 'focus_mode': False})
    saved = stored_voice()
    check(
        'lưu rồi đọc lại call_engine, chatgpt_voice, focus_mode',
        saved.get('call_engine') == 'basic'
        and saved.get('chatgpt_voice') == 'maple'
        and saved.get('focus_mode') is False,
    )
    save_voice({'call_engine': 'xxx', 'chatgpt_voice': 'khong-co'})
    check(
        'đường gọi lạ và giọng lạ không ghi đè',
        stored_voice().get('call_engine') == 'basic'
        and stored_voice().get('chatgpt_voice') == 'maple',
    )


def live_over_api_key():
    check('TV filter is on before anything is saved', voice_options()['live_proactive'] is True)
    save_voice({'live_proactive': False, 'live_turn': 'slow'})
    saved = stored_voice()
    check(
        'live_proactive and live_turn round-trip',
        saved.get('live_proactive') is False and saved.get('live_turn') == 'slow',
    )
    save_voice({'live_turn': 'warp'})
    check('an unknown reply pace does not overwrite', stored_voice().get('live_turn') == 'slow')
    reported = voice_options()
    check(
        '/voice/options reports both live settings',
        reported['live_proactive'] is False and reported['live_turn'] == 'slow',
    )


round_trip_and_pick_lists()
empty_values_clear_fields()
tts_card_leaves_v2_alone()
model_per_brain()
every_card_key_is_handled_by_the_server()
compact_card_fields()
live_over_api_key()

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - luu_cai_dat_giong')
