"""Voice messages to text (speech-to-text) through the "ears" the owner has: Groq Whisper, the
ChatGPT plan, OpenAI, Gemini, then the offline Whisper.

Why Groq comes first: the Models page already has a `groq_api_key` box (Groq is one of the
brains) and Groq serves Whisper on the same OpenAI-compatible endpoint as its chat models, so an
owner who wired Groq for chat can talk to Naota without signing up anywhere else.

This module reads no settings and knows nothing about Telegram or Zalo: bytes and a key in, text
out. The caller (main.py) finds the keys and each chat channel handles the conversation, so a
new channel reuses this module as it is.

Every function answers with a dict holding `ok`. A failure carries `ly_do` (a machine code) and
`noi_voi_naota` (one line to drop straight into the chat turn) instead of raising: a voice
message that could not be heard must never break a bot's receive loop.
"""

import re
import sys

import httpx

import stt_models

# ---- Whisper's invented "subscribe to my channel" lines ----------------------------------
# Whisper learnt mostly from YouTube subtitles, so silence, background noise or a short unclear
# clip makes it "remember" the outros that fill that data, the best known Vietnamese one being
# "Hãy subscribe cho kênh ABC Để không bỏ lỡ những video hấp dẫn". That is quietly dangerous:
# nothing errors, the line becomes the user's message and Naota answers it in earnest. Whisper
# also likes to put the invented line IN FRONT of real speech, so cutting is done per sentence
# rather than dropping the whole turn.
#
# The patterns stay NARROW enough to leave real speech alone. Owners talk marketing every day
# ("how much does it cost to get YouTube subscribers", "write a call to subscribe"), so a match
# needs an outro's own marks: a channel name, "subscribe cho kênh", or "không bỏ lỡ ... video".
# Missing an invented line is better than swallowing something a person really said.
_OUTRO_PATTERNS = (
    # The channel name in the most common outro.
    r'ghi[eề]n\s*m[iì]\s*g[oõ]',
    r'subscribe\s+cho\s+k[eê]nh',
    r'(đăng\s*k[yý]|like)\b[^.!?]{0,60}\bk[eê]nh\b[^.!?]{0,60}kh[oô]ng\s+b[oỏ]\s+l[oỡ]',
    (
        r'kh[oô]ng\s+b[oỏ]\s+l[oỡ]\s+(nh[uữ]ng\s+)?video'
        r'(\s+(h[aấ]p\s+d[aẫ]n|m[oớ]i\s+nh[aấ]t|hay|m[oớ]i))?'
    ),
    # "Các bạn hãy đăng ký kênh để ủng hộ kênh của mình nhé" and its relatives: the SPEAKER asks
    # for support of THEIR OWN channel, which never happens when someone gives an assistant an
    # order. Both "đăng ký/ủng hộ" and "kênh ... của mình/tôi/chúng tôi/mình nhé" are required.
    # The usual closing fillers ("... kênh nha các bạn") go too, or a stub would remain that a
    # word count still finds "long enough"; only those familiar fillers, nothing else.
    (
        r'(đăng\s*k[yý]|[uủ]ng\s*h[oộ])\b[^.!?]{0,60}\bk[eê]nh\b[^.!?]{0,40}'
        r'([uủ]ng\s*h[oộ]|c[uủ]a\s+(m[iì]nh|t[oô]i|ch[uú]ng\s+(t[oô]i|m[iì]nh)))'
        r'(\s+(k[eê]nh|nh[eé]|nha|nh[aá]|v[oớ]i|đi|m[iì]nh|c[aá]c\s+b[aạ]n)){0,4}'
    ),
    r'c[aá]c\s+b[aạ]n\b[^.!?]{0,40}(đăng\s*k[yý]|subscribe)\b[^.!?]{0,30}\bk[eê]nh',
    # "Cảm ơn các bạn đã theo dõi và hẹn gặp lại": all three parts are needed, because owners
    # say "cảm ơn" or "theo dõi" all the time.
    (
        r'c[aả]m\s*[oơ]n\s+c[aá]c\s+b[aạ]n[^.!?]{0,40}theo\s*d[oõ]i[^.!?]{0,40}'
        r'h[eẹ]n\s+g[aặ]p\s+l[aạ]i'
    ),
    # Seen for real: two video endings without the "hẹn gặp lại".
    r'c[aả]m\s*[oơ]n\s+c[aá]c\s+b[aạ]n\s+đ[aã]\s+(theo\s*d[oõ]i|xem)(\s+video)?',
    (
        r'(c[aá]c\s+b[aạ]n\s+)?(c[oó]\s+th[eể]\s+)?nh[aậ]n\s+th[eê]m\s+th[oô]ng\s+tin'
        r'[^.!?]{0,60}ph[aầ]n\s+b[iì]nh\s+lu[aậ]n'
    ),
    r'subscribe\s+to\s+(my|our|the|this)\s+channel',
    r'thanks?\s+(you\s+)?for\s+watching',
    r'h[eẹ]n\s+g[aặ]p\s+l[aạ]i[^.!?]{0,40}video\s+(ti[eế]p\s+theo|sau)',
)
_OUTROS = [re.compile(pattern, re.I) for pattern in _OUTRO_PATTERNS]

