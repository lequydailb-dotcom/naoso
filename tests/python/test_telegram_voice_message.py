"""A Naota voice note arrives on Telegram as a genuine voice message.

It used to go out as an mp3 through sendAudio, and Telegram showed a music track with a file
name. Now a note from `attachments/voice/` is re-encoded to Ogg Opus and sent with sendVoice
(waveform, speed button). It falls back to sendAudio when ffmpeg cannot produce the file or
Telegram refuses voice messages. Any other audio is still sent as a music file.

    python tests/run.py telegram_voice_message
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import telegram_bot as tb  # noqa: E402
import voice_note  # noqa: E402

CAPTION = 'Nhắc anh dậy'
SAMPLE_RATE = 48000
PRE_SKIP = 312

failures = []


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


class FakeReply:
    def __init__(self, body):
        self.body = body
        self.status_code = 200
        self.content = b'{}'

    def json(self):
        return self.body


class RecordingBotApi:
    """Logs each Bot API call as (method, form, files). Methods named in `refuse` get ok=false."""

    def __init__(self, refuse=()):
        self.calls = []
        self.refuse = set(refuse)

    async def post(self, url, json=None, data=None, files=None, **_):
        method = url.rsplit('/', 1)[-1]
        self.calls.append((method, dict(data or {}), files or {}))
        if method in self.refuse:
            return FakeReply({'ok': False, 'description': 'Bad Request: VOICE_MESSAGES_FORBIDDEN'})
        return FakeReply({'ok': True, 'result': {'message_id': len(self.calls)}})

    def methods(self):
        return [call[0] for call in self.calls]


def send_through(path, api, opus=None):
    """Call bot.send_file(path) with `api` as the HTTP client. When `opus` is given it stands in
    for the ffmpeg step: bytes are returned, an exception is raised."""
    bot = tb.TelegramBot('tok', '1', None)
    saved_client = tb.httpx.AsyncClient
    saved_as_opus = voice_note.as_opus

    class ClientReturningApi:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return api

        async def __aexit__(self, *a):
            return False

    async def fake_as_opus(_path):
        if isinstance(opus, Exception):
            raise opus
        return opus

    tb.httpx.AsyncClient = ClientReturningApi
    if opus is not None:
        voice_note.as_opus = fake_as_opus
    try:
        return asyncio.run(bot.send_file(str(path), CAPTION))
    finally:
        tb.httpx.AsyncClient = saved_client
        voice_note.as_opus = saved_as_opus


def ogg_page(granule: int, payload: bytes) -> bytes:
    """One Ogg page at the given granule position. The checksum stays zero because only the header
    fields are ever read."""
    capture = b'OggS'
    version_and_flags = b'\x00\x00'
    serial_sequence_checksum = b'\x00' * 12
    segment_table = b'\x01' + bytes([len(payload)])
    return (
        capture
        + version_and_flags
        + granule.to_bytes(8, 'little', signed=True)
        + serial_sequence_checksum
        + segment_table
        + payload
    )


# A pretend Ogg Opus stream: an OpusHead with a pre-skip of 312, then a final page 3 s plus the
# pre-skip in.
OPUS_HEAD = (
    b'OpusHead'
    + b'\x01\x01'
    + PRE_SKIP.to_bytes(2, 'little')
    + SAMPLE_RATE.to_bytes(4, 'little')
    + b'\x00\x00\x00'
)
FAKE_OPUS = (
    ogg_page(0, OPUS_HEAD)
    + ogg_page(0, b'OpusTags')
    + ogg_page(3 * SAMPLE_RATE + PRE_SKIP, b'\x00' * 20)
)

# The brain folder: one voice note and one ordinary song.
brain = Path(tempfile.mkdtemp(prefix='tg-voice-'))
voice_dir = brain / 'attachments' / 'voice'
voice_dir.mkdir(parents=True)
note = voice_dir / 'voice-20261208-070000-001.mp3'
note.write_bytes(b'ID3fakeaudio')
(brain / 'music').mkdir()
song = brain / 'music' / 'song.mp3'
song.write_bytes(b'ID3fakesong')

# Which files count as a voice note
check('an mp3 inside attachments/voice is a voice note', voice_note.is_voice_note(note))
check('an mp3 anywhere else is not', not voice_note.is_voice_note(song))
check(
    'a note-like name outside attachments/voice is not',
    not voice_note.is_voice_note(brain / 'voice' / 'x.mp3'),
)
check(
    'the rel_path that make() returns is recognised',
    voice_note.is_voice_note('attachments/voice/voice-1.mp3'),
)

# Duration read from the Ogg pages
seconds = voice_note.opus_seconds(FAKE_OPUS)
check('duration = last granule minus pre-skip, at 48 kHz', seconds == 3, seconds)
just_over_one_second = ogg_page(0, OPUS_HEAD) + ogg_page(SAMPLE_RATE + PRE_SKIP + 1, b'x')
check('a partial second rounds up', voice_note.opus_seconds(just_over_one_second) == 2)
check('not Ogg Opus: no duration', voice_note.opus_seconds(b'ID3fakeaudio') == 0)
check('empty bytes: no duration', voice_note.opus_seconds(b'') == 0)

# What reaches Telegram
api = RecordingBotApi()
sent, error = send_through(note, api, opus=FAKE_OPUS)
check(
    'a voice note goes out with sendVoice and nothing else',
    sent and api.methods() == ['sendVoice'],
    (sent, error, api.calls),
)
_, form, files = api.calls[0]
voice_file = files.get('voice', (None,))
check(
    'the voice message carries the Opus bytes as an .ogg file',
    voice_file[0].endswith('.ogg')
    and files['voice'][1] == FAKE_OPUS
    and files['voice'][2] == 'audio/ogg',
    files,
)
check(
    'the voice message keeps chat, caption and duration',
    form.get('chat_id') == '1' and form.get('caption') == CAPTION and form.get('duration') == '3',
    form,
)

FALLBACK_CASES = (
    ('without ffmpeg the mp3 goes with sendAudio as before', note, set(), b'', ['sendAudio']),
    (
        'the Opus step raising (temp folder locked or full): the mp3 still goes with sendAudio',
        note,
        set(),
        PermissionError('[WinError 32] voice.ogg is in use'),
        ['sendAudio'],
    ),
    (
        'voice message refused (voice messages turned off): the mp3 follows with sendAudio',
        note,
        {'sendVoice'},
        FAKE_OPUS,
        ['sendVoice', 'sendAudio'],
    ),
    ('any other audio stays a music file', song, set(), FAKE_OPUS, ['sendAudio']),
)
for label, path, refused, opus_result, expected_methods in FALLBACK_CASES:
    api = RecordingBotApi(refuse=refused)
    sent, _ = send_through(path, api, opus=opus_result)
    check(label, sent and api.methods() == expected_methods, api.calls)


# The real ffmpeg step, wherever ffmpeg with libopus is installed (the Docker image and
# install.sh both install it).
def ffmpeg_can_encode():
    if not shutil.which('ffmpeg'):
        return False
    encoders = subprocess.run(
        ['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True
    ).stdout
    # libmp3lame is needed to build the sample mp3 below.
    return 'libopus' in encoders and 'libmp3lame' in encoders


if ffmpeg_can_encode():
    tone = voice_dir / 'voice-real.mp3'
    tone_args = (
        '-nostdin -v error -y -f lavfi -i sine=frequency=440:duration=2.5 -c:a libmp3lame -b:a 64k'
    )
    subprocess.run(['ffmpeg', *tone_args.split(), str(tone)], check=True)
    encoded = asyncio.run(voice_note.as_opus(tone))
    check(
        'ffmpeg turns the note into Ogg Opus',
        encoded.startswith(b'OggS') and b'OpusHead' in encoded,
        encoded[:16],
    )
    check(
        'its duration reads back as 3 s (2.5 s rounded up)',
        voice_note.opus_seconds(encoded) == 3,
        voice_note.opus_seconds(encoded),
    )
    check(
        'a file ffmpeg cannot read gives no Opus, so the mp3 path takes over',
        asyncio.run(voice_note.as_opus(note)) == b'',
    )
else:
    print(
        'skip ffmpeg with libopus and libmp3lame not installed: the real conversion is not exercised here'
    )


def locked_temp_dir(*a, **k):
    raise PermissionError('[WinError 32] the temp folder is locked')


real_temp_dir = tempfile.TemporaryDirectory
tempfile.TemporaryDirectory = locked_temp_dir
try:
    check(
        'the encoder itself never raises when the temp folder fails',
        voice_note._encode_opus(str(note)) == b'' or not shutil.which('ffmpeg'),
    )
finally:
    tempfile.TemporaryDirectory = real_temp_dir

shutil.rmtree(brain, ignore_errors=True)

# House rule on the sources: no em or en dash.
for relative in (
    'server/voice_note.py',
    'server/telegram_bot.py',
    'tests/python/test_telegram_voice_message.py',
):
    text = (ROOT / relative).read_text(encoding='utf-8')
    check(f'{relative} has no long dash', chr(0x2014) not in text and chr(0x2013) not in text)

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
sys.exit(1 if failures else 0)
