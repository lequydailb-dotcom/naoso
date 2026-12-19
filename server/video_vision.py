"""Turn a video a customer sends into something the bot's model can take in.

Why: at a phone-repair shop on personal Zalo a customer filmed the broken machine, the bot
replied "em chưa xem được video" twice, and the customer gave up and phoned. None of the model
brains Naota runs accepts video, and before this module the video message did not even reach
the bot's turn.

What the bot receives instead, and what it is TOLD it received:
  - `FRAMES` stills spread evenly across the clip (cut with ffmpeg), passed as images on the
    same path as a photo (`chatbot_runtime.anh_cho_bot`), so any brain that sees photos sees
    the video;
  - the words spoken in the clip when a speech-to-text key is set (`transcribe`, the same Groq
    Whisper used for voice messages), since a customer filming a fault often explains it aloud;
  - one note stating exactly that: stills only, the clip length, and whether the sound was
    heard. A brain that cannot take images still gets the honest "you cannot see this video"
    label, never a guess.

Safety: the link comes from a chat message, so it is downloaded with the pinned-IP, size-capped
downloader used for Zalo files (`zalo_attachments.fetch_file`); the clip is deleted as soon as
the stills are cut, and ffmpeg only ever reads that local file. Results are cached per link, so
a follow-up message about the same video does not download it again.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import winproc

FRAMES = 4  # equals vision_input.MAX_IMAGES: a turn never carries more images than that
MAX_VIDEO_BYTES = 60 << 20  # 60 MB
FRAME_SIDE = 1024  # long side of a still; enough to read a label or an error screen
FFMPEG_TIMEOUT = 60  # seconds allowed for one ffmpeg/ffprobe call
# Longer clips skip speech-to-text (cost, and Groq's upload size cap).
MAX_TRANSCRIBE_SECONDS = 600
CACHE_SECONDS = 60 * 60  # one hour
# link -> {"ts", "frames", "duration", "speech", "heard", "why"}
_CACHE: dict[str, dict] = {}
# link -> the lock held while that link is being processed
_BUSY: dict[str, asyncio.Lock] = {}

Transcribe = Callable[[bytes, str], Awaitable[dict]]  # (audio, file name) -> {"ok", "text"}

# Fixed parts of each ffmpeg/ffprobe call; none of them contains a space.
_PROBE_ARGS = 'ffprobe -v error -show_entries format=duration:stream=codec_type,duration -of json'
_COUNT_ARGS = (
    'ffprobe -v error -count_packets -select_streams v:0 '
    '-show_entries stream=nb_read_packets,avg_frame_rate,r_frame_rate -of json'
)
_FFMPEG_QUIET = 'ffmpeg -nostdin -v error -y'
_SOUND_ARGS = '-vn -ac 1 -ar 16000 -b:a 32k'
# Shrink the long side to FRAME_SIDE at most; the short side follows, kept even.
_SCALE = (
    f"scale='if(gt(iw,ih),min({FRAME_SIDE},iw),-2)'" f":'if(gt(iw,ih),-2,min({FRAME_SIDE},ih))'"
)

# Reasons shown to the model when nothing could be seen (kept in Vietnamese: the bot speaks it).
_NO_LINK = 'tin video không kèm link tải'
_NO_FFMPEG = 'máy chủ Naota chưa cài ffmpeg'
_NO_FILE = 'không thấy file video đã tải về'
_NOT_VIDEO = 'file tải về không phải video đọc được'
_NO_FRAMES = 'không cắt được khung hình nào từ video'


def _empty_result() -> dict:
    return {'frames': [], 'duration': 0.0, 'speech': '', 'heard': False, 'why': ''}


def _failed(why: str) -> dict:
    result = _empty_result()
    result['why'] = why
    return result


def available() -> bool:
    """ffmpeg and ffprobe on PATH (install.sh and the Docker image install both)."""
    return all(shutil.which(tool) for tool in ('ffmpeg', 'ffprobe'))


_TIMED_OUT = (-1, b'', 'timeout')


async def _run(*args: str, timeout: float = FFMPEG_TIMEOUT) -> tuple[int, bytes, str]:
    """Run one ffmpeg/ffprobe call: (exit code, stdout bytes, tail of stderr). Killed on timeout."""
    pipe = asyncio.subprocess.PIPE
    spawn = {'stdin': asyncio.subprocess.DEVNULL, 'stdout': pipe, 'stderr': pipe}
    process = await asyncio.create_subprocess_exec(*args, **spawn, **winproc.kwargs_no_window())
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return _TIMED_OUT
    return process.returncode, out, err.decode('utf-8', 'replace')[-300:]


def _json_of(output: bytes) -> dict:
    """ffprobe's JSON answer; {} when it printed nothing readable."""
    text = output.decode('utf-8', 'replace') or '{}'
    try:
        return json.loads(text)
    except ValueError:
        return {}


