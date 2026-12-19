"""Choosing the speech-to-text "ear" (voice_ear.select_ear) and everything wired to it.

    python tests/run.py voice_ear_select

No network. Pinned:
  - auto picks the ear from the main brain's vendor, else the best-ranked ear that is usable,
    else none at all (the browser's own transcript, as before);
  - the old stt_provider key: "groq" still counts as a manual choice, "browser" is ignored
    (the Save button always sends it);
  - off means no ear runs, even with a key present;
  - /voice/ear reports the choice, /stt does not call an ear that is off, POST /settings can
    store the ear key;
  - the hint words include the MCP connection names, but the fuzzy fixer nghe_sua.sua does NOT
    get them.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ear-'))

import main  # noqa: E402
import nghe_sua  # noqa: E402
import stt  # noqa: E402
import voice_ear  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


GROQ_KEY = {'groq_api_key': 'gsk_test'}
OPENAI_KEY = {'openai_api_key': 'sk-test'}


def settings_with(model=None, **voice):
    return {'model': dict(model or {}), 'voice': voice}


def using_settings(settings):
    return patch.object(main.cfgmod, 'read_settings', lambda: settings)


def send_audio(lang):
    return client.post(
        '/stt', files={'file': ('v.webm', b'OggS-fake', 'audio/webm')}, data={'lang': lang}
    )


# setting(): new key, legacy key, default.
SETTING_CASES = [
    ('thiếu cả hai khoá -> auto', {}, 'auto'),
    (
        'stt_provider=browser (mặc định lưu kèm) bị bỏ qua -> auto',
        {'voice': {'stt_provider': 'browser'}},
        'auto',
    ),
    (
        'stt_provider=groq người dùng đã lưu -> coi là đã chọn groq',
        {'voice': {'stt_provider': 'groq'}},
        'groq',
    ),
    ('khoá ear mới thắng khoá cũ', {'voice': {'ear': 'off', 'stt_provider': 'groq'}}, 'off'),
    ('giá trị ear lạ không làm hỏng: về auto', {'voice': {'ear': 'whisper9'}}, 'auto'),
]
for label, settings, expected in SETTING_CASES:
    check(label, voice_ear.setting(settings) == expected)

# select_ear().
choice = voice_ear.select_ear(settings_with())
check(
    'auto, không key nào -> không tai, lý do none',
    choice['provider'] == '' and choice['reason'] == voice_ear.REASON_NONE,
)
choice = voice_ear.select_ear(settings_with(GROQ_KEY), 'anthropic-cli')
check(
    'auto, bộ não Claude, có key Groq -> tai Groq (tốt nhất đang có)',
    choice['provider'] == 'groq'
    and choice['kind'] == 'upload'
    and choice['reason'] == voice_ear.REASON_BEST,
)
choice = voice_ear.select_ear(settings_with(GROQ_KEY), 'groq')
check(
    'auto, bộ não Groq -> tai cùng hãng',
    choice['provider'] == 'groq' and choice['reason'] == voice_ear.REASON_SAME_VENDOR,
)
choice = voice_ear.select_ear(settings_with(GROQ_KEY, ear='off'))
check(
    'off thắng cả khi có key', choice['provider'] == '' and choice['reason'] == voice_ear.REASON_OFF
)
choice = voice_ear.select_ear(settings_with(ear='groq'))
check(
    'chọn tay groq mà thiếu key -> không tai, lý do chosen_unavailable',
    choice['provider'] == '' and choice['reason'] == voice_ear.REASON_CHOSEN_UNAVAILABLE,
)
choice = voice_ear.select_ear(settings_with(GROQ_KEY, ear='groq'))
check(
    'chọn tay groq có key -> groq, lý do chosen',
    choice['provider'] == 'groq' and choice['reason'] == voice_ear.REASON_CHOSEN,
)

# vocab(): MCP names go into the hint words, not into the fuzzy fixer.
with patch.object(voice_ear, '_mcp_labels', lambda: ['Pancake POS', 'Gmail', 'naota']):
    hint_words = voice_ear.vocab({'voice': {'hotwords': 'Webcake'}})
    # Connections come first; the assistant's name and the owner's own words go LAST, right
    # next to the audio, because Whisper only keeps the tail of its prompt.
    check(
        'từ mồi có tên trợ lý, từ người dùng khai và tên kết nối MCP',
        hint_words[-2:] == ['Naota', 'Webcake']
        and 'Pancake POS' in hint_words
        and 'Gmail' in hint_words,
    )
    check(
        'từ mồi không lặp tên trợ lý khi kết nối trùng tên',
        [word.lower() for word in hint_words].count('naota') == 1,
    )
    check(
        'lớp sửa mờ nghe_sua.vocabulary KHÔNG nhận tên MCP',
        'Pancake POS' not in nghe_sua.vocabulary({'voice': {'hotwords': 'Webcake'}}),
    )

# Routes, with Groq replaced by a recorder.
groq_calls = []


async def recording_groq(data, ten, key, model='', ngon_ngu=None, hotwords=''):
    groq_calls.append({'key': key, 'hotwords': hotwords, 'lang': ngon_ngu})
    return {'ok': True, 'text': 'Mở dashboard Facebook Ads', 'model': 'whisper-large-v3'}


with patch.object(stt, 'groq_nghe', recording_groq):
    with using_settings(settings_with(GROQ_KEY)):
        ear = client.get('/voice/ear').json()
        check(
            '/voice/ear: auto + key Groq -> groq dạng upload',
            ear['ok'] and ear['provider'] == 'groq' and ear['kind'] == 'upload',
        )
        heard = send_audio('auto')
        check(
            "/stt: auto + key -> chạy tai, ngôn ngữ auto thành '' (Whisper tự dò)",
            heard.json()['ok'] is True and groq_calls and groq_calls[-1]['lang'] == '',
        )

    groq_calls.clear()
    with using_settings(settings_with(GROQ_KEY, ear='off')):
        ear = client.get('/voice/ear').json()
        check('/voice/ear: off -> không tai', ear['provider'] == '' and ear['reason'] == 'off')
        heard = send_audio('vi-VN').json()
        check(
            '/stt: tai tắt -> không gọi Groq, ok=false ly_do tai_tat',
            not groq_calls and heard['ok'] is False and heard['ly_do'] == 'tai_tat',
        )

    # POST /settings may store the ear key (it is on the allowlist).
    saved_settings = settings_with()
    with (
        using_settings(saved_settings),
        patch.object(main.cfgmod, 'write_settings', lambda cfg: saved_settings.update(cfg)),
    ):
        client.post('/settings', data={'section': 'voice', 'data': json.dumps({'ear': 'groq'})})
        check(
            'POST /settings voice.ear=groq được lưu',
            saved_settings.get('voice', {}).get('ear') == 'groq',
        )
        client.post(
            '/settings', data={'section': 'voice', 'data': json.dumps({'ear': 'chatgpt-lạ'})}
        )
        check(
            'giá trị ear lạ bị bỏ, giữ giá trị cũ',
            saved_settings.get('voice', {}).get('ear') == 'groq',
        )

# The OpenAI ear (gpt-4o-transcribe) for owners without a Groq key.
choice = voice_ear.select_ear(settings_with(OPENAI_KEY), 'anthropic-cli')
check(
    'auto, only an OpenAI key -> OpenAI ear, upload kind',
    choice['provider'] == 'openai'
    and choice['kind'] == 'upload'
    and choice['reason'] == voice_ear.REASON_BEST,
)
both_keys = dict(GROQ_KEY, **OPENAI_KEY)
choice = voice_ear.select_ear(settings_with(both_keys), 'anthropic-cli')
check('auto with both keys keeps Groq first (the measured ear)', choice['provider'] == 'groq')
# The ear follows the main brain's vendor, so an OpenAI brain listens with OpenAI's ear.
choice = voice_ear.select_ear(settings_with(both_keys), 'openai')
check(
    'auto, OpenAI brain -> OpenAI ear (same vendor), Groq stays as the fallback',
    choice['provider'] == 'openai'
    and choice['reason'] == voice_ear.REASON_SAME_VENDOR
    and choice['fallbacks'] == ['groq'],
)
choice = voice_ear.select_ear(settings_with(both_keys, ear='openai'))
check(
    'openai can be chosen by hand',
    choice['provider'] == 'openai' and choice['reason'] == voice_ear.REASON_CHOSEN,
)

openai_calls = []


async def recording_openai(data, ten, key, model='', ngon_ngu=None, hotwords=''):
    openai_calls.append({'key': key, 'lang': ngon_ngu, 'hotwords': hotwords})
    return {'ok': True, 'text': 'mở Claude Code rồi hỏi ChatGPT', 'model': 'gpt-4o-transcribe'}


async def groq_must_stay_silent(*a, **k):
    raise AssertionError('Groq must not be called for the OpenAI ear')


with (
    patch.object(stt, 'openai_nghe', recording_openai),
    patch.object(stt, 'groq_nghe', groq_must_stay_silent),
    using_settings(settings_with(OPENAI_KEY)),
):
    heard = send_audio('auto').json()
    check(
        '/stt with only an OpenAI key runs the OpenAI ear with its key and the vocabulary',
        heard['ok'] is True
        and heard['text'] == 'mở Claude Code rồi hỏi ChatGPT'
        and openai_calls
        and openai_calls[-1]['key'] == 'sk-test'
        and 'ChatGPT' in openai_calls[-1]['hotwords']
        and openai_calls[-1]['lang'] == '',
    )

# The OpenAI request itself: endpoint, model and prompt, with httpx's client swapped out.
import asyncio  # noqa: E402

outgoing = {}


class CannedResponse:
    status_code = 200

    def json(self):
        return {'text': 'Naota ơi mở Claude Code'}


class RecordingHttpClient:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, data=None, files=None):
        outgoing.update(url=url, auth=(headers or {}).get('Authorization'), form=dict(data or {}))
        return CannedResponse()


with patch.object(stt.httpx, 'AsyncClient', RecordingHttpClient):
    transcript = asyncio.run(
        stt.openai_nghe(b'x' * 4000, 'v.webm', 'sk-test', '', '', hotwords='Naota, ChatGPT.')
    )
    form = outgoing.get('form', {})
    check(
        'openai_nghe posts to OpenAI transcriptions with gpt-4o-transcribe, the key and the prompt',
        outgoing.get('url') == stt.OPENAI_STT_URL
        and form.get('model') == 'gpt-4o-transcribe'
        and outgoing.get('auth') == 'Bearer sk-test'
        and form.get('prompt') == 'Naota, ChatGPT.'
        and 'language' not in form,
    )
    check(
        'openai_nghe returns the text in the shared shape',
        transcript == {'ok': True, 'text': 'Naota ơi mở Claude Code', 'model': 'gpt-4o-transcribe'},
    )
    keyless = asyncio.run(stt.openai_nghe(b'x' * 4000, 'v.webm', '', ''))
    check('no OpenAI key -> thieu_key, no request', keyless['ly_do'] == 'thieu_key')
check(
    'the Whisper hint names the AI products the owner says',
    all(word in nghe_sua.TU_TIENG_ANH_MOI for word in ('ChatGPT', 'Claude', 'Gemini', 'OpenAI')),
)

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - chọn tai nghe lại')
