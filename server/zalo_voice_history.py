"""Voice messages returned by `zalo_get_history` carry their words (`transcript`).

A recurring job reading a personal Zalo contact hit three voice messages in a row and could only
reply "please type it": naota-zalo hands over a voice note as a bare CDN link (`type: chat.voice`,
`text` = the `.aac` URL), and nothing in a model's turn could listen to it. The customer bots
already understood voice (`chatbot_runtime.nghe_cho_bot`); the history tool, read by every brain
and background job, did not.

So, whenever a MODEL reads `zalo_get_history` (never an internal caller, see
`mcp_hub._shaped_call`), each voice message gains `transcript` (its words, heard by the same ears
as Telegram and the Zalo bot: `main._stt_nghe`) or `transcript_error` (why it could not be heard,
so the model asks the sender to type rather than guessing).

Hearing is costly while a history call is cheap, hence the limits:
- Transcripts are cached per URL (`STATE_DIR/zalo_voice_transcripts.json`, newest `CACHE_MAX`), so
  a job reading the same thread every 5 minutes hears each voice message only once.
- One call hears at most `MAX_NEW` new messages, newest first, within `BUDGET_S` seconds overall.
  The others get a `transcript_error` that says so, and the next call picks them up.
- Only `https://` links on Zalo's own CDN (`*.zdn.vn`) are downloaded, via the size-capped
  downloader."""

import asyncio
import sys
from collections.abc import Callable
from contextlib import suppress
from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from time import time as wall_clock
from urllib import parse as url_parts

import config

TOOL = 'zalo_get_history'
CACHE_FILE = config.STATE_DIR / 'zalo_voice_transcripts.json'
CACHE_MAX = 500
MAX_NEW = 3
BUDGET_S = 240.0
MAX_BYTES = 25 * 1024 * 1024
NOTE = 'máy nghe chép lại, có thể sai vài chữ, nhất là tên riêng và con số'

# Set by main.py (`_stt_nghe`): async (bytes, file name) -> {"ok", "text"} or {"ok": False,
# "ly_do"}. None means there is nothing to listen with.
HEAR: Callable | None = None

_cache_lock = Lock()

_REASONS = {
    'khong_nghe_ro': 'không nghe ra lời nào trong tin thoại',
    'thieu_key': (
        'Naota chưa có bộ nghe: cài Bộ nghe offline ở trang Công cụ, hoặc thêm key '
        'Groq/OpenAI/Gemini hay đăng nhập gói ChatGPT ở trang Models'
    ),
    'qua_lon': 'tin thoại quá lớn để nghe',
}
_NOT_YET = (
    'chưa nghe tới tin này (mỗi lần đọc chỉ nghe vài tin mới nhất), '
    'gọi lại zalo_get_history là nghe tiếp'
)
_TOO_SLOW = 'nghe tin thoại quá lâu nên bỏ dở, gọi lại để thử tiếp'
_UNHEARD = 'không nghe được tin thoại'


def _read_cache() -> dict:
    stored = None
    with suppress(OSError, ValueError):
        stored = loads(CACHE_FILE.read_text(encoding='utf-8'))
    return stored if isinstance(stored, dict) else {}


def _write_cache(entries: dict) -> None:
    """Save the newest CACHE_MAX transcripts; a disk error is only logged."""
    if len(entries) > CACHE_MAX:
        by_age = sorted(entries.items(), key=lambda item: item[1].get('ts', 0))
        entries = dict(by_age[-CACHE_MAX:])
    partial = CACHE_FILE.with_suffix('.tmp')
    try:
        partial.write_text(dumps(entries, ensure_ascii=False), encoding='utf-8')
        partial.replace(CACHE_FILE)
    except OSError as error:
        print(f'[zalo voice] cache: {error}', file=sys.stderr)


def _link_of(msg: dict) -> str:
    """The attachment URL, or the text itself when it is a lone https link."""
    attachment = msg.get('attachment')
    link = str(attachment.get('url') or '').strip() if isinstance(attachment, dict) else ''
    text = str(msg.get('text') or '').strip()
    lone_link = text.startswith('https://') and ' ' not in text
    return link or (text if lone_link else '')


def voice_url(msg: dict) -> str:
    """The `.aac` link of a voice message; "" when `msg` is not one or the link is not on Zalo's
    CDN."""
    return _cdn_voice(msg) if isinstance(msg, dict) else ''


