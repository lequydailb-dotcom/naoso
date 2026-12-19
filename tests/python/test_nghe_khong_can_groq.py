"""Voice messages and video sound are heard without Groq: OpenAI, then Gemini, then offline Whisper.

    python tests/run.py nghe_khong_can_groq      (offline: HTTP and the Whisper library are faked)

Hearing needs no Groq key any more, and when one road is missing the next one takes over. Before
this only a Groq key could hear, and personal Zalo dropped voice messages altogether.
"""

from _paths import SERVER  # noqa: E402

import asyncio
import base64
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ear-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402,F401
import conversations  # noqa: E402,F401
import chatbot_runtime as cr  # noqa: E402
import local_stt  # noqa: E402
import optional_tools as ot  # noqa: E402
import stt  # noqa: E402
import zalo_attachments  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failed = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


def run(coro):
    return asyncio.run(coro)


# Part 1: listen_any tries every ear in turn.
ear_log = []
scripted = {}


def make_ear(name):
    async def ear(data, ten_file, key, model='', ngon_ngu=None, hotwords=''):
        ear_log.append(name)
        return scripted.get(name) or {'ok': True, 'text': f'nghe bằng {name}', 'model': name}

    return ear


async def offline_ear(data, ten_file, lang):
    ear_log.append('local')
    default = {'ok': True, 'text': 'nghe offline', 'model': 'whisper-small (offline)'}
    return scripted.get('local') or default


def failure(reason):
    return {'ok': False, 'ly_do': reason, 'noi_voi_naota': 'x'}


def listen(keys, **extra):
    ear_log.clear()
    return run(stt.listen_any(b'x', 'a.ogg', keys, **extra))


real_ears = (stt.groq_nghe, stt.openai_nghe, stt.gemini_nghe)
stt.groq_nghe, stt.openai_nghe, stt.gemini_nghe = (
    make_ear(n) for n in ('groq', 'openai', 'gemini')
)

EVERY_KEY = {'groq': 'g', 'openai': 'o', 'gemini': 'm'}
heard = listen(EVERY_KEY)
check(
    'Groq first when its key is there',
    heard.get('ear') == 'groq' and ear_log == ['groq'],
    (heard, ear_log),
)

heard = listen({'openai': 'o', 'gemini': 'm'})
check(
    'CANARY: no Groq key -> OpenAI hears it',
    heard.get('ok') and heard.get('ear') == 'openai' and ear_log == ['openai'],
    ear_log,
)

heard = listen({'gemini': 'm'})
check(
    'only a Gemini key -> Gemini hears it',
    (heard.get('ear'), heard.get('text')) == ('gemini', 'nghe bằng gemini'),
    heard,
)

scripted.update(groq=failure('loi'), openai=failure('loi'))
heard = listen(EVERY_KEY, local=offline_ear)
check(
    'CANARY: a failing ear hands over to the next (Groq, OpenAI down -> Gemini)',
    heard.get('ear') == 'gemini' and ear_log == ['groq', 'openai', 'gemini'],
    ear_log,
)

scripted['gemini'] = failure('qua_lon')
heard = listen(EVERY_KEY, local=offline_ear)
check(
    'every key failing -> the offline Whisper hears it',
    heard.get('ear') == 'local' and ear_log[-1] == 'local',
    ear_log,
)

scripted.clear()
scripted['groq'] = failure('khong_nghe_ro')
heard = listen(EVERY_KEY, local=offline_ear)
check(
    "silence stays silence: 'nothing heard' does not try every other ear",
    ear_log == ['groq'] and heard.get('ly_do') == 'khong_nghe_ro',
    ear_log,
)

scripted.clear()
heard = listen({}, local=offline_ear)
check(
    'no key at all but the offline ear installed -> it is used',
    heard.get('ear') == 'local' and heard.get('ok'),
    heard,
)
heard = run(stt.listen_any(b'x', 'a.ogg', {}))
check(
    "no ear at all -> the 'missing ear' line",
    heard.get('ly_do') == 'thieu_key' and not heard.get('ok'),
    heard,
)

