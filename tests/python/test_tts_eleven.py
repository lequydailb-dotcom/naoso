"""ElevenLabs as a NAOTA voice: a Vietnamese-capable model, the account's voices listed by name,
and voice notes that use it.

    python tests/python/test_tts_eleven.py

The owner asked for ElevenLabs as a voice option. Nothing reaches the network: httpx.AsyncClient
is replaced by a fake that records what would have gone to api.elevenlabs.io.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-eleven-'))

import httpx  # noqa: E402

import tts_eleven  # noqa: E402

failed_labels = []
EM_DASH = '\u2014'
EN_DASH = '\u2013'


def expect(label, passed, detail=''):
    tail = '  ' + str(detail) if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed_labels.append(label)


def run(coroutine):
    return asyncio.run(coroutine)


class StubResponse:
    def __init__(self, status=200, content=b'', data=None):
        self.status_code = status
        self.content = content
        self._data = data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError('bad', request=None, response=None)

    def json(self):
        return self._data


class RecordingClient:
    """Drop-in for httpx.AsyncClient; class attributes hold the log and the canned replies."""

    calls = []
    post_reply = StubResponse(200, b'ID3eleven')
    get_reply = StubResponse(200, data={'voices': []})

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, headers=None, json=None, params=None):
        RecordingClient.calls.append(('post', url, headers, json, params))
        return RecordingClient.post_reply

    async def get(self, url, headers=None):
        RecordingClient.calls.append(('get', url, headers))
        reply = RecordingClient.get_reply
        if isinstance(reply, Exception):
            raise reply
        return reply


httpx.AsyncClient = RecordingClient

# Model choice: Vietnamese text is never sent to a model that cannot speak it.
FLASH = 'eleven_flash_v2_5'
MULTILINGUAL = 'eleven_multilingual_v2'
expect(
    'default model is Flash v2.5 and it speaks Vietnamese',
    tts_eleven.DEFAULT_MODEL == FLASH and tts_eleven.MODELS[tts_eleven.DEFAULT_MODEL],
)
expect('Multilingual v2 is marked without Vietnamese', tts_eleven.MODELS[MULTILINGUAL] is False)
expect(
    'saved Multilingual v2 + Vietnamese text -> Flash v2.5',
    tts_eleven.effective_model(MULTILINGUAL, 'Chào anh, hôm nay doanh thu tăng') == FLASH,
)
expect(
    'saved Multilingual v2 + English text stays v2',
    tts_eleven.effective_model(MULTILINGUAL, 'Good morning') == MULTILINGUAL,
)
expect(
    'Eleven v3 is kept for Vietnamese',
    tts_eleven.effective_model('eleven_v3', 'Xin chào') == 'eleven_v3',
)
expect(
    'empty or unknown model -> default',
    all(
        tts_eleven.effective_model(saved, 'x') == tts_eleven.DEFAULT_MODEL
        for saved in ('', 'eleven_bogus')
    ),
)

# Synthesis: what goes over the wire.
eleven_settings = {
    'voice': {
        'tts_provider': 'elevenlabs',
        'elevenlabs_key': ' sk_1 ',
        'elevenlabs_voice': '',
        'elevenlabs_model': MULTILINGUAL,
    }
}
audio = run(tts_eleven.synth('Dạ, em chào anh', eleven_settings))
_method, url, headers, body, params = RecordingClient.calls[-1]
expect('synth returns the audio', audio == b'ID3eleven')
expect(
    'synth: default voice when none saved, key trimmed, mp3',
    url.endswith('/v1/text-to-speech/' + tts_eleven.DEFAULT_VOICE)
    and headers['xi-api-key'] == 'sk_1'
    and params['output_format'].startswith('mp3'),
)
expect(
    'synth: Vietnamese text sent with Flash v2.5, the text untouched',
    body == {'text': 'Dạ, em chào anh', 'model_id': FLASH},
    body,
)
try:
    run(tts_eleven.synth('x', {'voice': {'elevenlabs_key': ''}}))
except RuntimeError:
    expect('synth without key raises', True)
else:
    expect('synth without key raises', False)
expect(
    'chosen(): only with provider elevenlabs AND a key',
    tts_eleven.chosen(eleven_settings)
    and not tts_eleven.chosen({'voice': {'tts_provider': 'edge', 'elevenlabs_key': 'k'}})
    and not tts_eleven.chosen({'voice': {'tts_provider': 'elevenlabs', 'elevenlabs_key': ''}}),
)

# The account's voices, listed by name.
rachel = {
    'voice_id': 'p2',
    'name': 'Rachel',
    'category': 'premade',
    'labels': {'gender': 'female', 'accent': 'american'},
}
adam = {'voice_id': 'p1', 'name': 'Adam', 'category': 'premade', 'labels': {'gender': 'male'}}
own_clone = {'voice_id': 'c1', 'name': 'Vương clone', 'category': 'cloned', 'labels': {}}
RecordingClient.get_reply = StubResponse(
    200, data={'voices': [rachel, own_clone, adam, {'name': 'no id'}]}
)
listing = run(tts_eleven.list_voices('sk_1'))
expect(
    'list_voices: own voices first, then premade by name, rows without id dropped',
    listing['ok'] and [voice['id'] for voice in listing['voices']] == ['c1', 'p1', 'p2'],
    listing,
)
rachel_row = {
    'id': 'p2',
    'name': 'Rachel',
    'category': 'premade',
    'gender': 'female',
    'accent': 'american',
}
expect('list_voices: gender and accent carried', listing['voices'][2] == rachel_row)
expect(
    'list_voices: key sent in xi-api-key', RecordingClient.calls[-1][2] == {'xi-api-key': 'sk_1'}
)
expect(
    'list_voices: no key -> no_key, no call',
    run(tts_eleven.list_voices('')) == {'ok': False, 'reason': 'no_key'},
)
RecordingClient.get_reply = StubResponse(401, data={})
expect(
    'list_voices: 401 -> bad_key',
    run(tts_eleven.list_voices('sk_bad')) == {'ok': False, 'reason': 'bad_key'},
)
RecordingClient.get_reply = httpx.ConnectError('down')
expect(
    'list_voices: network error -> network',
    run(tts_eleven.list_voices('sk_1')) == {'ok': False, 'reason': 'network'},
)

# The HTTP route and how settings are saved.
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
real_read_settings = main.cfgmod.read_settings
main.cfgmod.read_settings = lambda: {'voice': {'elevenlabs_key': ''}, 'model': {}}
route_reply = client.get('/voice/elevenlabs/voices').json()
expect(
    'route: no key -> ok false with a readable reason',
    route_reply['ok'] is False and route_reply['reason'] == 'no_key' and route_reply['error'],
)
main.cfgmod.read_settings = real_read_settings

main_py = open(os.path.join(SERVER, 'main.py'), encoding='utf-8').read()
expect(
    'settings save accepts only a known ElevenLabs model',
    'if eleven_model in tts_eleven.MODELS:' in main_py,
)
expect(
    '/voice/options carries the saved model and the model list',
    '"elevenlabs_model": voice_cfg.get("elevenlabs_model") or "",' in main_py
    and '"elevenlabs_models": _eleven_models(),' in main_py,
)

# Voice notes: ElevenLabs when it is the chosen voice, Edge when it fails or is chosen instead.
import voice_note  # noqa: E402


def note_audio(vault_dir, made):
    with open(os.path.join(vault_dir, made['rel_path']), 'rb') as handle:
        return handle.read()


async def edge_stub(text, voice):
    return b'ID3edge'


RecordingClient.post_reply = StubResponse(200, b'ID3note')
main.cfgmod.read_settings = lambda: eleven_settings
vault = tempfile.mkdtemp(prefix='naota-eleven-vault-')
note = run(voice_note.make(vault, 'Nhắc anh: 3 giờ chiều họp với nhà cung cấp'))
expect(
    'voice note: ElevenLabs chosen -> the note is ElevenLabs audio',
    note['ok'] and note_audio(vault, note) == b'ID3note',
    note,
)

voice_note._edge = edge_stub
RecordingClient.post_reply = StubResponse(429, b'')
note = run(voice_note.make(vault, 'Nhắc anh họp'))
expect(
    'voice note: ElevenLabs fails -> Edge, the note is still made',
    note['ok'] and note_audio(vault, note) == b'ID3edge',
    note,
)
main.cfgmod.read_settings = lambda: {'voice': {'tts_provider': 'edge'}}
note = run(voice_note.make(vault, 'Nhắc anh họp'))
expect('voice note: Edge chosen -> Edge', note['ok'] and note_audio(vault, note) == b'ID3edge')
main.cfgmod.read_settings = real_read_settings

for module_file in ('tts_eleven.py',):
    text = open(os.path.join(SERVER, module_file), encoding='utf-8').read()
    expect(f'{module_file}: no em or en dash', EM_DASH not in text and EN_DASH not in text)

print()
if failed_labels:
    print(f'FAIL {len(failed_labels)} test')
    sys.exit(1)
print('TẤT CẢ PASS')