# Bracketed captions Whisper adds by itself; nobody reads these aloud.
_CAPTION_TAG = re.compile(
    r'[\[\(]\s*(music|nhạc|nhạc\s*nền|applause|vỗ\s*tay|laughter|cười|silence|im\s*lặng|'
    r'blank[_\s]*audio|inaudible|sound|tiếng\s*động)[^\]\)]{0,20}[\]\)]',
    re.I,
)
_MUSIC_NOTES = re.compile('[♪♫♬♩]+')
# Splits text into "sentences" to look at one at a time. A LINE BREAK is a boundary too: Naota's
# control block (`[NGỮ CẢNH GIAO DIỆN: ...]`) sits on its own line and would otherwise be glued
# to an invented sentence right after it and cut along with it. The three branches cover every
# character, so joining the pieces gives the original text back.
_SENTENCE = re.compile(r'[^.!?…\n]+[.!?…]*|[.!?…]+|\n')
# Speech needs at least one letter or digit.
_HAS_WORD = re.compile(r'[^\W_]', re.U)
# Words a fragment on either side of an invented line needs to count as real speech.
_KEEP_MIN_WORDS = 4


def _outro_span(sentence: str):
    """(start, end) covering every outro match in `sentence`, or None.

    finditer rather than search: Whisper often repeats the invented line inside one sentence,
    and taking only the first match per pattern would leave the second copy behind. Several
    patterns can hit the same outro, so the span runs from the earliest start to the latest end.
    """
    starts, ends = [], []
    for pattern in _OUTROS:
        for found in pattern.finditer(sentence):
            starts.append(found.start())
            ends.append(found.end())
    if not starts:
        return None
    return min(starts), max(ends)


def loc_ao_giac(text) -> str:
    """Remove the sentences Whisper INVENTED and keep what the user actually said.

    Returns the cleaned text, possibly empty. Empty means the turn held nothing but invented
    lines: the caller should treat it as unheard and keep the Web Speech draft rather than pass
    an empty string on.

    Text with nothing to cut comes back EXACTLY as it was. A first version split sentences and
    joined them with spaces, turning `README.md` into `README. md` and `https://github.com/x`
    into `https://github. com/x` with no invented line in sight (found by replaying old
    conversations), so kept pieces are joined verbatim, gaps the splitter skipped included.
    """
    cleaned = _MUSIC_NOTES.sub(' ', _CAPTION_TAG.sub(' ', str(text or '')))
    kept = []
    cursor = 0
    cut_something = False
    for found in _SENTENCE.finditer(cleaned):
        if found.start() > cursor:
            # Leading punctuation the sentence pattern does not take.
            kept.append(cleaned[cursor : found.start()])
        cursor = found.end()
        sentence = found.group(0)
        span = _outro_span(sentence) if sentence.strip() else None
        if span is None:
            kept.append(sentence)
            continue
        before, after = sentence[: span[0]], sentence[span[1] :]
        words_before, words_after = len(before.split()), len(after.split())
        if words_before >= _KEEP_MIN_WORDS and words_after >= _KEEP_MIN_WORDS:
            # Real words on both sides: the user is QUOTING the outro ("there was this line
            # about subscribing to support my channel, I never said that"). Cutting would wreck
            # what they meant, so the sentence stays whole. Seen when replaying old chats.
            kept.append(sentence)
            continue
        # Otherwise drop the invented part and keep either side that still reads as speech;
        # shorter leftovers are usually "Hãy", "Nhớ", "nha các bạn" stuck to the outro itself.
        cut_something = True
        if words_before >= _KEEP_MIN_WORDS:
            kept.append(before)
        if words_after >= _KEEP_MIN_WORDS:
            kept.append(after)
    if cursor < len(cleaned):
        kept.append(cleaned[cursor:])
    result = ''.join(kept)
    if cut_something:
        # Tidy the double spaces a cut leaves, but keep line breaks.
        result = re.sub(r'[ \t]{2,}', ' ', result)
    result = result.strip()
    if not _HAS_WORD.search(result):
        return ''
    return result


# ---- Checking Groq's text against the browser's draft ------------------------------------
# The dashboard runs two listeners side by side: Web Speech for a live draft, MediaRecorder for
# Groq, and Groq's text replaces the draft. Seen once: a perfect draft ("today How are you I'm
# fine thank you chào em nhé") while the stored message read "Cảm ơn các bạn đã theo dõi và"
# and "Các bạn có thể nhận thêm thông tin về các bài hát của mình trong phần bình luận": Whisper
# INVENTED them because its audio missed the speech. When Groq corrects the draft the two still
# SOUND alike ("clash là dịch vụ" / "Cloudflare là dịch vụ"); when it invents, they do not.
# Measured on real pairs: a true correction sounds 0.80 to 1.0 alike, an invention 0.06 to 0.44.
NGUONG_KHOP_AM = 0.6
NGUONG_KHOP_TU = 0.4