missing_line = stt.loi_thanh_dong('thieu_key')
ROADS = ('Groq', 'OpenAI', 'Gemini', 'Models', 'Công cụ', 'Bộ nghe offline')
check(
    'the missing-ear line names every road: Groq, OpenAI, Gemini, the offline ear on the Tools page',
    all(road in missing_line for road in ROADS),
    missing_line,
)
check(
    'and still guards the customer role',
    'người thật' in missing_line and 'đừng nhắc' in missing_line,
)
stt.groq_nghe, stt.openai_nghe, stt.gemini_nghe = real_ears

# Part 2: gemini_nghe, its request, its answer and the audio formats.
posted = []


def gemini_reply(text):
    return 200, {'candidates': [{'content': {'parts': [{'text': text}]}}]}


class Reply:
    def __init__(self, status, payload):
        self.status_code = status
        self.payload = payload

    def json(self):
        return self.payload


class GeminiClient:
    """Stands in for httpx.AsyncClient; `answer` is what the next POST returns."""

    answer = gemini_reply('máy giặt kêu tạch tạch rồi tắt')

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, headers=None, json=None, **kwargs):
        posted.append((url, headers, json))
        return Reply(*GeminiClient.answer)


def inline_audio(request_body):
    return request_body['contents'][0]['parts'][1]['inline_data']


real_client = stt.httpx.AsyncClient
stt.httpx.AsyncClient = GeminiClient
try:
    heard = run(stt.gemini_nghe(b'OggS-audio', 'voice.ogg', 'KEY', ngon_ngu='vi'))
    url, headers, request_body = posted[-1]
    audio = inline_audio(request_body)
    check(
        'CANARY: Gemini hears it',
        heard.get('ok') and heard.get('text') == 'máy giặt kêu tạch tạch rồi tắt',
        heard,
    )
    check(
        'the key goes in a header, never in the URL',
        headers.get('x-goog-api-key') == 'KEY' and 'KEY' not in url,
        url,
    )
    check('the default model takes audio', stt.GEMINI_STT_MODEL in url)
    check(
        'the audio rides inline with its type',
        audio['mime_type'] == 'audio/ogg' and base64.b64decode(audio['data']) == b'OggS-audio',
        audio['mime_type'],
    )
    check(
        'no thinking time spent on a transcript',
        request_body['generationConfig']['thinkingConfig']['thinkingBudget'] == 0,
    )
    check('the language hint is passed', 'vi' in request_body['contents'][0]['parts'][0]['text'])
    keyless = run(stt.gemini_nghe(b'x', 'voice.ogg', ''))
    check('no Gemini key -> thieu_key (so the chain moves on)', keyless.get('ly_do') == 'thieu_key')
    GeminiClient.answer = (429, {'error': {'message': 'Resource has been exhausted'}})
    refused = run(stt.gemini_nghe(b'x', 'voice.ogg', 'KEY'))
    check(
        "a Gemini error is 'loi' (the next ear gets a turn)", refused.get('ly_do') == 'loi', refused
    )
    GeminiClient.answer = gemini_reply('""')
    empty = run(stt.gemini_nghe(b'x', 'voice.ogg', 'KEY'))
    check("an empty transcript is 'nothing heard'", empty.get('ly_do') == 'khong_nghe_ro', empty)
    if shutil.which('ffmpeg'):
        workdir = Path(tempfile.mkdtemp())
        clip = workdir / 'v.m4a'
        tone = ['-f', 'lavfi', '-i', 'sine=frequency=300:duration=1', '-c:a', 'aac', str(clip)]
        subprocess.run(['ffmpeg', '-v', 'error', '-y', *tone], check=True)
        GeminiClient.answer = gemini_reply('alo')
        heard = run(stt.gemini_nghe(clip.read_bytes(), 'voice.m4a', 'KEY'))
        audio = inline_audio(posted[-1][2])
        check(
            'CANARY: a Zalo .m4a is turned into mp3 first (Gemini does not take m4a)',
            heard.get('ok')
            and audio['mime_type'] == 'audio/mp3'
            and len(base64.b64decode(audio['data'])) > 100,
            audio['mime_type'],
        )
        shutil.rmtree(workdir, ignore_errors=True)
