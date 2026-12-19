"""Telegram receives a Naota voice note as a real voice message.

Earlier the note left as an mp3 via sendAudio, so the chat showed a music track with a file name.
A note stored under `attachments/voice/` is now converted to Ogg Opus and posted with sendVoice,
which gives the waveform and the speed button. sendAudio stays as the fallback when ffmpeg yields
nothing or Telegram rejects voice messages, and every other audio file is still a music file.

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

TEXT_UNDER_NOTE = 'Nhắc anh dậy'
HZ = 48000
SKIP_SAMPLES = 312

failed = []


def check(label, passed, info=''):
    tail = f'  [{info}]' if info and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


class Answer:
    status_code = 200
    content = b'{}'

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class BotApiLog:
    """Keeps every Bot API request as (method, form, files); methods in `blocked` answer ok=false."""

    def __init__(self, blocked=()):
        self.calls = []
        self.blocked = set(blocked)

    async def post(self, url, json=None, data=None, files=None, **_):
        name = url.rsplit('/', 1)[-1]
        self.calls.append((name, dict(data or {}), files or {}))
        if name not in self.blocked:
            return Answer({'ok': True, 'result': {'message_id': len(self.calls)}})
        return Answer({'ok': False, 'description': 'Bad Request: VOICE_MESSAGES_FORBIDDEN'})

    def methods(self):
        return [name for name, _form, _files in self.calls]


def deliver(path, log, opus=None):
    """Run bot.send_file(path) against `log`. A non-None `opus` replaces the ffmpeg step: bytes
    are handed back as is, an exception is raised."""

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return log

        async def __aexit__(self, *args):
            return False

    async def stand_in(_path):
        if isinstance(opus, Exception):
            raise opus
        return opus

    bot = tb.TelegramBot('tok', '1', None)
    kept = tb.httpx.AsyncClient, voice_note.as_opus
    tb.httpx.AsyncClient = Session
    if opus is not None:
        voice_note.as_opus = stand_in
    try:
        return asyncio.run(bot.send_file(str(path), TEXT_UNDER_NOTE))
    finally:
        tb.httpx.AsyncClient, voice_note.as_opus = kept


def page(position: int, body: bytes) -> bytes:
    """A single Ogg page with the given granule position; the CRC is left at zero since only the
    header fields get parsed."""
    header = b'OggS' + bytes(2) + position.to_bytes(8, 'little', signed=True) + bytes(12)
    return header + bytes([1, len(body)]) + body


# Fake Ogg Opus: an OpusHead declaring a 312-sample pre-skip, then a last page 3 s past it.
HEAD = b'OpusHead' + bytes([1, 1]) + SKIP_SAMPLES.to_bytes(2, 'little')
HEAD += HZ.to_bytes(4, 'little') + bytes(3)
OPUS_BYTES = b''.join([page(0, HEAD), page(0, b'OpusTags'), page(3 * HZ + SKIP_SAMPLES, bytes(20))])

# A throwaway brain with one voice note and one song.
root = Path(tempfile.mkdtemp(prefix='tg-voice-'))
notes = root / 'attachments' / 'voice'
notes.mkdir(parents=True)
memo = notes / 'voice-20261208-070000-001.mp3'
memo.write_bytes(b'ID3fakeaudio')
(root / 'music').mkdir()
track = root / 'music' / 'song.mp3'
track.write_bytes(b'ID3fakesong')

# --- what counts as a voice note
check('mp3 under attachments/voice counts as a voice note', voice_note.is_voice_note(memo))
check('mp3 in any other folder does not', not voice_note.is_voice_note(track))
check(
    'voice-style name outside attachments/voice does not',
    not voice_note.is_voice_note(root / 'voice' / 'x.mp3'),
)
check(
    'the rel_path handed back by make() is accepted',
    voice_note.is_voice_note('attachments/voice/voice-1.mp3'),
)

# --- length taken from the Ogg pages
length = voice_note.opus_seconds(OPUS_BYTES)
check('length is final granule less pre-skip at 48 kHz', length == 3, length)
a_bit_over = page(0, HEAD) + page(HZ + SKIP_SAMPLES + 1, b'x')
check('a fraction of a second is rounded up', voice_note.opus_seconds(a_bit_over) == 2)
check('bytes that are not Ogg Opus have no length', voice_note.opus_seconds(b'ID3fakeaudio') == 0)
check('no bytes, no length', voice_note.opus_seconds(b'') == 0)

# --- the request Telegram gets
log = BotApiLog()
sent, error = deliver(memo, log, opus=OPUS_BYTES)
check(
    'a voice note is sent with sendVoice only',
    sent and log.methods() == ['sendVoice'],
    (sent, error, log.calls),
)
_, form, files = log.calls[0]
attached = files.get('voice', (None,))
check(
    'the message attaches the Opus bytes as an .ogg',
    attached[0].endswith('.ogg') and attached[1:3] == (OPUS_BYTES, 'audio/ogg'),
    files,
)
check(
    'chat, caption and duration are all on the message',
    (form.get('chat_id'), form.get('caption'), form.get('duration')) == ('1', TEXT_UNDER_NOTE, '3'),
    form,
)

fallbacks = [
    ('no ffmpeg: the mp3 is sent with sendAudio like before', memo, (), b'', ['sendAudio']),
    (
        'Opus conversion raises (temp folder full or locked): sendAudio still carries the mp3',
        memo,
        (),
        PermissionError('[WinError 32] voice.ogg is in use'),
        ['sendAudio'],
    ),
    (
        'voice messages rejected by the chat: sendAudio follows with the mp3',
        memo,
        ('sendVoice',),
        OPUS_BYTES,
        ['sendVoice', 'sendAudio'],
    ),
    ('other audio is still a music file', track, (), OPUS_BYTES, ['sendAudio']),
]
for label, target, blocked, opus, wanted in fallbacks:
    log = BotApiLog(blocked)
    sent, _ = deliver(target, log, opus=opus)
    check(label, sent and log.methods() == wanted, log.calls)


# --- the real ffmpeg conversion, run only where ffmpeg has libopus (the Docker image and
# install.sh ship it)
def have_encoders():
    if shutil.which('ffmpeg') is None:
        return False
    listing = subprocess.run(
        ['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True
    )
    # The sample mp3 below needs libmp3lame as well.
    return all(name in listing.stdout for name in ('libopus', 'libmp3lame'))


if not have_encoders():
    print(
        'skip ffmpeg with libopus and libmp3lame not installed: the real conversion is not exercised here'
    )
else:
    beep = notes / 'voice-real.mp3'
    make_beep = ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'lavfi']
    make_beep += ['-i', 'sine=frequency=440:duration=2.5', '-c:a', 'libmp3lame', '-b:a', '64k']
    subprocess.run([*make_beep, str(beep)], check=True)
    opus = asyncio.run(voice_note.as_opus(beep))
    check(
        'ffmpeg produces Ogg Opus from the note',
        opus[:4] == b'OggS' and b'OpusHead' in opus,
        opus[:16],
    )
    measured = voice_note.opus_seconds(opus)
    check('the measured length is 3 s (2.5 s rounded up)', measured == 3, measured)
    check(
        'an unreadable file yields no Opus, leaving the mp3 path in charge',
        asyncio.run(voice_note.as_opus(memo)) == b'',
    )


def broken_temp_dir(*args, **kwargs):
    raise PermissionError('[WinError 32] the temp folder is locked')


original_temp_dir = tempfile.TemporaryDirectory
tempfile.TemporaryDirectory = broken_temp_dir
try:
    check(
        'a failing temp folder never makes the encoder raise',
        voice_note._encode_opus(str(memo)) == b'' or shutil.which('ffmpeg') is None,
    )
finally:
    tempfile.TemporaryDirectory = original_temp_dir

shutil.rmtree(root, ignore_errors=True)

# --- house rule: no em or en dash in these sources
for rel in ('server/voice_note.py', 'server/telegram_bot.py'):
    body = (ROOT / rel).read_text(encoding='utf-8')
    check(f'{rel} has no long dash', not {chr(0x2014), chr(0x2013)} & set(body))
own = 'tests/python/test_telegram_voice_message.py'
body = (ROOT / own).read_text(encoding='utf-8')
check(f'{own} has no long dash', not {chr(0x2014), chr(0x2013)} & set(body))

print()
print('FAIL' if failed else 'PASS', f'({len(failed)} failed)')
sys.exit(1 if failed else 0)
