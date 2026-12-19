"""Groq and OpenAI receive audio they accept: a Zalo voice message (bare ADTS AAC) becomes mp3.

    python tests/run.py stt_api_format      (no network: HTTP is faked, ffmpeg makes the sample clips)

Background: the bot replied that it could not hear a real Zalo voice message (type chat.voice,
an .aac file). OpenAI said "Unsupported file format aac" for the .aac name and "Audio file
might be corrupted or unsupported" once renamed to .m4a, since the file is raw AAC without a
container. Converted to mp3, the same audio came back as "Alo em nghe hiểu không?". The fix
lives in `stt._api_transcribe`, so Zalo, Telegram and the web chat all benefit.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import stt  # noqa: E402

failures = []


def check(label, passed, detail=''):
    shown = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


def prepare(data, name):
    """What _api_ready hands the vendor for these bytes and this file name."""
    return asyncio.run(stt._api_ready(data, name))


# ---- 1. Telling the format from the first bytes (no ffmpeg involved) ----
ADTS = bytes([0xFF, 0xF1, 0x50, 0x80, 0x02, 0x1F, 0xFC]) + b'\x00' * 40
MP3 = bytes([0xFF, 0xFB, 0x90, 0x64]) + b'\x00' * 40
ID3_HEADER = b'ID3\x04\x00\x00\x00\x00\x00\x00'
OGG = b'OggS\x00\x02' + b'\x00' * 30
M4A = b'\x00\x00\x00\x20ftypM4A ' + b'\x00' * 30
sniff = stt._sniff_audio

check(
    'CANARY: a bare ADTS AAC stream is recognised as .aac (what OpenAI refuses)',
    sniff(ADTS) == '.aac',
)
check('an MPEG audio frame is .mp3', sniff(MP3) == '.mp3')
check('an ID3 tag followed by an mp3 frame is .mp3', sniff(ID3_HEADER + MP3) == '.mp3')
check('an ID3 tag followed by ADTS is still .aac', sniff(ID3_HEADER + ADTS) == '.aac')
check('an mp4/m4a container is .m4a', sniff(M4A) == '.m4a')
check('a Telegram voice note is .ogg', sniff(OGG) == '.ogg')
check(
    'wav, flac, webm',
    sniff(b'RIFF\x00\x00\x00\x00WAVEfmt ') == '.wav'
    and sniff(b'fLaC\x00') == '.flac'
    and sniff(b'\x1aE\xdf\xa3\x00') == '.webm',
)
check('garbage is unknown', sniff(b'fake audio') == '' and sniff(b'') == '')

# A recognised format is passed through untouched; only a wrong extension is fixed, because
# the vendors go by the file name.
sent_bytes, sent_name = prepare(OGG, 'voice.ogg')
check(
    'a Telegram .ogg goes as is, same name',
    sent_bytes is OGG and sent_name == 'voice.ogg',
    sent_name,
)
sent_bytes, sent_name = prepare(OGG, 'voice.opus')
check(
    '.opus is an ogg name the vendors take: kept',
    sent_bytes is OGG and sent_name == 'voice.opus',
    sent_name,
)
sent_bytes, sent_name = prepare(M4A, 'voice0.aac')
check(
    'a real m4a under a wrong name goes as is, renamed .m4a',
    sent_bytes is M4A and sent_name == 'voice0.m4a',
    sent_name,
)
_payload, sent_name = prepare(OGG, '')
check('no name at all gets one from the format', sent_name == 'voice.ogg', sent_name)


# ---- 2. End to end: an ffmpeg-made ADTS clip reaches the vendor as mp3 ----
UPLOADS = []


HEARD = {'text': 'Alo em nghe hiểu không?'}


class RecordingClient:
    """Stands in for httpx.AsyncClient: keeps every upload and answers like a vendor would."""

    def __init__(self, *_args, **_kwargs):
        self.uploads = UPLOADS

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def post(self, url, headers=None, data=None, files=None, **_kwargs):
        self.uploads.append((url, data, files))
        return SimpleNamespace(status_code=200, json=lambda: HEARD)


def last_uploaded_file():
    return UPLOADS[-1][2]['file']


def make_adts_clip(folder):
    clip = folder / 'v.aac'
    tone = 'sine=frequency=300:duration=1'
    command = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', tone]
    command += ['-c:a', 'aac', '-f', 'adts', str(clip)]
    subprocess.run(command, check=True)
    return clip.read_bytes()


real_async_client = stt.httpx.AsyncClient
stt.httpx.AsyncClient = RecordingClient
try:
    if shutil.which('ffmpeg'):
        clip_dir = Path(tempfile.mkdtemp())
        clip = make_adts_clip(clip_dir)
        check('the sample really is bare ADTS', sniff(clip) == '.aac')
        for file_name, transcribe in (
            ('voice0.m4a', stt.openai_nghe),
            ('voice.aac', stt.groq_nghe),
        ):
            UPLOADS.clear()
            reply = asyncio.run(transcribe(clip, file_name, 'KEY'))
            uploaded_name, uploaded_body = last_uploaded_file() if UPLOADS else ('', b'')
            check(
                f'CANARY: a Zalo voice message named {file_name} reaches {transcribe.__name__} as mp3 and is heard',
                reply.get('ok')
                and uploaded_name.endswith('.mp3')
                and sniff(uploaded_body) == '.mp3',
                (uploaded_name, reply),
            )
        shutil.rmtree(clip_dir, ignore_errors=True)
    else:
        print('skip ffmpeg part: ffmpeg not installed')

    # With no working ffmpeg the file goes out as before; the vendor's own error is then the
    # most useful report.
    real_as_mp3 = stt._as_mp3

    async def conversion_unavailable(data, name):
        return b''

    stt._as_mp3 = conversion_unavailable
    UPLOADS.clear()
    asyncio.run(stt.openai_nghe(ADTS, 'voice0.m4a', 'KEY'))
    check(
        'no ffmpeg -> the original bytes and name go unchanged',
        UPLOADS and last_uploaded_file() == ('voice0.m4a', ADTS),
        last_uploaded_file()[0] if UPLOADS else '',
    )
    stt._as_mp3 = real_as_mp3
finally:
    stt.httpx.AsyncClient = real_async_client

check('no em dash in stt.py', chr(0x2014) not in (SERVER / 'stt.py').read_text(encoding='utf-8'))

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