_WORD = re.compile(r'[^\W_]+', re.U)
# Below this many words, echoing the prompt is normal ("deploy lên VPS").
_ECHO_MIN_WORDS = 4


def _sound_key(text: str) -> str:
    import nghe_sua
    import phien_am

    return nghe_sua.khoa_am(''.join(phien_am.doc_cum(text).split()))


def khop_ban_nhap(nhap, nghe) -> tuple:
    """(may Groq's text be used, word similarity, sound similarity).

    With no draft there is nothing to compare against, so Groq's text is used as before.
    """
    import difflib

    draft, heard = str(nhap or '').strip(), str(nghe or '').strip()
    if not (draft and heard):
        return True, 1.0, 1.0

    def ratio(left, right) -> float:
        if not (left and right):
            return 0.0
        return difflib.SequenceMatcher(None, left, right, autojunk=False).ratio()

    word_score = ratio(
        [w.casefold() for w in _WORD.findall(draft)], [w.casefold() for w in _WORD.findall(heard)]
    )
    sound_score = 0.0
    try:
        draft_key = _sound_key(draft)
        heard_key = _sound_key(heard)
        sound_score = ratio(draft_key, heard_key)
    except Exception:
        pass
    usable = word_score >= NGUONG_KHOP_TU or sound_score >= NGUONG_KHOP_AM
    return usable, round(word_score, 2), round(sound_score, 2)


def la_lap_loi_moi(text, moi) -> bool:
    """True when Whisper, faced with silence, just read back its own prompt (the hint word list,
    see nghe_sua.goi_y_whisper).

    Detected as: the heard words, lowercased and stripped of punctuation, form one CONTIGUOUS run
    of the prompt and number at least `_ECHO_MIN_WORDS`. People practically never say four hint
    words in a row in the same order.
    """
    heard = _WORD.findall(str(text or '').lower())
    prompt = _WORD.findall(str(moi or '').lower())
    if not _ECHO_MIN_WORDS <= len(heard) <= len(prompt):
        return False
    return ' ' + ' '.join(heard) + ' ' in ' ' + ' '.join(prompt) + ' '


GROQ_STT_URL = 'https://api.groq.com/openai/v1/audio/transcriptions'
# Language hint when the caller settles nothing; a caller passing "" lets Whisper detect it.
STT_MAC_DINH = 'vi'

# The FULL model, not turbo: on Vietnamese mixed with English, turbo wrote "GitHub Actions" as
# "Youtube Action" and "build agent" as "bill A-Ren" while the full one got both right, at about
# the same latency on Groq (~0.7 s a sentence) and still cheap. `voice.stt_model` overrides it.
# This is only the starting point: stt_models asks Groq for its models once a day and moves to a
# newer full-size Whisper on its own, falling back here until the list arrives or when a newer
# model is refused.
STT_MODEL_MAC_DINH = stt_models.DEFAULTS['groq']
MAX_STT_MB = 24  # Groq stops at 25MB; leave room for the multipart wrapping
STT_TIMEOUT = 120.0  # a voice message of a few minutes must still fit, VPS links can be slow

# What Naota says when no ear is set up. Kept here, not in each channel, because every channel
# says the same thing: exactly one thing is missing, and it lives in one place in the dashboard.
_NO_EAR_NOTE = (
    '[Người dùng vừa gửi TIN THOẠI. Naota chưa nghe được vì chưa có bộ nghe nào - thứ chuyển '
    'giọng nói thành chữ. Hãy nói với họ: muốn ra lệnh bằng ghi âm thì chọn MỘT trong ba cách: '
    'vào trang Models nối gói ChatGPT đang dùng (đăng nhập là xong, không cần key); hoặc ở trang '
    'Models dán API key của Groq (lấy ở console.groq.com, có gói miễn phí), hoặc key OpenAI hay '
    'Google Gemini nếu đã có; hoặc vào trang Công cụ bấm cài "Bộ nghe offline" để nghe ngay '
    'trên máy, không cần key. Xong là gửi tin thoại dùng được ngay. Trong lúc chờ thì nhờ họ gõ '
    'chữ. Nếu đang đóng vai người thật nói với khách thì CHỈ nhờ họ gõ chữ, đừng nhắc gì tới API '
    'key hay dashboard.]'
)


# First line of a heard voice message, shared by every channel. A constant because
# `telegram_bot._caption_command_text` has to recognise this multi-line block so it does not
# cut the heard sentence off (unlike a file marker, which is a single line).
MARK_THOAI = '[Tin THOẠI'


