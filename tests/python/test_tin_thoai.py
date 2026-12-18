"""A voice recording sent over Telegram or Zalo is HEARD by Naota (Whisper on Groq), and when no
key is wired it says so plainly.

    python tests/run.py tin_thoai

Why this file exists. A voice note is the one kind of message where "broken" and "working" look
the same to the sender: hold, release, it shows as sent. Every way it can fail (no key, file too
big, nothing intelligible, Groq error) has to come back as ONE SENTENCE, never silence.

Four places that break easily in later edits, all four pinned:
  1. No Groq key: it must say the key goes on the Models page, not the old "chưa đọc được loại
     này" from before speech-to-text existed.
  2. The voice block spans SEVERAL lines. `_caption_command_text` keeps only the first line
     (right for photos and files) and would silently drop what was just said. The marker must
     also recognise the block from BOTH channels, because Zalo borrows this Telegram function.
  3. The key is read AT LISTENING TIME. Reading it when the bot is built leaves a freshly pasted
     key unused until the next restart.
  4. Zalo has NO `getFile`: the audio only arrives as a URL inside the payload, and Zalo has not
     published that payload's shape. If every field name misses, it must speak up with a sample
     rather than stay quiet.

No network: stt.py's httpx is swapped for a fake client, and both channels' download step is
swapped for a function that returns ready-made bytes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-thoai-'))

import stt  # noqa: E402
import telegram_bot as tb  # noqa: E402
import zalo_bot as zb  # noqa: E402

MAIN_SOURCE = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
SPOKEN = 'doanh thu hôm nay bao nhiêu'

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def run_async(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


# ------------------------------------------------------------------
# stt.py: the listening layer, which knows nothing about Telegram
# ------------------------------------------------------------------
heard = run_async(stt.groq_nghe(b'xxx', 'voice.ogg', ''))
check('no key -> not ok', not heard['ok'] and heard['ly_do'] == 'thieu_key')
missing_key_note = heard['noi_voi_naota']
check('the missing-key sentence names Groq', 'Groq' in missing_key_note)
check('the missing-key sentence points to where the key goes', 'Models' in missing_key_note)
check(
    'the missing-key sentence also covers playing a real person with customers',
    'người thật' in missing_key_note and 'đừng nhắc' in missing_key_note,
)

oversized = b'x' * (stt.MAX_STT_MB * 1024 * 1024 + 10)
heard = run_async(stt.groq_nghe(oversized, 'v.ogg', 'k'))
check(
    'a file over the limit -> no API call, reported as too big',
    not heard['ok'] and heard['ly_do'] == 'qua_lon',
)
check('an empty file -> not ok', not run_async(stt.groq_nghe(b'', 'v.ogg', 'k'))['ok'])


class FakeResponse:
    def __init__(self, code, body):
        self.status_code = code
        self._body = body

    def json(self):
        return self._body


class FakeGroqClient:
    """Replaces httpx.AsyncClient inside stt.py and keeps each request so its fields can be checked."""

    requests = []
    answer = (200, {})

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, data=None, files=None):
        FakeGroqClient.requests.append(
            {'url': url, 'headers': headers, 'data': data, 'files': files}
        )
        return FakeResponse(*FakeGroqClient.answer)


real_async_client = stt.httpx.AsyncClient
stt.httpx.AsyncClient = FakeGroqClient
try:
    FakeGroqClient.answer = (200, {'text': '  báo cáo doanh thu hôm nay  '})
    heard = run_async(stt.groq_nghe(b'audio', 'voice.ogg', 'gsk_test'))
    check(
        'heard -> the text comes back trimmed',
        heard['ok'] and heard['text'] == 'báo cáo doanh thu hôm nay',
    )
    sent = FakeGroqClient.requests[-1]
    check("it calls Groq's Whisper endpoint", sent['url'] == stt.GROQ_STT_URL)
    check('the key is sent as Bearer', sent['headers']['Authorization'] == 'Bearer gsk_test')
    check('Whisper is hinted at Vietnamese', sent['data'].get('language') == 'vi')
    check(
        'the default model is stt.STT_MODEL_MAC_DINH',
        sent['data']['model'] == stt.STT_MODEL_MAC_DINH,
    )

    FakeGroqClient.answer = (200, {'text': '   '})
    heard = run_async(stt.groq_nghe(b'audio', 'voice.ogg', 'k'))
    check(
        'only blanks heard -> reported as not clear',
        not heard['ok'] and heard['ly_do'] == 'khong_nghe_ro',
    )

    FakeGroqClient.answer = (401, {'error': {'message': 'Invalid API Key'}})
    heard = run_async(stt.groq_nghe(b'audio', 'voice.ogg', 'sai'))
    check(
        'Groq refuses -> the REAL reason is repeated, not a bare HTTP code',
        not heard['ok'] and 'Invalid API Key' in heard['noi_voi_naota'],
    )
finally:
    stt.httpx.AsyncClient = real_async_client


# ------------------------------------------------------------------
# telegram_bot.py: voice takes its own path, not the attachment branch
# ------------------------------------------------------------------
def telegram_bot(stt_fn=None):
    return tb.TelegramBot('tok', '', answer_fn=None, stt_fn=stt_fn)


def telegram_voice(caption=''):
    message = {'message_id': 7, 'chat': {'id': '9'}, 'voice': {'file_id': 'F1', 'file_size': 1234}}
    if caption:
        message['caption'] = caption
    return message


def telegram_ingest(bot, message):
    return run_async(bot._ingest_attachment(None, message))


async def canned_download(self, client, file_id):
    return b'AUDIO', ''


async def stt_hears_question(data, name):
    return {'ok': True, 'text': SPOKEN}


async def stt_reports_error(data, name):
    return {'ok': False, 'ly_do': 'loi', 'noi_voi_naota': stt.loi_thanh_dong('loi', 'mạng chết')}


async def stt_crashes(data, name):
    raise RuntimeError('bùm')


# Keep Telegram's network out of it.
tb.TelegramBot._tai_ve_ram = canned_download

# No speech-to-text wired (stt_fn=None): it must say a Groq key is needed.
note = telegram_ingest(telegram_bot(None), telegram_voice())
check('no STT -> still one sentence (never silent)', bool(note))
check('no STT -> the sentence is about the Groq key', 'Groq' in note and 'Models' in note)
check("no STT -> NO more of the old 'chưa đọc được loại này'", 'chưa đọc được' not in note)

# Heard: the block holds an instruction line plus what was said.
note = telegram_ingest(telegram_bot(stt_hears_question), telegram_voice())
check('heard -> the block starts with the voice marker', note.startswith(tb.MARK_THOAI))
check('heard -> it holds what was just said', SPOKEN in note)
check("heard -> NOT the 'đã tải về path' line of an ordinary file", 'đã tải về' not in note)
check(
    'heard -> it asks for confirmation before anything with outside effects',
    'Mình nghe:' in note and 'xác nhận' in note,
)

# A plain caption is appended; a COMMAND caption is left to _caption_command_text.
with_caption = telegram_ingest(telegram_bot(stt_hears_question), telegram_voice('gấp nhé'))
check(
    'a plain caption -> appended to the end of the block', with_caption.rstrip().endswith('gấp nhé')
)
with_command = telegram_ingest(telegram_bot(stt_hears_question), telegram_voice('/notes'))
check(
    'a COMMAND caption -> not appended (or the command would appear twice)',
    with_command.count('/notes') == 0,
)

# This is where what was said nearly got lost: keeping only the first line, as for photos and
# files, would throw the transcript away.
routed = tb._caption_command_text(with_command, '/notes')
check('voice + command caption -> the command comes first', routed.startswith('/notes'))
check('voice + command caption -> what was heard is KEPT', SPOKEN in routed)
# Photos and files keep the old behaviour (only the marker line): the fix must not spread.
PHOTO_MARKER = '[Người dùng gửi ảnh qua Telegram, gateway đã tải về: /inbox/p.jpg]'
check(
    'photo + command caption -> still only the marker line, as before',
    tb._caption_command_text(PHOTO_MARKER + '\n/notes x', '/notes x')
    == '/notes x\n' + PHOTO_MARKER,
)

# Listening failed: there still has to be a sentence.
note = telegram_ingest(telegram_bot(stt_reports_error), telegram_voice())
check('listening failed -> the reason is still said', 'mạng chết' in note)
note = telegram_ingest(telegram_bot(stt_crashes), telegram_voice())
check(
    'stt_fn raising -> turned into a sentence, the receive loop does not break',
    bool(note) and 'bùm' in note,
)

# Video (2026-11-20): saved and handed to the runtime to watch, never mixed up with voice.
video_dir = tempfile.mkdtemp(prefix='naota-tgvideo-')
video_bot = tb.TelegramBot(
    'tok', '', answer_fn=None, stt_fn=stt_hears_question, download_dir=video_dir
)
video_message = {'message_id': 8, 'chat': {'id': '9'}, 'video': {'file_id': 'V', 'file_size': 1000}}
note = telegram_ingest(video_bot, video_message)
check(
    'video -> saved in the download folder and marked for the runtime',
    'video' in note.lower()
    and video_message.get('_video_path', '').startswith(video_dir)
    and os.path.isfile(video_message['_video_path']),
)
check(
    'video -> meta carries video_path',
    video_bot._build_meta(video_message).get('video_path') == video_message['_video_path'],
)
check('the video sentence does NOT mention voice', 'voice' not in note.lower())

customer_bot = tb.TelegramBot(
    'tok', '', answer_fn=None, download_dir=video_dir, giau_trang_thai=True
)
customer_video = {'message_id': 9, 'chat': {'id': '9'}, 'video': {'file_id': 'V'}}
note = telegram_ingest(customer_bot, customer_video)
check(
    'customer bot -> no server path in the text',
    video_dir not in note and bool(customer_video.get('_video_path')),
)
big_video = {
    'message_id': 10,
    'chat': {'id': '9'},
    'video': {'file_id': 'V', 'file_size': 30 * 1024 * 1024},
}
note = telegram_ingest(video_bot, big_video)
check(
    'video over 20MB -> says it cannot be watched, nothing saved',
    '20MB' in note and not big_video.get('_video_path'),
)

# Audio files (music or recordings sent as audio) share the voice path.
audio_message = {'message_id': 9, 'chat': {'id': '9'}, 'audio': {'file_id': 'A', 'file_size': 10}}
check(
    'audio is listened to as well',
    telegram_ingest(telegram_bot(stt_hears_question), audio_message).startswith(tb.MARK_THOAI),
)

# Larger than Telegram's DOWNLOAD limit: stopped before downloading.
long_voice = {
    'message_id': 10,
    'chat': {'id': '9'},
    'voice': {'file_id': 'B', 'file_size': (tb.MAX_DOWNLOAD_MB + 5) * 1024 * 1024},
}
note = telegram_ingest(telegram_bot(stt_hears_question), long_voice)
check('voice too long -> reported as too big instead of downloading and failing', 'quá dài' in note)


# ------------------------------------------------------------------
# zalo_bot.py: same rules, only FETCHING the file differs
# ------------------------------------------------------------------
# Zalo has no getFile: the only way is a URL in the payload, whose shape is unpublished.
URL_CASES = (
    (
        'a plain string URL is found',
        {'voice_url': 'https://a/v.ogg'},
        ('voice_url', 'voice'),
        'https://a/v.ogg',
    ),
    (
        'a URL nested in a dict is found',
        {'voice': {'url': 'https://b/v.ogg'}},
        ('voice_url', 'voice'),
        'https://b/v.ogg',
    ),
    (
        'a URL under download_url is found',
        {'voice': {'download_url': 'https://c/v.ogg'}},
        ('voice',),
        'https://c/v.ogg',
    ),
    ('no URL -> empty, no crash', {'voice': 123}, ('voice',), ''),
    ('a value that is not http is skipped', {'voice': 'abc'}, ('voice',), ''),
)
for label, payload, keys, expected in URL_CASES:
    check(label, zb._lay_url(payload, keys) == expected)


class FakeZaloResponse:
    def __init__(self, body, status=200, ctype=''):
        self.content = body
        self.status_code = status
        self.headers = {'content-type': ctype} if ctype else {}


class FakeZaloDownloader:
    """Stands in for the client the Zalo bot uses to GET the URL from the payload. The voice
    download now goes through `zb.fetch_media` on this same client (it honours HTTPS_PROXY) and
    retries on an empty body."""

    def __init__(self, body=b'AUDIO', status=200, ctype=''):
        self.body = body
        self.status = status
        self.ctype = ctype
        self.calls = 0

    async def get(self, url, **kw):
        self.calls += 1
        return FakeZaloResponse(self.body, self.status, self.ctype)


async def skip_waiting(_seconds):
    return None


zb._sleep = skip_waiting


def zalo_bot(stt_fn=None):
    return zb.ZaloBot('tok', '', answer_fn=None, stt_fn=stt_fn)


def zalo_voice(caption=''):
    message = {'message_id': 'abc', 'chat': {'id': 'z1'}, 'voice': {'url': 'https://x/v.ogg'}}
    if caption:
        message['caption'] = caption
    return message


def zalo_ingest(bot, downloader, kind, message):
    return run_async(bot._ingest_attachment(downloader, kind, message))


note = zalo_ingest(zalo_bot(None), FakeZaloDownloader(), zb.SK_VOICE, zalo_voice())
check('Zalo without STT -> talks about the Groq key', 'Groq' in note and 'Models' in note)

note = zalo_ingest(zalo_bot(stt_hears_question), FakeZaloDownloader(), zb.SK_VOICE, zalo_voice())
check('Zalo heard -> the block starts with the voice marker', note.startswith(stt.MARK_THOAI))
check('Zalo heard -> the block names the right channel', 'qua Zalo' in note)
check('Zalo heard -> it holds what was just said', SPOKEN in note)
check('Zalo heard -> NO .ogg saved into the inbox', 'đã tải về' not in note)

# The marker is shared: Telegram's caption-command function must recognise a Zalo block too.
routed = tb._caption_command_text(note, '/notes')
check(
    'Zalo + command caption -> the command comes first and what was heard stays',
    routed.startswith('/notes') and SPOKEN in routed,
)

# No URL found: say so plainly and warn ONCE on stderr (the likeliest case, since Zalo has not
# published the voice payload shape).
puzzled_bot = zalo_bot(stt_hears_question)
note = zalo_ingest(
    puzzled_bot, FakeZaloDownloader(), zb.SK_VOICE, {'message_id': 'm', 'chat': {'id': 'z'}}
)
check(
    'Zalo without a file link -> says so instead of staying quiet',
    'không tải về nghe được' in note or 'không kèm đường dẫn' in note,
)
check(
    'the unknown shape is reported exactly ONCE (no log spam per message)',
    puzzled_bot._da_bao_khuon_thoai is True,
)

# Zalo photos keep the old path (saved to disk, path reported): the fix must not spread.
check(
    'Zalo photos still use _lay_url with the photo keys',
    '_lay_url(msg, ("photo_url", "photo", "image_url", "url", "file_url"))'
    in (ROOT / 'server' / 'zalo_bot.py').read_text(encoding='utf-8'),
)

# Stickers behave as before.
note = zalo_ingest(
    zalo_bot(stt_hears_question),
    FakeZaloDownloader(),
    zb.SK_STICKER,
    {'message_id': 's', 'chat': {'id': 'z'}},
)
check('a Zalo sticker still says there is no text to read', 'sticker' in note.lower())

# Bug: an empty body or an error page never reaches speech-to-text, and the note names the failing step.
stt_received = []


async def stt_should_not_run(data, name):
    stt_received.append(data)
    return {'ok': True, 'text': 'must not get here'}


empty_download = FakeZaloDownloader(b'')
note = zalo_ingest(zalo_bot(stt_should_not_run), empty_download, zb.SK_VOICE, zalo_voice())
check(
    'Zalo voice: an empty body is asked again, then the note says the download failed',
    empty_download.calls == 2 * (1 + len(zb.MEDIA_RETRY_WAITS))
    and 'could NOT download the recording' in note
    and 'not ready' in note,
)
html_page = FakeZaloDownloader(b'<html><body>403 Forbidden</body></html>', ctype='text/html')
note = zalo_ingest(zalo_bot(stt_should_not_run), html_page, zb.SK_VOICE, zalo_voice())
check(
    'Zalo voice: an HTML error page is named as such', 'error page instead of the recording' in note
)
plain_error = FakeZaloDownloader(b'Expired', ctype='text/plain')
note = zalo_ingest(zalo_bot(stt_should_not_run), plain_error, zb.SK_VOICE, zalo_voice())
check(
    'Zalo voice: a text/plain error body is refused too',
    'error page instead of the recording' in note,
)
note = zalo_ingest(
    zalo_bot(stt_should_not_run), FakeZaloDownloader(b'gone', status=404), zb.SK_VOICE, zalo_voice()
)
check(
    'Zalo voice: an HTTP error names the status',
    'could NOT download the recording' in note and 'HTTP 404' in note,
)
check('...and none of them reached speech-to-text', stt_received == [])
check('...nor claimed it was heard', stt.MARK_THOAI not in note)


# ------------------------------------------------------------------
# main.py: the wiring
# ------------------------------------------------------------------
check('the Telegram bot is given the listening function', 'stt_fn=_stt_nghe' in MAIN_SOURCE)
check('the Zalo bot is given it too (same Groq key)', MAIN_SOURCE.count('stt_fn=_stt_nghe') >= 2)
listen_body = MAIN_SOURCE.split('async def _stt_nghe(', 1)[1].split('\n\n\n', 1)[0]
check('the listening function reads the Groq key', 'get("groq_api_key")' in listen_body)
check(
    'the key is read WHEN CALLED (no bot restart after pasting it)',
    'cfgmod.read_settings()' in listen_body,
)
# The voice message tries every listener in turn (Groq first), see test_nghe_khong_can_groq.py.
check('it calls the stt module', 'stt.listen_any(' in listen_body and '{"groq": key' in listen_body)

if failures:
    raise SystemExit(f'\nFAIL - test_tin_thoai: {len(failures)} lỗi')
print('\nOK - test_tin_thoai: tất cả pass')