def _number(value) -> float | None:
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _seconds(value) -> float:
    """A duration as ffprobe printed it ("5.000000", missing, "N/A"); 0 when unusable."""
    seconds = _number(value or 0)
    return 0.0 if seconds is None else max(0.0, seconds)


async def probe(path: Path) -> dict:
    """{"duration": seconds or 0 when unknown, "video": has a picture stream, "audio": has sound}.

    Some phone clips have no container duration (`format.duration` missing or 0) while their
    streams do. Taking 0 then meant a single still at 0:00, the thumbnail, passed off as "the
    video". So the longest stream duration is the fallback, and after that the packet count
    divided by the frame rate (`_counted_duration`).
    """
    code, output, _stderr = await _run(*_PROBE_ARGS.split(), str(path))
    if code:
        return dict(duration=0.0, video=False, audio=False)
    parsed = _json_of(output)
    streams = [stream for stream in parsed.get('streams') or [] if isinstance(stream, dict)]
    kinds = {str(stream.get('codec_type') or '') for stream in streams}
    has_video = 'video' in kinds
    length = _seconds((parsed.get('format') or {}).get('duration'))
    if length <= 0:
        length = max((_seconds(stream.get('duration')) for stream in streams), default=0.0)
    if length <= 0 and has_video:
        length = await _counted_duration(path)
    return {'duration': length, 'video': has_video, 'audio': 'audio' in kinds}


def _rate(text) -> float:
    """Frames per second from an ffprobe rate such as "30000/1001" or "25"; 0 when unusable."""
    top, _slash, bottom = str(text or '').partition('/')
    over, under = _number(top), _number(bottom or 1)
    if over is None or not under:
        return 0.0
    fps = over / under
    return fps if 0 < fps < 1000 else 0.0


async def _counted_duration(path: Path) -> float:
    """Clip length from the video packet count and frame rate.

    The last resort when neither the container nor any stream states a duration (some WebM/MKV
    files and streamed recordings). It reads the whole file, which is why it runs only then.
    """
    code, output, _stderr = await _run(*_COUNT_ARGS.split(), str(path))
    packets, fps = 0, 0.0
    if not code:
        try:
            first = (_json_of(output).get('streams') or [{}])[0]
            packets = int(first.get('nb_read_packets') or 0)
            fps = _rate(first.get('avg_frame_rate')) or _rate(first.get('r_frame_rate'))
        except (AttributeError, IndexError, TypeError, ValueError):
            packets = 0
    return round(packets / fps, 2) if fps and packets > 0 else 0.0


def frame_times(duration: float, n: int = FRAMES) -> list[float]:
    """When to cut `n` stills: evenly spread, never at the very first or last instant (those are
    often black or blurred)."""
    if not duration <= 0:
        count = max(1, int(n))
        return [round(duration * (slot + 0.5) / count, 2) for slot in range(count)]
    return [0.0]