def khoi_thoai(nghe, kenh):
    """The heard sentence under one line of instructions, ready to go into a chat turn.

    Whisper still mishears, and a misheard sentence turned straight into a real action (send a
    message, post, schedule, spend) cannot be taken back. Reading the sentence back BEFORE acting
    is the one point where the user can catch the mistake.
    """
    note = (
        f'{MARK_THOAI} qua {kenh}. Naota đã nghe thành chữ (có thể nhầm vài từ) - câu ở dưới. '
        'Cứ làm theo như user gõ tay. Nếu việc sắp làm có tác động RA NGOÀI (gửi tin, đăng bài, '
        'đặt lịch, tiêu tiền, sửa file) thì mở đầu bằng một dòng "Mình nghe: ..." rồi hỏi xác '
        'nhận trước khi làm.]'
    )
    return f'{note}\n{str(nghe or "").strip()}'


def _mb(n):
    return round(n / 1048576, 1)


def loi_thanh_dong(ly_do, chi_tiet=''):
    """Error code -> one line for the engine. It tells Naota WHAT to say rather than giving it a
    finished sentence: every channel goes through the engine, so the tone still fits the context
    (owner or customer, Vietnamese or not).
    """
    if ly_do == 'thieu_key':
        return _NO_EAR_NOTE
    if ly_do == 'qua_lon':
        return (
            f'[Người dùng gửi một tin thoại quá dài để Naota nghe {chi_tiet}. Nhờ họ thu ngắn lại '
            'hoặc gõ chữ.]'
        )
    if ly_do == 'khong_nghe_ro':
        return (
            '[Người dùng gửi tin thoại nhưng Naota nghe không ra chữ nào (có thể im lặng hoặc '
            'quá ồn). Nhờ họ thu lại gần micro hơn, hoặc gõ chữ.]'
        )
    reason = chi_tiet or 'lỗi không rõ'
    return (
        f'[Người dùng gửi tin thoại nhưng Naota nghe hỏng: {reason}. Nhờ họ gõ chữ, và báo là '
        'chỗ nghe giọng đang trục trặc.]'
    )


def _failed(code: str, detail: str = '', line_code: str = '') -> dict:
    """The failure dict every ear returns. `line_code` picks the engine line when it differs
    from `code` (an empty file reports "rong" with the generic "loi" line)."""
    return {
        'ok': False,
        'ly_do': code,
        'noi_voi_naota': loi_thanh_dong(line_code or code, detail),
    }


def _too_big(data, limit_mb: int):
    """The "qua_lon" failure when `data` is over `limit_mb`, else None."""
    if len(data) <= limit_mb * 1024 * 1024:
        return None
    return _failed('qua_lon', f'({_mb(len(data))}MB, trần {limit_mb}MB)')


def _language_hint(ngon_ngu):
    """None means nobody decided, so the default; "" deliberately sends no hint."""
    return STT_MAC_DINH if ngon_ngu is None else ngon_ngu


async def groq_nghe(data, ten_file, api_key, model='', ngon_ngu=None, hotwords=''):
    """Turn audio bytes into text. Returns a dict:

        {"ok": True,  "text": "...", "model": "..."}
        {"ok": False, "ly_do": "thieu_key|rong|qua_lon|khong_nghe_ro|loi", "noi_voi_naota": "..."}

    `hotwords` is Whisper's `prompt`: a list of proper names (hotwords) it should spell right,
    "Naota", tool and project names, instead of a near sound ("Nauta"). Callers build it with
    `nghe_sua.goi_y_whisper(nghe_sua.vocabulary(cfg))`; empty sends nothing.

    `ngon_ngu` hints the language, and its three kinds of value mean DIFFERENT things:
      None  nobody decided: use `STT_MAC_DINH` ("vi"). Callers that pass nothing keep the old
            behaviour, since a short Vietnamese sentence without a hint is often taken for
            another language and TRANSLATED into a sentence nobody typed.
      ""    deliberately no hint, Whisper detects it. Used when the reply language is "auto"
            with nothing to go on; forcing "vi" then would knowingly ruin foreign speech.
      "en"  an explicit hint.
    """

    # An empty `model` means the newest full-size Whisper Groq lists (stt_models), or the
    # default until that is known.
    def attempt(model_id):
        return _api_transcribe(
            GROQ_STT_URL, 'groq', data, ten_file, api_key, model_id, ngon_ngu, hotwords
        )

    return await stt_models.hear_with('groq', api_key, model, attempt)


# OpenAI's ear. gpt-4o-transcribe is a language model that listens, so a Vietnamese sentence
# with English product names ("mở Claude Code", "hỏi ChatGPT") keeps both languages instead of
# spelling the English in Vietnamese sounds as Whisper does. Same request shape as Groq
# (OpenAI-compatible), same `prompt` hint.
OPENAI_STT_URL = 'https://api.openai.com/v1/audio/transcriptions'
# Starting point only; stt_models follows OpenAI's newest transcribe model.
OPENAI_STT_MODEL = stt_models.DEFAULTS['openai']