finally:
    stt.httpx.AsyncClient = real_client

# Part 3: the offline ear, as an optional tool and as the real worker over a fake Whisper library.
check('not installed -> not offered to the chain', not local_stt.installed())
heard = run(local_stt.transcribe(b'x', 'a.ogg', 'vi'))
check('not installed -> thieu_key', heard.get('ly_do') == 'thieu_key', heard)
tool_ids = [tool['id'] for tool in ot.danh_sach()]
check(
    'CANARY: the Tools page lists the offline ear next to the browser',
    tool_ids[:2] == ['browser', 'local_ear'],
    tool_ids,
)
card = ot.trang_thai('local_ear')
check(
    'its card says not installed, with a size hint',
    card['trang_thai'] == 'chua_cai' and card.get('dung_luong_uoc'),
    card,
)
check('its card has both languages', local_stt.describe()['ten'])
install_argv = ot._lenh_cai('local_ear')[0]
worker_tail = os.path.join('offline_ear', 'worker.py')
check(
    'install runs the worker in install mode into STATE_DIR',
    '--install' in install_argv
    and str(local_stt.LIB_DIR) in install_argv
    and install_argv[2].endswith(worker_tail),
    install_argv,
)
worker_dir_python = sorted(p.name for p in local_stt.WORKER.parent.iterdir() if p.suffix == '.py')
check(
    'the worker sits alone in its folder (no server module can shadow a library)',
    worker_dir_python == ['worker.py'],
)

# A fake faster_whisper in LIB_DIR plus a fake model: the REAL worker process runs end to end.
FAKE_WHISPER = '\n'.join(
    [
        'class _S:',
        '    def __init__(s, t): s.text = t',
        'class _I:',
        "    language = 'vi'",
        'class WhisperModel:',
        '    def __init__(self, model, **kw): self.kw = kw',
        '    def transcribe(self, path, language=None, **kw):',
        "        data = open(path, 'rb').read()",
        "        return iter([_S(' alo shop '), _S('cho em hỏi giá ' + language)]), _I()",
        '',
    ]
)
BROKEN_WHISPER = (
    "class WhisperModel:\n    def __init__(self, *a, **k): raise RuntimeError('bad model')\n"
)
library = local_stt.LIB_DIR / 'faster_whisper'
library.mkdir(parents=True)
(library / '__init__.py').write_text(FAKE_WHISPER, encoding='utf-8')
snapshot = local_stt.MODEL_DIR / 'models--x' / 'snap'
snapshot.mkdir(parents=True)
(snapshot / 'model.bin').write_bytes(b'0')
check('library + model on disk -> installed', local_stt.installed())
check('card: ready', ot.trang_thai('local_ear')['trang_thai'] == 'san_sang')
heard = run(local_stt.transcribe(b'audio-bytes', 'voice.m4a', 'vi'))
check(
    'CANARY: the real worker process transcribes through the library',
    heard.get('ok')
    and heard.get('text') == 'alo shop cho em hỏi giá vi'
    and 'offline' in heard.get('model', ''),
    heard,
)
check('the temporary audio file is deleted', not any(local_stt.TMP_DIR.glob('*')))
(library / '__init__.py').write_text(BROKEN_WHISPER, encoding='utf-8')
heard = run(local_stt.transcribe(b'audio-bytes', 'voice.m4a', 'vi'))
check(
    "a broken model is 'loi', never a crash",
    heard.get('ly_do') == 'loi' and not heard.get('ok'),
    heard,
)
removal = ot.go('local_ear')
check(
    'Remove deletes everything Naota downloaded for it',
    removal.get('ok') and not local_stt.ROOT.exists(),
    removal,
)