def clock(seconds: float) -> str:
    whole = int(round(max(0.0, float(seconds))))
    minutes, rest = divmod(whole, 60)
    return f'{minutes}:{rest:02d}'


async def cut_frames(video: Path, dest: Path, stem: str, duration: float) -> list[tuple]:
    """[(path, second)] of the stills cut from `video` into `dest`, in time order. A still that
    could not be cut is skipped."""
    stills = []
    for number, moment in enumerate(frame_times(duration), start=1):
        still = dest / f'{stem}_f{number}.jpg'
        command = [*_FFMPEG_QUIET.split(), '-ss', str(moment), '-i', str(video)]
        command += ['-frames:v', '1', '-vf', _SCALE, '-q:v', '4', str(still)]
        code, _stdout, _stderr = await _run(*command)
        if not code and still.exists() and still.stat().st_size > 0:
            stills.append((still, moment))
            continue
        still.unlink(missing_ok=True)
    return stills


async def sound_of(video: Path, dest: Path, stem: str) -> bytes | None:
    """The clip's sound as a small mono mp3 (all speech-to-text needs), or None."""
    track = dest / f'{stem}_audio.mp3'
    command = [*_FFMPEG_QUIET.split(), '-i', str(video), *_SOUND_ARGS.split(), str(track)]
    try:
        code, _stdout, _stderr = await _run(*command)
        sound = track.read_bytes() if not code and track.exists() else b''
    finally:
        track.unlink(missing_ok=True)
    return sound or None


def _still_cached(url: str):
    """The cached result for `url` while every still it names is still on disk, else None."""
    entry = _CACHE.get(url)
    if entry and all(Path(still).exists() for still, _moment in entry['frames']):
        return entry
    return None


async def look(url: str, dest: Path, msg_id: str, transcribe: Transcribe | None = None) -> dict:
    """Stills (and speech) of the video at `url`, saved in `dest`; cached per link for
    `CACHE_SECONDS`.

    Returns {"frames": [(path, second)], "duration", "speech": text or "", "heard": the sound was
    transcribed, "why": why nothing can be shown ("" on success)}. A bad video or link never
    raises.
    """
    link = str(url or '').strip()
    oldest = time.time() - CACHE_SECONDS
    for key in [key for key, entry in _CACHE.items() if entry['ts'] < oldest]:
        _CACHE.pop(key, None)
    ready = _still_cached(link)
    if ready:
        return ready
    async with _BUSY.setdefault(link, asyncio.Lock()):
        # Another message may have finished the same link while this one waited.
        ready = _still_cached(link)
        if ready:
            return ready
        result = await _look(link, Path(dest), msg_id, transcribe)
        if result['frames']:
            _CACHE[link] = dict(result, ts=time.time())
        _BUSY.pop(link, None)
        return result


def _stem_for(msg_id: str) -> str:
    """File name stem for this message's stills: its id made path-safe, or the clock."""
    from image_vision import SAFE_PART

    safe_id = SAFE_PART.sub('_', str(msg_id or ''))[:40]
    return 'video_' + (safe_id or str(int(time.time())))


def _blocker(have_input: bool, missing_input: str) -> str:
    """Why work cannot start ("" when it can): the input first, then the ffmpeg tools."""
    if not have_input:
        return missing_input
    return '' if available() else _NO_FFMPEG


async def _look(link: str, dest: Path, msg_id: str, transcribe: Transcribe | None) -> dict:
    blocked = _blocker(bool(link), _NO_LINK)
    if blocked:
        return _failed(blocked)
    from zalo_attachments import fetch_file

    stem = _stem_for(msg_id)
    saved, why = await fetch_file({'url': link, 'name': f'{stem}.mp4'}, dest, MAX_VIDEO_BYTES)
    clip = Path(saved) if saved else None
    if clip is None:
        return _failed('không tải được video: ' + why)
    try:
        return await _frames_of(clip, dest, stem, transcribe)
    finally:
        clip.unlink(missing_ok=True)