async def openai_nghe(data, ten_file, api_key, model='', ngon_ngu=None, hotwords=''):
    """Same contract as `groq_nghe`, on OpenAI's transcription endpoint."""

    def attempt(model_id):
        return _api_transcribe(
            OPENAI_STT_URL, 'openai', data, ten_file, api_key, model_id, ngon_ngu, hotwords
        )

    return await stt_models.hear_with('openai', api_key, model, attempt)


# Groq and OpenAI pick the decoder from the FILE NAME and refuse names they do not know. Zalo
# voice messages are raw ADTS AAC with no container: sent as ".aac" OpenAI says "Unsupported file
# format aac", renamed ".m4a" it says "Audio file might be corrupted or unsupported" (a real Zalo
# voice note). So the first bytes decide: a format these endpoints accept goes as is under the
# right extension, anything else is re-encoded to mp3 by ffmpeg first.
_API_FORMATS = {
    '.ogg': ('.ogg', '.oga', '.opus'),
    '.m4a': ('.m4a', '.mp4'),
    '.mp3': ('.mp3', '.mpga', '.mpeg'),
    '.wav': ('.wav',),
    '.flac': ('.flac',),
    '.webm': ('.webm',),
}

# Containers recognised by their first bytes: (signature, format).
_MAGIC = (
    (b'OggS', '.ogg'),
    (b'fLaC', '.flac'),
    (b'\x1aE\xdf\xa3', '.webm'),
)


def _mpeg_frame(data: bytes, at: int) -> str:
    """ ".mp3" for an MPEG audio frame starting at `at`, ".aac" for an ADTS frame, else ""."""
    if len(data) < at + 2:
        return ''
    first, second = data[at], data[at + 1]
    if first != 0xFF or second & 0xE0 != 0xE0:
        return ''
    # 12 sync bits followed by layer 00 is ADTS, i.e. bare AAC.
    if second & 0xF6 == 0xF0:
        return '.aac'
    layer = (second >> 1) & 3
    return '.mp3' if layer else ''


def _sniff_audio(data: bytes) -> str:
    """Audio format from the leading bytes: an `_API_FORMATS` key, ".aac", or "" if unknown."""
    head = bytes(data[:64] or b'')
    if head[4:8] == b'ftyp':
        return '.m4a'
    for signature, kind in _MAGIC:
        if head.startswith(signature):
            return kind
    if head[:4] == b'RIFF' and head[8:12] == b'WAVE':
        return '.wav'
    if head[:3] == b'ID3' and len(head) >= 10:
        # The ID3 tag length is four 7-bit bytes; the frame after the tag tells mp3 from AAC.
        tag_size = 0
        for byte in head[6:10]:
            tag_size = (tag_size << 7) | byte
        return _mpeg_frame(data, 10 + tag_size) or '.mp3'
    return _mpeg_frame(data, 0)


async def _api_ready(data: bytes, ten_file: str) -> tuple:
    """(bytes, file name) that Groq/OpenAI accept: the right extension for a known format, mp3
    for anything else.

    Without ffmpeg, or when ffmpeg cannot read the file, the original is sent as before: the
    vendor's own error is still the most useful thing to report."""
    import os

    if ten_file:
        stem, extension = os.path.splitext(os.path.basename(str(ten_file or '')))
    else:
        stem, extension = 'voice', ''
    stem = stem or 'voice'
    kind = _sniff_audio(data)
    accepted = _API_FORMATS.get(kind) if kind else None
    if accepted is not None:
        if extension.lower() in accepted:
            return data, ten_file
        return data, stem + kind
    converted = await _as_mp3(data, ten_file or 'voice' + (kind or '.bin'))
    if converted:
        return converted, stem + '.mp3'
    return data, ten_file


def _read_json(response) -> dict:
    try:
        return response.json()
    except Exception:
        return {}


async def _api_transcribe(url, ten, data, ten_file, api_key, mdl, ngon_ngu, hotwords):
    if not api_key:
        return _failed('thieu_key')
    if not data:
        return _failed('rong', 'file rỗng', line_code='loi')
    oversized = _too_big(data, MAX_STT_MB)
    if oversized:
        return oversized

    data, ten_file = await _api_ready(data, ten_file)
    form = {'model': mdl, 'response_format': 'json'}
    hint = _language_hint(ngon_ngu)
    if hint:
        form['language'] = hint
    hint_words = str(hotwords or '').strip()
    if hint_words:
        # Whisper only keeps ~224 tokens from the END of its prompt, so the front is cut.
        form['prompt'] = hint_words[-600:]
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(STT_TIMEOUT)) as client:
            response = await client.post(
                url,
                headers={'Authorization': f'Bearer {api_key}'},
                data=form,
                files={'file': (ten_file or 'voice.ogg', data)},
            )
        payload = _read_json(response)
        if response.status_code != 200:
            # The vendor puts the real reason in the body; that beats a bare HTTP code.
            error = payload.get('error')
            reason = error.get('message') if isinstance(error, dict) else payload.get('error')
            reason = reason or f'{ten} HTTP {response.status_code}'
            print(f'[stt {ten}] {reason}', file=sys.stderr)
            return _failed('loi', str(reason)[:200])
        # Filter invented lines BEFORE answering: if nothing is left it really means nothing was
        # heard, and it takes the same road as true silence so callers handle one case only.
        text = loc_ao_giac(payload.get('text'))
        if text and la_lap_loi_moi(text, form.get('prompt')):
            text = ''
        if not text:
            return _failed('khong_nghe_ro')
        return {'ok': True, 'text': text, 'model': mdl}
    except Exception as exc:
        problem = f'{type(exc).__name__}: {exc}'
        print(f'[stt {ten}] {problem}', file=sys.stderr)
        return _failed('loi', problem[:200])