# Part 4: main wires the chain into every voice message and video.
main_text = (SERVER / 'main.py').read_text(encoding='utf-8')
hear_body = main_text[main_text.index('async def _stt_nghe(') :]
hear_body = hear_body[: hear_body.index('\n\n\n')]
CHAIN_PARTS = (
    'stt.listen_any(',
    'openai_api_key',
    'gemini_api_key',
    'local_stt.transcribe if local_stt.installed()',
)
check(
    'CANARY: _stt_nghe uses every ear, not Groq only',
    all(part in hear_body for part in CHAIN_PARTS),
)
check('keys are still read at the time of listening', 'cfgmod.read_settings()' in hear_body)

# Part 5: personal Zalo voice messages reach the bot, heard.
VOICE_URL = 'https://voice-aac-dl.zdn.vn/1234/voice.aac'
CONNECTION = {'id': 'zalo-1', 'label': 'Shop', 'connector_id': 'zalo'}
incoming = {
    'id': 'm1',
    'threadId': 't1',
    'threadType': 'dm',
    'senderId': 't1',
    'senderName': 'Khách',
    'text': VOICE_URL,
    'timestamp': int(time.time() * 1000),
    'type': 'chat.voice',
    'attachment': {'type': 'chat.voice', 'url': VOICE_URL, 'description': ''},
}
normalised = zc.chuan_hoa_tin(CONNECTION, incoming, {'t1': {'name': 'Khách', 'type': 'dm'}})
check(
    'a naota-zalo voice message keeps its link',
    normalised
    and normalised['message_type'] == 'audio'
    and normalised['metadata'].get('audio_url') == VOICE_URL,
    normalised,
)

message_numbers = itertools.count(1)


def event(kind, text='', url=''):
    """One customer event in the shape the Zalo transport hands over."""
    return {
        'chat_type': 'private',
        'message_type': kind,
        'text': text or url,
        'external_chat_id': 't1',
        'sender_id': 't1',
        'sender_name': 'Khách',
        'created_at': time.time(),
        'metadata': {'audio_url': url} if url else {},
        'external_message_id': f'a{next(message_numbers)}',
        'sender_type': 'customer',
        'account_id': 'zalo-1',
    }


merged = zc.gop_tin([event('audio', url=VOICE_URL), event('text', 'anh ơi')])
check(
    'CANARY: voice + text -> a text turn carrying the voice message',
    merged['message_type'] == 'text'
    and merged['metadata'].get('audio_urls') == [VOICE_URL]
    and VOICE_URL not in merged['text'],
    merged,
)
merged = zc.gop_tin([event('audio', url=f'{VOICE_URL}{n}') for n in range(5)])
voice_links = merged['metadata']['audio_urls']
check(
    "a voice-only turn has kind 'audio', newest MAX_AUDIO_GOP kept",
    merged['message_type'] == 'audio'
    and len(voice_links) == zc.MAX_AUDIO_GOP
    and voice_links[-1] == VOICE_URL + '4',
    merged,
)

downloads = []
transcribed = []


async def fake_download(info, inbox, max_bytes=0):
    downloads.append((info['url'], max_bytes))
    if 'expired' in info['url']:
        return None, 'máy chủ file trả HTTP 404 (link có thể đã hết hạn)'
    saved_to = Path(inbox) / info['name']
    saved_to.write_bytes(b'aac-bytes')
    return saved_to, ''


async def hearing(data, name):
    transcribed.append((data, name))
    return {'ok': True, 'text': 'cho em hỏi máy này bảo hành bao lâu'}


async def deaf(data, name):
    return failure('thieu_key')