async def look_file(path, dest: Path, msg_id: str, transcribe: Transcribe | None = None) -> dict:
    """`look` for a video a gateway already saved on disk; same result shape.

    Telegram (2026-11-20): its file links carry the bot token, so the gateway downloads the clip
    instead of passing the link around. The file stays where it is, in the bot brain's inbox with
    every other file the customer sent.
    """
    clip = Path(str(path or ''))
    blocked = _blocker(clip.is_file(), _NO_FILE)
    if blocked:
        return _failed(blocked)
    return await _frames_of(clip, Path(dest), _stem_for(msg_id), transcribe)


async def _speech_of(clip: Path, dest: Path, stem: str, transcribe: Transcribe) -> dict | None:
    """What speech-to-text heard in the clip; None when the clip had no sound to send."""
    sound = await sound_of(clip, dest, stem)
    if not sound:
        return None
    try:
        return await transcribe(sound, stem + '.mp3')
    except Exception as error:  # noqa: BLE001 - no speech is fine, the stills still go through
        print(f'[video] speech-to-text failed: {type(error).__name__}', file=sys.stderr)
        return {'ok': False}


async def _frames_of(clip: Path, dest: Path, stem: str, transcribe: Transcribe | None) -> dict:
    """The stills and speech of one local clip, in the `look` result shape. Never raises."""
    result = _empty_result()
    try:
        info = await probe(clip)
        if not info.get('video'):
            result.update(why=_NOT_VIDEO)
            return result
        length = result['duration'] = info['duration']
        stills = result['frames'] = await cut_frames(clip, dest, stem, length)
        if not stills:
            result.update(why=_NO_FRAMES)
            return result
        wants_speech = info['audio'] and transcribe and length <= MAX_TRANSCRIBE_SECONDS
        heard = await _speech_of(clip, dest, stem, transcribe) if wants_speech else None
        if heard and heard.get('ok'):
            spoken = str(heard.get('text') or '').strip()
            result.update(heard=True, speech=spoken[:4000])
    except Exception as error:  # noqa: BLE001 - a broken clip must never cost the customer the reply
        result.update(frames=[], why=f'xử lý video lỗi: {type(error).__name__}')
    return result


def note(res: dict, earlier: str = '') -> str:
    """The line placed before the customer's words, telling the model what it is looking at.

    `earlier`: "HH:MM" when the video came in an earlier message of this chat (a follow-up turn).
    """
    sent_at = f' lúc {earlier}' if earlier else ''
    stills = res.get('frames')
    if not stills:
        reason = res.get('why') or 'không rõ lý do'
        return (
            f'(khách gửi kèm một video{sent_at} nhưng bạn KHÔNG xem được nội dung ({reason}). Đừng '
            'nói như đã xem; nhờ khách tả lại bằng chữ hoặc chụp ảnh chỗ cần xem.) '
        )
    moments = ', '.join(clock(moment) for _still, moment in stills)
    length = f' dài {clock(res["duration"])}' if res.get('duration') else ''
    parts = [
        f'(khách gửi kèm một video{length}{sent_at}. ',
        'Bạn không xem được video trực tiếp: các ảnh đi kèm lượt này là ',
        f'{len(stills)} khung hình cắt từ video theo thứ tự thời gian ({moments}). ',
        'Trả lời dựa trên những gì thấy trong các khung hình; ',
        'chi tiết nào không thấy rõ thì hỏi lại khách, đừng đoán.',
    ]
    parts.append(_sound_line(res))
    parts.append(') ')
    return ''.join(parts)


def _sound_line(res: dict) -> str:
    """What the note says about the clip's sound."""
    if not res.get('heard'):
        return ' Bạn không nghe được tiếng trong video.'
    if not res.get('speech'):
        return ' Video không có lời nói nghe được.'
    quoted = res['speech'].replace('"', "'")
    return f' Lời nói trong video (máy nghe chép lại, có thể sai vài chữ): "{quoted}".'