# The ChatGPT plan's ear. The owner asked: "if the subscription already has a Whisper, use it".
# Of the four plans Naota signs in with (ChatGPT, Claude, Antigravity, Grok) only ChatGPT offers
# a way to hear: the dictation endpoint of the ChatGPT and Codex Desktop apps, reached with the
# ChatGPT login Naota already holds for chat and images (openai_oauth.valid_creds). No API key,
# nothing billed beyond the plan. Like the Codex chat endpoint it is not a public API, so the
# request mirrors what Codex Desktop sends (multipart `file` plus an optional `language`, answer
# {"text": ...}) and any failure passes the sentence to the next ear instead of losing it.
# Claude, Antigravity and Grok have no such door: Claude's voice needs the login token Naota
# never reads, `agy` keeps its session in the OS keyring, and xAI bills speech-to-text as an API
# separate from SuperGrok.
CHATGPT_STT_URL = 'https://chatgpt.com/backend-api/transcribe'
# A label for logs and the browser; the endpoint chooses its own model.
CHATGPT_STT_MODEL = 'chatgpt-transcribe'
# The app this endpoint serves.
CHATGPT_STT_ORIGINATOR = 'Codex Desktop'
_CONTENT_TYPES = {
    '.webm': 'audio/webm',
    '.ogg': 'audio/ogg',
    '.m4a': 'audio/mp4',
    '.mp3': 'audio/mpeg',
    '.wav': 'audio/wav',
    '.flac': 'audio/flac',
}


def _canonical_format(extension: str) -> str:
    """ ".oga" or ".opus" -> ".ogg" and so on; an unknown extension is returned unchanged."""
    for kind, extensions in _API_FORMATS.items():
        if extension in extensions:
            return kind
    return extension


async def chatgpt_nghe(data, ten_file, access_token, account_id='', ngon_ngu=None, hotwords=''):
    """Same contract as `groq_nghe`, on the ChatGPT plan. `access_token` and `account_id` come
    from openai_oauth.valid_creds().

    `hotwords` exists for the shared signature only; the endpoint takes no prompt. The
    assistant's name is still corrected afterwards by nghe_sua.sua, as for every ear."""
    import os

    import plan_ban

    if not access_token:
        return _failed('thieu_key')
    paused = plan_ban.refusal('openai-oauth')
    if paused:
        # The plan card is paused after a lock; the next ear takes this sentence.
        return _failed('loi', paused[:200])
    if not data:
        return _failed('rong', 'file rỗng', line_code='loi')
    oversized = _too_big(data, MAX_STT_MB)
    if oversized:
        return oversized
    data, ten_file = await _api_ready(data, ten_file)
    ten_file = ten_file or 'voice.webm'
    kind = _canonical_format(os.path.splitext(ten_file.lower())[1])
    mime = _CONTENT_TYPES.get(kind, 'application/octet-stream')
    form = {}
    hint = _language_hint(ngon_ngu)
    if hint:
        form['language'] = hint
    headers = {
        'Authorization': f'Bearer {access_token}',
        'originator': CHATGPT_STT_ORIGINATOR,
        'User-Agent': 'naota/0.3 (codex)',
        'Accept': 'application/json',
    }
    if account_id:
        headers['ChatGPT-Account-Id'] = account_id
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(STT_TIMEOUT)) as client:
            response = await client.post(
                CHATGPT_STT_URL, headers=headers, data=form, files={'file': (ten_file, data, mime)}
            )
        payload = _read_json(response)
        is_object = isinstance(payload, dict)
        if response.status_code != 200:
            error = payload.get('error') if is_object else None
            reason = error.get('message') if isinstance(error, dict) else error
            if not reason:
                reason = payload.get('detail') if is_object else ''
            reason = reason or f'chatgpt HTTP {response.status_code}'
            print(f'[stt chatgpt] {reason}', file=sys.stderr)
            # Callers pass account 1's token (openai_oauth.valid_creds).
            plan_ban.note_error('openai-oauth', str(reason))
            return _failed('loi', str(reason)[:200])
        text = loc_ao_giac(payload.get('text') if is_object else '')
        if not text:
            return _failed('khong_nghe_ro')
        return {'ok': True, 'text': text, 'model': CHATGPT_STT_MODEL}
    except Exception as exc:
        problem = f'{type(exc).__name__}: {exc}'
        print(f'[stt chatgpt] {problem}', file=sys.stderr)
        return _failed('loi', problem[:200])


