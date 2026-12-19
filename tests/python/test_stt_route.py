"""Voice V2 routes: POST /stt and GET /voice/options.

    python tests/run.py stt_route

Offline: the Groq hearing call is swapped for a recorder and the agy model list for a fixed
list. Covered: the upload reaches the hearing call byte for byte, "vi-VN" is cut to "vi", a
missing key comes back as ok=false with a reason, and /voice/options flags each provider as
available or not from the keys present.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-stt-'))

import main  # noqa: E402
import stt  # noqa: E402
import antigravity_cli  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

api = TestClient(main.app, base_url='http://127.0.0.1')
failed = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


heard = []
UPLOAD = {'file': ('voice.webm', b'OggS-fake', 'audio/webm')}


async def recording_groq(data, filename, key, model='', lang=None, hotwords=''):
    heard.append(dict(data=data, filename=filename, key=key, lang=lang, hotwords=hotwords))
    if key:
        # Whisper spells the brand "Naôta"; the route is expected to fix it from context.
        return {'ok': True, 'text': 'xin chào Naôta', 'model': model or 'whisper-large-v3-turbo'}
    return {'ok': False, 'ly_do': 'thieu_key'}


async def made_up_groq(data, filename, key, model='', lang=None, hotwords=''):
    invented = 'Các bạn có thể nhận thêm thông tin về các bài hát trong phần mô tả'
    return {'ok': True, 'text': invented, 'model': 'm'}


def settings_with(model_keys, voice):
    main.cfgmod.read_settings = lambda: {'model': model_keys, 'voice': voice}


def send_audio(**form):
    return api.post('/stt', files=UPLOAD, data=form).json()


saved = (stt.groq_nghe, main.cfgmod.read_settings, antigravity_cli.list_models)
stt.groq_nghe = recording_groq
settings_with(
    {'groq_api_key': 'gk'},
    dict(stt_model='', mode='fast', brain_provider='antigravity', hotwords='Pancake, OpenRouter'),
)
antigravity_cli.list_models = lambda: [
    dict(id='gemini-3.8-flash-low', label='Gemini 3.8 Flash (Low)')
]

reply = api.post('/stt', files=UPLOAD, data={'lang': 'vi-VN'})
body, last = reply.json(), heard[-1]
for label, passed in (
    (
        '/stt: 200 ok=true kèm text đã sửa Naôta -> Naota',
        reply.status_code == 200 and body['ok'] is True and body['text'] == 'xin chào Naota',
    ),
    (
        '/stt: mồi hotwords cho Whisper (Naota + từ người dùng khai, đứng cuối sát audio)',
        last['hotwords'].endswith('Naota, Pancake, OpenRouter.'),
    ),
    (
        '/stt: mồi kèm từ tiếng Anh hay nói xen (GitHub Actions)',
        'GitHub Actions' in last['hotwords'],
    ),
    (
        '/stt: byte file tới nguyên vẹn, tên file giữ',
        last['data'] == b'OggS-fake' and last['filename'] == 'voice.webm',
    ),
    ('/stt: vi-VN rút thành vi', last['lang'] == 'vi'),
    ('/stt: key lấy từ model.groq_api_key', last['key'] == 'gk'),
):
    check(label, passed)

# A browser draft that sounds close ("Nau ta") keeps the Groq text.
body = send_audio(lang='vi-VN', draft='xin chào Nau ta')
check(
    '/stt: bản nháp gần âm -> dùng chữ Groq',
    body['ok'] is True and body['text'] == 'xin chào Naota',
)

# Groq inventing a sentence far from the draft must be rejected.
stt.groq_nghe = made_up_groq
body = send_audio(lang='vi-VN', draft="today How are you I'm fine thank you chào em nhé")
rejected = body['ok'] is False and body['ly_do'] == 'lech_ban_nhap' and body['text'] == ''
check(
    '/stt: Groq bịa câu lệch hẳn bản nháp -> ok=false, ly_do lech_ban_nhap (giữ bản nháp)', rejected
)
check(
    '/stt: không gửi bản nháp -> không đối chiếu, dùng Groq như cũ',
    send_audio(lang='vi-VN')['ok'] is True,
)
stt.groq_nghe = recording_groq

settings_with({}, {})
body = api.post('/stt', files={'file': ('v.webm', b'x', 'audio/webm')}).json()
check(
    '/stt: thiếu key -> ok=false ly_do thieu_key',
    body['ok'] is False and body['ly_do'] == 'thieu_key',
)

settings_with(
    {'groq_api_key': 'gk', 'gemini_api_key': ''},
    dict(mode='fast', brain_provider='antigravity', live_provider='gemini'),
)
reply = api.get('/voice/options')
options = reply.json()


def by_id(group):
    return {entry['id']: entry for entry in options[group]}


brains, ears, live = by_id('brain_providers'), by_id('stt_providers'), by_id('live_providers')
check(
    '/voice/options: 200 + voice hiện tại',
    reply.status_code == 200 and options['voice']['mode'] == 'fast',
)
check(
    '/voice/options: trả hotwords và từ gốc luôn có',
    'hotwords' in options['voice'] and options['hotwords_goc'] == ['Naota'],
)
agy = brains['antigravity']
check(
    '/voice/options: antigravity available kèm model',
    agy['available'] is True and agy['models'][0]['id'] == 'gemini-3.8-flash-low',
)
check(
    '/voice/options: groq available (có key), gemini không',
    brains['groq']['available'] is True and brains['gemini']['available'] is False,
)
check(
    '/voice/options: stt groq available theo key',
    ears['groq']['available'] is True and ears['browser']['available'] is True,
)
check(
    '/voice/options: live gemini không key -> unavailable, có voices',
    live['gemini']['available'] is False and live['gemini']['voices'],
)

antigravity_cli.list_models = lambda: None
second = api.get('/voice/options').json()['brain_providers'][1]
check(
    '/voice/options: chưa cài agy -> unavailable + hint',
    second['available'] is False and 'agy' in second['hint'],
)

stt.groq_nghe, main.cfgmod.read_settings, antigravity_cli.list_models = saved

if failed:
    print('\nFAIL:', len(failed), failed)
    raise SystemExit(1)
print('\nOK - stt route + voice options')
