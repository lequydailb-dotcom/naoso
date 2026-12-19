"""Voice notes: NAOSO speaks a short message and attaches the recording to its answer.

Borrowed from OpenMausBot's voice notes. Some answers are better heard than read: a morning
summary to play while driving, a reminder read out to someone at home. The tool
`naota_voice_note` (bundled plugin `voice-note`) turns a short text into an mp3 under the brain's
`attachments/voice/` and the answer embeds it. The dashboard draws an audio player
(chat-render.js); Telegram and the other channels send the file. The text itself stays as the
visible caption, so the chat can still be read and searched without playing anything.

Speech comes from Edge TTS (free, the app's default voice engine), with the voice chosen from the
language of the text unless one is named. Notes are capped at MAX_CHARS characters, the same
limit OpenMausBot uses.

When ElevenLabs is the selected voice (Settings > Voice) it speaks the note too, so NAOSO sounds
the same in a note as in chat. If ElevenLabs fails (quota, revoked key) the note falls back to
Edge instead of not being made at all.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

MAX_CHARS = 1000
VI_VOICE = 'vi-VN-HoaiMyNeural'
DEFAULT_VOICE = 'en-US-EmmaMultilingualNeural'
DEFAULT_RATE = '+0%'
_VIETNAMESE_LETTERS = re.compile(r'[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]', re.I)
_EDGE_VOICE_NAME = re.compile(r'^[a-z]{2,3}-[A-Z]{2}-[A-Za-z]+Neural$')
_EDGE_RATE = re.compile(r'^[+-]\d{1,3}%$')
# Markdown removed before speaking, applied in this order: (pattern, replacement, flags).
_UNSPOKEN = (
    (r'```.*?```', ' ', re.S),
    (r'!\[[^\]]*\]\([^)]*\)', ' ', 0),
    (r'\[([^\]]+)\]\([^)]*\)', r'\1', 0),
    (r'[*_`#>|]+', ' ', 0),
    (r'https?://\S+', ' ', 0),
)


def valid_edge_voice(voice) -> bool:
    """An Edge voice name, or "auto" (follow the language of the text)."""
    name = str(voice or '').strip()
    return name == 'auto' or _EDGE_VOICE_NAME.match(name) is not None


def _english(text: str) -> bool:
    """An English note that mentions a Vietnamese page or person is still English."""
    try:
        import phien_am

        return phien_am.is_english_text(text)
    except Exception:
        return False


def pick_voice(text: str, voice: str = '', chosen: str = '') -> str:
    """The voice the tool named; else the owner's Edge voice from Settings fitted to the note's
    language (Vietnamese read by a Vietnamese voice, English by an English-speaking voice of the
    same gender as the one picked, see phien_am.speech_plan). Nothing picked, or "auto": the
    default for the language."""
    named = str(voice or '').strip()
    if named and _EDGE_VOICE_NAME.match(named):
        return named
    preferred = str(chosen or '').strip()
    if preferred != 'auto' and _EDGE_VOICE_NAME.match(preferred):
        try:
            import phien_am

            return phien_am.speech_plan(text, preferred)[1]
        except Exception:
            return preferred
    if _VIETNAMESE_LETTERS.search(text or '') and not _english(text):
        return VI_VOICE
    return os.getenv('TTS_VOICE', '') or DEFAULT_VOICE


def spoken(text: str) -> str:
    """What the voice reads: markdown syntax and links removed, the words kept."""
    cleaned = str(text or '')
    for pattern, replacement, flags in _UNSPOKEN:
        cleaned = re.sub(pattern, replacement, cleaned, flags=flags)
    return ' '.join(cleaned.split())


def _store_audio(vault_root: str, audio: bytes) -> str:
    """Write the recording atomically into attachments/voice/ and return its file name."""
    folder = Path(vault_root) / 'attachments' / 'voice'
    folder.mkdir(parents=True, exist_ok=True)
    file_name = f'{time.strftime("voice-%Y%m%d-%H%M%S")}-{os.getpid() % 1000:03d}.mp3'
    final = folder / file_name
    staging = final.with_suffix('.tmp')
    staging.write_bytes(audio)
    os.replace(staging, final)
    try:
        final.chmod(0o600)
    except OSError:
        pass
    return file_name


def _failure(message: str) -> dict:
    return {'ok': False, 'error': message}


async def make(vault_root: str, text: str, voice: str = '', synth=None) -> dict:
    """{ok, rel_path, voice, chars} or {ok: False, error}. `synth(text, voice) -> bytes` can be
    injected by tests; by default the selected engine (Edge unless ElevenLabs) speaks."""
    if not vault_root:
        return _failure('no brain for this turn')
    words = spoken(text)
    if not words:
        return _failure('empty text')
    if len(words) > MAX_CHARS:
        return _failure(f'text longer than {MAX_CHARS} characters; shorten it')
    speaker = pick_voice(words, voice, _chosen_edge_voice())
    engine = _chosen_synth() if synth is None else synth
    try:
        audio = await engine(words, speaker)
    except Exception as error:  # noqa: BLE001
        return _failure(f'{type(error).__name__}: {error}')
    if not audio:
        return _failure('the voice engine returned no audio')
    file_name = _store_audio(vault_root, audio)
    return {
        'ok': True,
        'rel_path': f'attachments/voice/{file_name}',
        'voice': speaker,
        'chars': len(words),
    }


# ---- Telegram voice messages ----
# Telegram shows a file as a voice message (waveform, playback speed, "Voice message" in the
# notification) only when it comes through sendVoice as Ogg Opus. An mp3 sent through sendAudio
# showed up as a music track with a file name, so a note read aloud looked like a downloaded song
# instead of a message from NAOSO

OPUS_RATE = 48000  # Ogg Opus granule positions always count 48 kHz samples, whatever the input
OPUS_TIMEOUT_S = 60




def _ffmpeg_opus_args(source: str, target: str) -> list:
    return [
        'ffmpeg',
        '-nostdin',
        '-v',
        'error',
        '-y',
        '-i',
        source,
        '-vn',
        '-map_metadata',
        '-1',
        '-ac',
        '1',
        '-ar',
        str(OPUS_RATE),
        '-c:a',
        'libopus',
        '-b:a',
        '32k',
        '-application',
        'voip',
        target,
    ]








def _voice_settings() -> dict:
    """The `voice` block of Settings (raises when Settings cannot be read)."""
    import config as cfgmod

    return (cfgmod.read_settings() or {}).get('voice') or {}


# ---- Telegram voice messages ----
# Telegram shows a file as a voice message (waveform, playback speed, "Voice message" in the notification) only when it
# arrives through sendVoice as Ogg Opus. The mp3 sent through sendAudio landed as a music track with a file name, so a
# note read aloud looked like a downloaded song rather than a message from NAOSO

OPUS_RATE = 48000       # Ogg Opus granule positions always count 48 kHz samples, whatever the input rate
OPUS_TIMEOUT_S = 60


def is_voice_note(path) -> bool:
    """Whether `path` is a note `make` wrote: an mp3 in a brain's attachments/voice/. Other audio (a song, a podcast
    the owner asked for) keeps going out as a music file."""
    p = Path(str(path or ""))
    return p.suffix.lower() == ".mp3" and p.parent.name == "voice" and p.parent.parent.name == "attachments"


def _encode_opus(src: str) -> bytes:
    """Blocking: `src` re-encoded by ffmpeg as mono Ogg Opus, b"" when ffmpeg is missing, lacks libopus or fails.

    Never raises: the temp folder can be full, read-only, or (Windows) locked by an antivirus during cleanup, and any
    of those must leave the caller free to send the mp3 instead of losing the note."""
    import shutil
    import subprocess
    import tempfile
    import winproc
    if not shutil.which("ffmpeg"):
        return b""
    try:
        with tempfile.TemporaryDirectory(prefix="naota-voice-", ignore_cleanup_errors=True) as d:
            dst = os.path.join(d, "voice.ogg")
            r = subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-vn", "-map_metadata", "-1", "-ac", "1",
                 "-ar", str(OPUS_RATE), "-c:a", "libopus", "-b:a", "32k", "-application", "voip", dst],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=OPUS_TIMEOUT_S, creationflags=winproc.no_window())
            if r.returncode != 0 or not os.path.exists(dst):
                return b""
            with open(dst, "rb") as f:
                return f.read()
    except Exception as e:  # noqa: BLE001 - the caller falls back to the mp3
        import sys
        print(f"[voice note] Opus encoding failed: {type(e).__name__}: {e}", file=sys.stderr)
        return b""


async def as_opus(path) -> bytes:
    """The voice note at `path` as Ogg Opus, b"" when it cannot be made. ffmpeg runs in a worker thread so the event
    loop (every page, chat and bot) never waits on it."""
    import asyncio
    return await asyncio.to_thread(_encode_opus, str(path))


def opus_seconds(data: bytes) -> int:
    """Whole seconds of an Ogg Opus stream: the granule position of its last page minus the pre-skip in its OpusHead,
    at 48 kHz, rounded up. 0 when the bytes are not Ogg Opus, so the caller leaves the duration out."""
    head = data.find(b"OpusHead")
    last = data.rfind(b"OggS")
    if head < 0 or last < 0 or len(data) < head + 12 or len(data) < last + 14:
        return 0
    granule = int.from_bytes(data[last + 6:last + 14], "little", signed=True)
    samples = granule - int.from_bytes(data[head + 10:head + 12], "little")
    if samples <= 0:
        return 0
    return -(-samples // OPUS_RATE)


def _chosen_edge_voice() -> str:
    """The Edge voice picked in Settings > Voice, "" when none or unreadable."""
    try:
        return str(_voice_settings().get('edge_voice') or '')
    except Exception:  # noqa: BLE001
        return ''




_RATE_RE = re.compile(r"^[+-]\d{1,3}%$")

def chosen_rate() -> str:
    """The Edge speaking rate in settings `voice.rate` ("+50%"), DEFAULT_RATE when unset or not in Edge's
    "+N%" / "-N%" form: a bad value would make Edge refuse the note."""
    try:
        import config as cfgmod
        rate = str(((cfgmod.read_settings() or {}).get("voice") or {}).get("rate") or "").strip()
    except Exception:  # noqa: BLE001
        return DEFAULT_RATE
    return rate if _RATE_RE.match(rate) else DEFAULT_RATE


def _chosen_synth():
    """ElevenLabs when it is the selected voice and has a key, otherwise Edge."""
    try:
        import config as cfgmod
        import tts_eleven

        settings = cfgmod.read_settings()
        use_eleven = tts_eleven.chosen(settings)
    except Exception:  # noqa: BLE001
        return _edge
    if not use_eleven:
        return _edge

    async def eleven_with_edge_fallback(text: str, voice: str) -> bytes:
        try:
            return await tts_eleven.synth(text, settings)
        except Exception as error:  # noqa: BLE001
            import sys

            print(
                f'[voice note] ElevenLabs failed ({type(error).__name__}), using Edge',
                file=sys.stderr,
            )
            return await _edge(text, voice)

    return eleven_with_edge_fallback


async def _edge(text: str, voice: str) -> bytes:
    import edge_tts  # lazy: optional feature, kept off the startup path (see test_khoi_dong_nhe)

    try:
        import phien_am

        text, voice = phien_am.speech_plan(text, voice)
    except Exception:
        pass
    pieces = []
    async for chunk in edge_tts.Communicate(text, voice, rate=chosen_rate()).stream():
        if chunk.get('type') == 'audio':
            pieces.append(chunk.get('data') or b'')
    return b''.join(pieces)