# ---- More ears: Gemini, and a chain over every ear the owner has ---------------------------
# Until this release voice messages and a video's sound were heard by Groq alone. `listen_any`
# now tries Groq, OpenAI and Gemini (keys from the Models page), then the offline Whisper the
# owner installed from the Tools page (`local_stt`); a missing or failing ear hands over to
# the next one.
GEMINI_STT_URL = 'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
# Starting point; stt_models follows Google's newest stable flash model.
GEMINI_STT_MODEL = stt_models.DEFAULTS['gemini']
# Inline audio travels inside a request capped at 20MB.
GEMINI_MAX_MB = 18
_GEMINI_MIME = {
    '.mp3': 'audio/mp3',
    '.wav': 'audio/wav',
    '.ogg': 'audio/ogg',
    '.oga': 'audio/ogg',
    '.opus': 'audio/ogg',
    '.flac': 'audio/flac',
    '.aac': 'audio/aac',
    '.aiff': 'audio/aiff',
}
_GEMINI_PROMPT = (
    'Chép lại NGUYÊN VĂN lời nói trong đoạn âm thanh này thành chữ, đúng ngôn ngữ người nói '
    'dùng. Chỉ trả về phần chữ chép lại: không chào, không giải thích, không tóm tắt, không '
    'dịch. Không có lời nói nào nghe được thì trả về đúng một chuỗi rỗng.'
)

# Failures another ear may well get past (no key, vendor down, quota, a file one ear rejects).
# "khong_nghe_ro" is not among them: silence is silence whoever listens.
_TRY_NEXT = ('thieu_key', 'loi', 'qua_lon')


async def _as_mp3(data: bytes, ten_file: str) -> bytes:
    """`data` re-encoded by ffmpeg as a small mono mp3, or b"" when that cannot be done.

    For formats Gemini refuses (Zalo's .m4a, a browser's .webm). Goes through files, not pipes:
    an .m4a often keeps its index at the end, which ffmpeg cannot reach through a pipe."""
    import asyncio
    import os
    import shutil
    import tempfile

    import winproc

    if not shutil.which('ffmpeg'):
        return b''
    suffix = os.path.splitext(str(ten_file or ''))[1][:8] or '.bin'
    with tempfile.TemporaryDirectory(prefix='naota-stt-') as workdir:
        source = os.path.join(workdir, 'in' + suffix)
        target = os.path.join(workdir, 'out.mp3')
        with open(source, 'wb') as handle:
            handle.write(data)
        command = ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', source, '-vn', '-ac', '1']
        command += ['-ar', '16000', '-b:a', '32k', target]
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            **winproc.kwargs_no_window(),
        )
        try:
            await asyncio.wait_for(proc.wait(), 120)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return b''
        if proc.returncode != 0 or not os.path.exists(target):
            return b''
        with open(target, 'rb') as handle:
            return handle.read()


async def gemini_nghe(data, ten_file, api_key, model='', ngon_ngu=None, hotwords=''):
    """Same contract as `groq_nghe` with a Gemini API key: the model is asked to write down what
    is said.

    An empty `model` means Google's newest stable flash (stt_models), or the default until that
    is known."""

    def attempt(model_id):
        return _gemini_once(data, ten_file, api_key, model_id, ngon_ngu, hotwords)

    return await stt_models.hear_with('gemini', api_key, model, attempt)


async def transcribe_with(vendor, data, ten_file, api_key, model, ngon_ngu=None):
    """Exactly one call to one vendor with exactly `model`: no discovery, no retry. stt_gate uses
    it to score two models."""
    if vendor == 'gemini':
        return await _gemini_once(data, ten_file, api_key, model, ngon_ngu, '')
    endpoints = {'groq': GROQ_STT_URL, 'openai': OPENAI_STT_URL}
    if vendor in endpoints:
        return await _api_transcribe(
            endpoints[vendor], vendor, data, ten_file, api_key, model, ngon_ngu, ''
        )
    return _failed('loi', f'unknown ear {vendor}')


def _gemini_request(prompt: str, mime: str, data: bytes) -> dict:
    import base64

    audio = {'mime_type': mime, 'data': base64.b64encode(data).decode()}
    return {
        'contents': [{'role': 'user', 'parts': [{'text': prompt}, {'inline_data': audio}]}],
        'generationConfig': {'temperature': 0, 'thinkingConfig': {'thinkingBudget': 0}},
    }