zalo_attachments.fetch_file = fake_download
cr._deps['transcribe'] = hearing
note = run(cr.nghe_cho_bot({'audio_urls': [VOICE_URL]}, {}))
check(
    'CANARY: the bot gets what the voice message said',
    'bảo hành bao lâu' in note and 'máy nghe chép lại' in note,
    note,
)
check(
    'downloaded with the audio size cap',
    bool(downloads)
    and downloads[-1][1] == cr.AUDIO_MAX_BYTES
    and transcribed[-1][0] == b'aac-bytes',
)
bot_cfg = {}
note = run(cr.nghe_cho_bot({'audio_urls': ['https://x.zdn.vn/expired.aac']}, bot_cfg))
check(
    'a voice message that cannot be fetched -> honest line, no guess',
    'không nghe được' in note
    and 'Đừng đoán' in note
    and 'tin thoại' in str(bot_cfg.get('_anh_loi')),
    note,
)

cr._deps['transcribe'] = deaf
note = run(cr.nghe_cho_bot({'audio_urls': [VOICE_URL]}, {}))
check(
    'no ear at all -> the bot asks the customer to type and never mentions settings to them',
    'gõ chữ' in note and 'đừng nhắc' in note,
    note,
)
cr._deps['transcribe'] = hearing
turn_text, image_paths = run(
    cr.anh_cho_bot(
        cr.AUDIO_TRON, {'chat_id': 't1', 'audio_urls': [VOICE_URL]}, {'id': 'b', 'brain': 'x'}
    )
)
check(
    'anh_cho_bot puts the heard words in front of the turn',
    turn_text.startswith('(khách gửi tin thoại')
    and turn_text.endswith(cr.AUDIO_TRON)
    and not image_paths,
    turn_text,
)
inbox_row = {
    'channel_account_id': 'zalo_personal:zalo-1',
    'external_chat_id': 't1',
    'chat_type': 'private',
    'channel': 'zalo_personal',
}
voice_message = {
    'message_type': 'audio',
    'metadata': {'audio_url': VOICE_URL},
    'external_message_id': 'a1',
}
manual = cr.manual_meta(inbox_row, voice_message)
check(
    "the inbox 'A.I. reply' on a voice message hears it too",
    manual.get('audio_urls') == [VOICE_URL],
    manual,
)

bot_turns = []


async def zalo_tool(conn, tool, args):
    return {'success': True} if tool == 'zalo_send_message' else {}


async def bot_answer(text, meta, progress):
    bot_turns.append((text, dict(meta)))
    return {'text': 'Dạ em nghe rồi ạ.', 'files': []}


zc._ket_noi = lambda: [dict(CONNECTION)]
zc._goi = zalo_tool
zc.start = lambda: True


async def live_transport():
    transport = zp.Transport(
        'zalo-1', [], bot_answer, cfg_fn=lambda: {'id': 'bot-x', 'reply_when': 'mention'}
    )
    transport.start()
    await transport.xu_ly(event('audio', url=VOICE_URL))
    check(
        'CANARY: a private voice message alone reaches the bot (was dropped before)',
        len(bot_turns) == 1,
        bot_turns,
    )
    text, meta = bot_turns[0] if bot_turns else ('', {})
    check(
        'with its link, and a placeholder instead of the raw link',
        meta.get('audio_urls') == [VOICE_URL] and text == cr.AUDIO_TRON,
        (text, meta),
    )
    bot_turns.clear()
    group_voice = event('audio', url=VOICE_URL)
    group_voice.update(chat_type='group', external_chat_id='g1', sender_id='u9')
    await transport.xu_ly(group_voice)
    check('a voice message in a group: unchanged, not answered', not bot_turns, bot_turns)
    transport.stop()


run(live_transport())

for source in (
    Path(__file__),
    SERVER / 'local_stt.py',
    SERVER / 'offline_ear' / 'worker.py',
    SERVER / 'stt.py',
):
    check(f'no em dash in {source.name}', chr(0x2014) not in source.read_text(encoding='utf-8'))

print()
if failed:
    print(f'{len(failed)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