def _cdn_voice(msg: dict) -> str:
    link = _link_of(msg)
    parsed = url_parts.urlparse(link) if link else None
    host = ((parsed.hostname if parsed else '') or '').lower()
    if parsed is None or parsed.scheme != 'https' or not host.endswith('.zdn.vn'):
        return ''
    attachment = msg.get('attachment') if isinstance(msg.get('attachment'), dict) else {}
    kind = str(msg.get('type') or attachment.get('type') or '').lower()
    is_voice = (
        'voice' in kind or 'voice-aac' in host or link.split('?', 1)[0].lower().endswith('.aac')
    )
    return link if is_voice else ''


def _why(answer) -> str:
    """The words told to the model about why a voice note was not heard."""
    code = str((answer or {}).get('ly_do') or '')
    if code in _REASONS:
        return _REASONS[code]
    return _UNHEARD + (f' ({code})' if code else '')


async def _listen(link: str, downloads, ear) -> dict:
    """Download one voice note (with `downloads`, the zalo_attachments module) and pass it to
    `ear`; raises on any failure on the way."""
    file_name = link.split('?', 1)[0].rsplit('/', 1)[-1] or 'voice.aac'
    with TemporaryDirectory(prefix='naota-zvoice-') as scratch:
        saved, problem = await downloads.fetch_file(
            {'url': link, 'name': file_name}, Path(scratch), MAX_BYTES
        )
        if saved:
            clip = Path(saved)
            # Read off the event loop: a voice note may be a few MB and the loop serves every chat.
            audio = await asyncio.to_thread(clip.read_bytes)
            return {'heard': await ear(audio, clip.name)}
    return {'error': f'không tải được tin thoại: {problem}'}


async def _hear(url: str) -> dict:
    """What one link says, as {"text"}, or {"error"}; never raises."""
    import zalo_attachments as downloads

    ear = HEAR
    if ear is None:
        return {'error': _why({'ly_do': 'thieu_key'})}
    try:
        outcome = await _listen(url, downloads, ear)
    except Exception as error:  # noqa: BLE001 - a broken ear must never cost the history
        return {'error': f'không nghe được tin thoại ({type(error).__name__})'}
    if 'error' in outcome:
        return outcome
    heard = outcome['heard'] or {}
    words = str(heard.get('text') or '').strip()
    return {'text': words} if heard.get('ok') and words else {'error': _why(heard)}


def _parse_history(result):
    """(data, messages) of a history JSON text, or None for anything else."""
    data = None
    if isinstance(result, str) and '"messages"' in result:
        with suppress(ValueError):
            data = loads(result)
    messages = data.get('messages') if isinstance(data, dict) else None
    return (data, messages) if isinstance(messages, list) else None


async def enrich(result):
    """A `zalo_get_history` result (JSON text) with `transcript` or `transcript_error` on every
    voice message. Anything that is not history JSON is returned untouched."""
    parsed = _parse_history(result)
    voices = [(msg, link) for msg in parsed[1] if (link := voice_url(msg))] if parsed else []
    return await _transcribe(parsed[0], voices) if voices else result


async def _fresh(link: str, remaining: float) -> dict:
    try:
        return await asyncio.wait_for(_hear(link), remaining)
    except TimeoutError:
        return {'error': _TOO_SLOW}


async def _transcribe(data: dict, voices: list) -> str:
    with _cache_lock:
        cache = _read_cache()
    started = monotonic()
    heard_now = 0
    learned = False
    # Newest first: that is the message a reply is waiting for.
    for msg, link in reversed(voices):
        known = cache.get(link)
        if known and known.get('text'):
            msg['transcript'] = known['text']
            continue
        if heard_now >= MAX_NEW or monotonic() - started > BUDGET_S:
            msg['transcript_error'] = _NOT_YET
            continue
        heard_now += 1
        got = await _fresh(link, max(5.0, BUDGET_S - (monotonic() - started)))
        words = got.get('text')
        if words:
            cache[link] = {'text': words, 'ts': wall_clock()}
            learned = True
        msg.update(
            {'transcript': words} if words else {'transcript_error': got.get('error') or _UNHEARD}
        )
    if learned:
        with _cache_lock:
            merged = _read_cache()
            merged.update({link: entry for link, entry in cache.items() if link not in merged})
            _write_cache(merged)
    data['transcript_note'] = NOTE
    return dumps(data, ensure_ascii=False)