def _gemini_text(payload: dict) -> str:
    candidates = payload.get('candidates') or [{}]
    content = candidates[0].get('content') or {}
    pieces = [
        str(part.get('text') or '') for part in content.get('parts') or [] if isinstance(part, dict)
    ]
    return ' '.join(pieces).strip()


async def _gemini_once(data, ten_file, api_key, mdl, ngon_ngu, hotwords):
    import os

    if not api_key:
        return _failed('thieu_key')
    if not data:
        return _failed('rong', 'file rỗng', line_code='loi')
    mime = _GEMINI_MIME.get(os.path.splitext(str(ten_file or '').lower())[1], '')
    if not mime:
        data = await _as_mp3(data, ten_file)
        mime = 'audio/mp3'
        if not data:
            return _failed('loi', 'Gemini không nhận định dạng âm thanh này')
    oversized = _too_big(data, GEMINI_MAX_MB)
    if oversized:
        return oversized
    mdl = mdl or GEMINI_STT_MODEL
    prompt = _GEMINI_PROMPT
    hint = _language_hint(ngon_ngu)
    if hint:
        prompt += f' Ngôn ngữ nhiều khả năng là: {hint}.'
    names = str(hotwords or '').strip()
    if names:
        prompt += ' Các tên riêng có thể xuất hiện, hãy viết đúng chính tả: ' + names[:600]
    body = _gemini_request(prompt, mime, data)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(STT_TIMEOUT)) as client:
            response = await client.post(
                GEMINI_STT_URL.format(model=mdl), headers={'x-goog-api-key': api_key}, json=body
            )
        payload = _read_json(response)
        if response.status_code != 200:
            error = payload.get('error')
            reason = error.get('message') if isinstance(error, dict) else ''
            reason = reason or f'gemini HTTP {response.status_code}'
            print(f'[stt gemini] {reason}', file=sys.stderr)
            return _failed('loi', str(reason)[:200])
        text = loc_ao_giac(_gemini_text(payload))
        # Asked for "an empty string", the model sometimes writes the quotes themselves.
        if text.strip() in ('""', "''"):
            text = ''
        if not text:
            return _failed('khong_nghe_ro')
        return {'ok': True, 'text': text, 'model': mdl}
    except Exception as exc:
        problem = f'{type(exc).__name__}: {exc}'
        print(f'[stt gemini] {problem}', file=sys.stderr)
        return _failed('loi', problem[:200])


# Default order when the caller gives none. main._stt_nghe normally passes voice_ear.order(),
# which puts the main brain's own vendor first; ears it does not know (Gemini) keep this order
# after it.
LISTEN_ORDER = ('groq', 'chatgpt', 'openai', 'gemini')


async def listen_any(
    data, ten_file, keys: dict, ngon_ngu=None, hotwords='', groq_model='', local=None, order=()
):
    """Try each ear the owner has until one hears something. Same contract as `groq_nghe`, plus
    `ear` on the answer.

    `keys`: {"groq": ..., "openai": ..., "gemini": ..., "chatgpt": {"access_token",
    "account_id"}}; an empty entry skips that ear. `order`: ear names to try first, the rest of
    `LISTEN_ORDER` follows. `local`: an async (bytes, file name, language) -> dict like
    `groq_nghe`, or None when the offline Whisper is not installed; it always goes last. With no
    ear at all the answer is the "thieu_key" line, which lists every way to get one."""
    keys = keys or {}
    plan = keys.get('chatgpt') if isinstance(keys.get('chatgpt'), dict) else {}
    available = {}
    if keys.get('groq'):
        available['groq'] = lambda: groq_nghe(
            data, ten_file, keys['groq'], groq_model, ngon_ngu, hotwords
        )
    if plan.get('access_token'):
        available['chatgpt'] = lambda: chatgpt_nghe(
            data, ten_file, plan['access_token'], plan.get('account_id') or '', ngon_ngu, hotwords
        )
    if keys.get('openai'):
        available['openai'] = lambda: openai_nghe(
            data, ten_file, keys['openai'], '', ngon_ngu, hotwords
        )
    if keys.get('gemini'):
        available['gemini'] = lambda: gemini_nghe(
            data, ten_file, keys['gemini'], '', ngon_ngu, hotwords
        )
    queue = []
    for name in [*(order or ()), *LISTEN_ORDER]:
        if name in available and name not in (queued for queued, _ in queue):
            queue.append((name, available[name]))
    if local is not None:
        queue.append(('local', lambda: local(data, ten_file, _language_hint(ngon_ngu))))
    if not queue:
        return _failed('thieu_key')
    outcome = {}
    for name, hear in queue:
        outcome = await hear()
        if outcome.get('ok') or outcome.get('ly_do') not in _TRY_NEXT:
            return dict(outcome, ear=name)
        print(f'[stt] tai {name} hỏng ({outcome.get("ly_do")}), thử tai kế tiếp', file=sys.stderr)
    return outcome
