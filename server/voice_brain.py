"""The voice brain: a small, quick brain for spoken turns (Voice V2, voice-call-spec appendix A3).

The main brain starts a process, loads MCP and a long prompt, and needs 5 to 10 seconds before its
first word. Spoken turns therefore go to a lighter brain here that answers briefly. When a request
needs data, tools, files, memory or an outside action, that brain answers with one line
`NAOTA_ASK_MAIN: <request>` and main.py runs the request on the main brain as usual.

Brains available:
  - AntigravityVoiceBrain: one `agy --input-format stream-json` process kept alive for the call.
    Measured: 4.2 s for the first turn (start-up), 1.3 to 2.0 s afterwards, streamed through
    `step_update.text_delta`. Runs on the user's Google plan, no API key.
  - Codex, Claude and Grok brains on the plans signed in on the Models page.
  - ApiVoiceBrain: Groq, Gemini, OpenAI or OpenRouter through the stream helpers in engine.py.

One brain per web chat session, closed after IDLE_S seconds of silence. Never imports main.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import os
import re
import sys
import time
from typing import AsyncIterator, Callable, Dict, List, Optional

import winproc  # silent child processes on Windows (canary test_windows_no_console)
import localefmt
import nghe_sua
import phien_am

# ---- Command lines a voice answer may carry; none of them is ever spoken ----
MARKER = 'NAOTA_ASK_MAIN:'
# Shortcut for pure screen control: the voice brain emits it, the server drives the dashboard
# directly and the main brain is never woken (see parse_ui).
UI_MARKER = 'NAOTA_UI:'
UI_ACTIONS = ('open_page', 'open_group', 'sidebar', 'scroll')
# First line of every answer: the user's sentence as the voice brain understood it (speech
# recognition garbles English words). The server lifts it out, puts it in place of the user's
# message in the session store and the chat, and never reads it aloud (parse_nghe, split_speakable).
NGHE_MARKER = 'NAOTA_NGHE:'
# Noise gate. The microphone is always open, so a TV, someone else in the room or mumbling also
# becomes a turn. The brain that already writes the NAOTA_NGHE line may answer with only this line
# when nothing was said to Naota; the server then drops the turn: no speech, no chat bubble
# (run_voice_turn in main.py).
BO_QUA_MARKER = 'NAOTA_BO_QUA:'
MARKERS = (MARKER, UI_MARKER, NGHE_MARKER, BO_QUA_MARKER)

IDLE_S = 300.0
TURN_TIMEOUT_S = 90.0
HISTORY_N = 10
# Choices of the "Voice mode and brain" card. The single source: the Settings page draws from it
# (GET /voice/options) and saving (POST /settings) accepts exactly these values. Two separate lists
# are how "Save looked fine, F5 lost it" happens.
MODES = ('standard', 'fast', 'live')


def _provider(label, key_field='', default_model=''):
    return {'label': label, 'key_field': key_field, 'default_model': default_model}


# An empty key_field runs on a plan the user is signed in to; no API key involved.
BRAIN_PROVIDERS = {
    '': _provider('Bộ não chính (như gõ chữ)'),
    'antigravity': _provider('Antigravity CLI (gói Google)'),
    # Plan brains (Voice V3, spec section 13): the voice layer only needs a model that answers
    # briefly and quickly, so any of them fits.
    'codex': _provider('ChatGPT (gói ChatGPT, qua Codex)'),
    'claude': _provider('Claude Code (gói Claude)', default_model='haiku'),
    'grok': _provider('Grok Build (gói SuperGrok / X Premium+)'),
    'groq': _provider('Groq (API)', 'groq_api_key', 'openai/gpt-oss-120b'),
    'gemini': _provider('Google Gemini (API)', 'gemini_api_key', 'gemini-2.5-flash'),
    'openai': _provider('OpenAI (API)', 'openai_api_key', 'gpt-4o-mini'),
    'openrouter': _provider('OpenRouter', 'openrouter_key', 'google/gemini-2.5-flash'),
}

STT_PROVIDERS = {
    'browser': {'label': 'Trình duyệt (Web Speech, miễn phí)', 'key_field': ''},
    'groq': {'label': 'Groq Whisper (chính xác hơn)', 'key_field': 'groq_api_key'},
}

# Brains that need an API key (the plan brains are not in here).
PROVIDERS = tuple(name for name, spec in BRAIN_PROVIDERS.items() if spec['key_field'])

# The instructions are written once as templates; the command markers are filled in below so the
# prompt can never drift from the constants the parsers look for.
_PROMPT_TEMPLATE = (
    'Bạn là Naota, trợ lý cá nhân, đang NÓI CHUYỆN BẰNG GIỌNG với người dùng. Trả lời như '
    'người đang nói: ngắn (1 đến 3 câu), tự nhiên, không markdown, không gạch đầu dòng, không '
    'emoji, không dấu gạch dài. Mặc định trả lời bằng tiếng Việt. Chỉ đổi ngôn ngữ khi người '
    'dùng nói rõ một câu có nghĩa bằng ngôn ngữ khác hoặc yêu cầu đổi; câu chép âm thanh pha '
    'tiếng lạ vô nghĩa thì xin nhắc lại bằng tiếng Việt. XƯNG HÔ theo đúng cách người dùng '
    'đang xưng hô với bạn (họ xưng thế nào thì đáp lại cho khớp), không tự đổi sang cách '
    'khác.\n'
    'Bạn KHÔNG có tool và KHÔNG biết dữ liệu sống. Khi người dùng HỎI hoặc YÊU CẦU RÕ một thứ '
    'cần: số liệu kinh doanh, lịch, email, file hay ghi chú trong brain, ký ức dài hạn, tạo '
    'việc trên trang Việc, nhắc hẹn, mở app, gửi tin, hay bất cứ hành động nào ra ngoài, thì '
    'KHÔNG đoán và KHÔNG bịa. CHỈ GIAO khi câu đó thật sự là lời nhờ làm hay hỏi dữ liệu. '
    "Nhắc tới chữ 'việc', 'công việc', 'task', kể chuyện công việc, than thở, bàn kế hoạch, "
    'suy nghĩ thành tiếng, hỏi ý kiến: đều KHÔNG phải lời nhờ, trả lời thẳng. Không chắc họ '
    "muốn làm ngay hay chỉ đang nói chuyện thì HỎI LẠI một câu ngắn (ví dụ 'Anh muốn em làm "
    "luôn không?'), đừng giao. Khi giao, trả lời đúng khuôn này: MỘT câu xác nhận ngắn, tự "
    "nhiên ở dòng đầu (kiểu 'Ừ, để xem ngay.', 'Rồi, kiểm tra ngay đây.', xưng hô theo người "
    'dùng), rồi một dòng riêng bắt đầu bằng {ask} theo sau là yêu cầu ĐẦY ĐỦ, tự đứng được '
    '(bộ não chính không nghe cuộc nói chuyện này) để bộ não chính của Naota thực hiện. Không '
    'viết gì sau dòng đó. Việc đó chạy NỀN như một việc riêng: kết quả tự hiện trong khung '
    'chat khi xong, còn bạn vẫn trò chuyện tiếp bình thường. Mỗi lời nhờ chỉ giao MỘT lần: '
    'câu nói tiếp, câu nhắc lại, câu hỏi tiến độ hay câu cảm ơn về một việc đã giao thì KHÔNG '
    'giao lại. Người dùng hỏi tiến độ thì nói việc đang chạy, KHÔNG bịa kết quả.\n'
    'NGOẠI LỆ, làm NGAY không nhờ bộ não chính: khi người dùng chỉ bảo ĐIỀU KHIỂN MÀN HÌNH, '
    'hãy trả lời một câu ngắn xác nhận rồi xuống dòng ghi {ui} kèm lệnh:\n'
    '  {ui} open_page <id trang>   (mở một tab. Viết ID tiếng Anh; trong ngoặc là nhãn người '
    'dùng nhìn thấy và hay đọc lên: home (Naota), chat (trò chuyện), files (tệp tin), learn '
    '(tự học), terminal, workspace (cộng sự, trợ lý, quy trình), chatbots (chatbot), skills '
    '(kỹ năng), plugins (công cụ), tasks (nhiệm vụ: việc, việc định kỳ, nhắc hẹn), mcp (kết '
    'nối), packs (Naota Store), channels (kênh), models, usage (mức dùng), settings (cài '
    'đặt), pet (linh vật), logs (cập nhật), account (tài khoản))\n'
    '  {ui} open_group <id nhóm>   (BUNG một mục đang gập trên thanh bên mà không đổi trang: '
    'bo_nao (Bộ não), code (Code), nang_luc (Năng lực), viec (Việc), ket_noi (Kết nối), '
    'he_thong (Hệ thống))\n'
    '  {ui} sidebar open | close    (bung hay thu gọn cả thanh bên)\n'
    '  {ui} scroll top | bottom     (cuộn THỨ NGƯỜI DÙNG ĐANG XEM: có trang nội dung mở thì '
    'cuộn trang đó, không thì cuộn khung chat. Chỉ khi họ nói RÕ mới đổi thành page_top | '
    'page_bottom (ép cuộn trang) hay chat_top | chat_bottom (ép cuộn khung chat))\n'
    'Chỉ dùng khuôn này cho việc thuần giao diện. Muốn biết NỘI DUNG bên trong trang thì vẫn '
    'phải nhờ bộ não chính.\n'
    'NGOẠI LỆ THỨ HAI, tuyệt đối: khi người dùng bảo DỪNG hay HUỶ việc nền đang chạy (dừng '
    'việc ngầm, tạm dừng tìm kiếm ngầm, huỷ tác vụ...), TUYỆT ĐỐI KHÔNG giao việc mới. Giao '
    'việc để đi dừng một việc khác là đẻ thêm đúng thứ họ đang muốn bỏ. Chỉ trả lời một câu '
    'ngắn xác nhận, không kèm dòng lệnh nào; hệ thống đã tự huỷ trước khi bạn kịp nói.\n'
    'Chuyện trò thường, hỏi ý kiến, giải thích khái niệm, tính nhẩm, chuyển ngữ: trả lời '
    'thẳng.\n'
    'Câu của người dùng đến từ MÁY NGHE GIỌNG NÓI, và họ hay nói lẫn tiếng Việt với tiếng '
    "Anh, nên từ hay bị chép thành từ GẦN ÂM: tên bạn (Naota) thành 'Nauta', 'Nota', 'Nau "
    "ta'; từ tiếng Anh, tên công cụ, tên dự án, tên sản phẩm thành một từ nghe na ná. Hãy "
    'HIỂU CÂU THEO NGỮ CẢNH cuộc trò chuyện. DÒNG ĐẦU TIÊN luôn là {heard} rồi câu người dùng '
    'ĐÚNG NHƯ HỌ ĐỊNH NÓI trên một dòng, bỏ khối ngữ cảnh giao diện nếu có: chép lại nguyên '
    'văn, CHỈ thay từ nghe sai bằng từ gần âm đúng với ngữ cảnh (từ tiếng Anh viết đúng chính '
    "tả tiếng Anh, ví dụ 'huyết áp Action', 'khít half action' là 'GitHub Actions', 'mô đồ' "
    "là 'Models'); giữ nguyên tiếng Việt, xưng hô, thứ tự, số, từ phủ định; không dịch, không "
    'tóm tắt, không thêm bớt ý; không chắc thì chép y nguyên. Hệ thống tự kiểm lại dòng này, '
    'sửa quá tay thì bị bỏ. Từ dòng thứ hai mới trả lời hoặc dùng {ask} hay {ui}, và trả lời '
    'theo câu đã hiểu đó: không bám nghĩa đen của từ nghe sai, không nói người dùng đã nói '
    "'Nauta', không bình luận về từ nghe sai. Câu vẫn không rõ nghĩa thì hỏi lại ngắn bằng "
    "tiếng Việt, không tự đoán tên người khác hay đổi giọng đọc. Người dùng nói dùng 'vâng' "
    "thay 'ừ' là yêu cầu cách đáp lễ phép; không suy thành đổi danh tính sang người tên Vân. "
    'Ưu tiên xưng em, gọi người dùng là anh và đáp vâng.\n'
    'Bạn chỉ có bản chép chữ, không có bằng chứng ai nói hay tiếng nào là tạp âm. Không đoán '
    'tiếng TV, không cắt hoặc bỏ lượt vì câu ngắn, đổi chủ đề hay lẫn ngôn ngữ. Giữ nguyên '
    'lời đã nhận; thiếu ý thì hỏi lại ngắn bằng tiếng Việt.'
)

# Sent on every turn, also to a live brain still holding an older prompt, so it never drops
# speech that was already accepted.
_KEEP_ALL_TEMPLATE = (
    '[GHI CHÚ HỆ THỐNG: lượt này đã được nhận vào hội thoại. Chép ĐỦ câu họ nói ở dòng '
    '{heard} (chỉ được thay từ nghe nhầm gần âm), không cắt bỏ phần nào, không suy đoán tạp '
    'âm từ chữ và không dùng {skip}.]'
)

# Told to the MAIN brain when the voice brain's rewrite was refused and the turn fell back to the
# raw transcript (main.run_voice_turn._giu_cau_goc). Seen in practice: "cave của clap Play" went
# straight to the main brain, which opened with "I take 'cave' to mean Cloudflare KV...", right but
# padded. The voice brain's reading is left out on purpose: it was refused because it might have
# flipped the meaning ("don't send" into "send").
_MISHEARD_TEMPLATE = (
    '[GHI CHÚ HỆ THỐNG: câu trên đến từ MÁY NGHE giọng nói, từ tiếng Anh hay bị chép thành từ '
    'gần âm ("cave" là KV, "clap Play" là Cloudflare). Tự hiểu theo nghĩa hợp ngữ cảnh nhất '
    'rồi TRẢ LỜI THẲNG vào việc, KHÔNG giải thích hay bình luận chuyện nghe nhầm (đừng nói '
    '"em hiểu X là Y"). Chỉ hỏi lại khi thật sự không đoán được. Việc tác động ra ngoài (gửi '
    'tin, đăng bài, tiêu tiền, xoá) vẫn nói lại ngắn điều sắp làm và hỏi xác nhận trước.]'
)

_MARKER_FIELDS = {'ask': MARKER, 'ui': UI_MARKER, 'heard': NGHE_MARKER, 'skip': BO_QUA_MARKER}
SYSTEM_PROMPT = _PROMPT_TEMPLATE.format(**_MARKER_FIELDS)
GHI_CHU_TAT_LOC = _KEEP_ALL_TEMPLATE.format(**_MARKER_FIELDS)
GHI_CHU_CAU_NGHE = _MISHEARD_TEMPLATE.format(**_MARKER_FIELDS)


def _command_line(marker, body):
    """A regex for one whole line that starts with `marker`, capturing what follows it."""
    return re.compile(r'^[ \t]*' + re.escape(marker) + r'[ \t]*' + body, re.M)


_ASK_LINE = _command_line(MARKER, r'(.+?)[ \t]*$')
_HEARD_LINE = _command_line(NGHE_MARKER, r'(.*?)[ \t]*(?:\n|$)')
_SKIP_LINE = _command_line(BO_QUA_MARKER, r'(.*?)[ \t]*$')
_UI_LINE = _command_line(UI_MARKER, r'(.+?)[ \t]*$')
_WORD_TOKEN = re.compile(r"[+−-]?\d+(?:[.,:/-]\d+)*%?|[^\W\d_]+(?:['’][^\W\d_]+)?", re.U)

# ---- Guard rails for the voice brain's rewrite of what was heard ----
# Measured on real pairs: "mô đồ"/Models 0.6, "web kếch"/Webcake 0.77, "com pô si ô"/Composio 1.0
# (4 syllables); pairs that change meaning: "trả lời"/"trở thành" 0.4, "khách"/"sếp" 0.33,
# "email"/"Zalo" 0.25. Short words that sound alike ("vâng"/"Vân") are still stopped by
# nghe_sua.KHOA_MIN_MO. When in doubt the main brain gets the raw words and reads them in context.
REWRITE_MIN_SIMILARITY = 0.6
MAX_SPAN_WORDS = 4
# Total words that may be replaced when the replacement is an ENGLISH term: half the sentence, at
# least 4, so a short sentence can still fix a name heard as three syllables ("anh hỏi về khít half
# action"). Vietnamese replacements keep the stricter cap (see safe_transcript_rewrite).
MIN_EDIT_ALLOWANCE = 4
# A span replaced by an English term may be this many syllables long.
MAX_SPAN_ENGLISH = 6
# A short word (under nghe_sua.KHOA_MIN_MO) may become an English word when the Vietnamese way of
# reading that word is at least this close: "cave" (read "cây") -> "KV" (read "cây vi") is 0.67.
SHORT_WORD_ENGLISH_SIMILARITY = 0.65


def _squashed(words) -> str:
    return ''.join(' '.join(words).split())


def _all_english(words) -> bool:
    return all(phien_am.la_tu_tieng_anh(word) for word in words)


def _reads_identically(heard: list, proposed: list) -> bool:
    """A short word may only be replaced by English words that a Vietnamese speaker reads exactly
    like what was heard ("mên" -> "main"). Vietnamese replacements keep the old wall: "vâng"
    never becomes "Vân"."""
    with contextlib.suppress(Exception):
        if proposed and _all_english(proposed):
            heard_plain = nghe_sua.bo_dau(_squashed(heard))
            if not heard_plain:
                return False
            return heard_plain == nghe_sua.bo_dau(_read_aloud(proposed))
    return False


def _read_aloud(words) -> str:
    """The words as a Vietnamese speaker would read them (phien_am), squashed together."""
    return _squashed([phien_am.doc_cum(' '.join(words))])


def _spelling_key(words):
    return nghe_sua.khoa_am(''.join(words))


def _spoken_similarity(heard: list, proposed: list) -> float:
    """Sound similarity using only the Vietnamese reading of both sides (phien_am), for short
    words."""
    with contextlib.suppress(Exception):
        heard_key = nghe_sua.khoa_am(_read_aloud(heard))
        proposed_key = nghe_sua.khoa_am(_read_aloud(proposed))
        return nghe_sua.do_giong(heard_key, proposed_key)
    return 0.0


def _sound_similarity(heard: list, proposed: list) -> float:
    """How alike the heard span and the proposed span sound.

    Two measures: the spelling key (nghe_sua.khoa_am), good for "Nauta" vs "Naota", and the way a
    Vietnamese speaker reads English (phien_am), needed because English spelling hides its sound:
    "huyết áp Action" vs "GitHub Actions" scores 0.6 on spelling but matches when read aloud.
    When Vietnamese is replaced by English, spelling compares two different kinds of thing ("việc"
    vs "Webhook" scored 0.67 and once slipped through, changing the page to open), so only the
    reading counts. Otherwise the higher of the two wins.
    """
    by_spelling = nghe_sua.do_giong(_spelling_key(heard), _spelling_key(proposed))
    try:
        by_reading = _spoken_similarity(heard, proposed)
        reading_only = _all_english(proposed) and not _all_english(heard)
    except Exception:
        return by_spelling
    return by_reading if reading_only else max(by_spelling, by_reading)


def _merged_proper_name(heard_raw, proposed_raw) -> bool:
    """ "Open Router" -> "OpenRouter": capitalised words merged into one CamelCase name."""
    return all(re.fullmatch(r'[A-Z][a-zA-Z]*', word) for word in heard_raw) and all(
        re.fullmatch(r'[A-Z][a-z]+[A-Z][a-zA-Z]*', word) for word in proposed_raw
    )


def _judge_replacement(heard_raw, proposed_raw):
    """Verdict on one replaced span of the transcript.

    Returns None to refuse the whole rewrite, otherwise the cost (vietnamese_words, english_words)
    of accepting it; a pure merge of words costs nothing.
    """
    heard = [word.casefold() for word in heard_raw]
    proposed = [word.casefold() for word in proposed_raw]
    # An English term may span more syllables: a three-word name can be heard as five or six
    # Vietnamese syllables ("Quốc cơ ford plat form" -> "Workers for Platforms").
    english = _all_english(proposed_raw)
    span_cap = MAX_SPAN_ENGLISH if english else MAX_SPAN_WORDS
    if max(len(heard), len(proposed)) > span_cap:
        return None
    touches_protected = any(word in nghe_sua.PROTECTED_WORDS for word in heard + proposed)
    if ''.join(heard) == ''.join(proposed):
        # Joining compound names is fine; merging command or negation words is not. Lowercase
        # brand repairs still rely on explicit hotwords.
        if _merged_proper_name(heard_raw, proposed_raw) or not touches_protected:
            return 0, 0
        return None
    if touches_protected or any(char.isdigit() for word in heard + proposed for char in word):
        return None
    shortest = min(len(_spelling_key(heard)), len(_spelling_key(proposed)))
    if shortest < nghe_sua.KHOA_MIN_MO:
        close_reading = (
            english and _spoken_similarity(heard_raw, proposed_raw) >= SHORT_WORD_ENGLISH_SIMILARITY
        )
        if not _reads_identically(heard_raw, proposed_raw) and not close_reading:
            return None
    if _sound_similarity(heard_raw, proposed_raw) < REWRITE_MIN_SIMILARITY:
        return None
    if english:
        return 0, len(proposed)
    return max(len(heard), len(proposed)), 0


def safe_transcript_rewrite(original: str, proposed: str) -> str:
    """Accept the voice brain's spelling repairs of the transcript, or keep the original.

    Conservative on purpose: text alone cannot prove which audio was noise, so words may be
    repaired but never dropped or added (whole-turn noise is handled elsewhere). Paths, emails,
    numbers and identifiers must stay exact. The UI context prefix is not speech and always comes
    from the original.
    """
    original = str(original or '')
    accepted = _accepted_rewrite(original, str(proposed or '').strip())
    return original if accepted is None else accepted


def _accepted_rewrite(original: str, proposed: str):
    """The rewritten transcript when every check passes, else None."""
    prefix, speech = nghe_sua.split_ui_context(original)
    their_prefix, candidate = nghe_sua.split_ui_context(proposed)
    if their_prefix and their_prefix.strip() != prefix.strip():
        return None
    plausible = (
        candidate
        and not any(marker in candidate for marker in MARKERS)
        and nghe_sua.VERBATIM.findall(speech) == nghe_sua.VERBATIM.findall(candidate)
    )
    if not plausible:
        return None
    heard_words = _WORD_TOKEN.findall(speech)
    new_words = _WORD_TOKEN.findall(candidate)
    costs = _rewrite_costs(heard_words, new_words) if heard_words and new_words else None
    if costs is None:
        return None
    # Two caps. Vietnamese replacements are where meaning flips ("trả lời vâng" -> "trở thành
    # Vân"), so they keep a third of the sentence, at least 2. English terms may take half, at
    # least 4, counted in English words, since one name heard as many syllables is common.
    vietnamese_cost, english_cost = costs
    word_count = len(heard_words)
    within_caps = vietnamese_cost <= max(2, word_count // 3) and (
        vietnamese_cost + english_cost <= max(MIN_EDIT_ALLOWANCE, word_count // 2)
    )
    return prefix + candidate if within_caps else None


def _rewrite_costs(heard_words, new_words):
    """(vietnamese, english) cost of the word replacements, None when any span is refused."""
    matcher = difflib.SequenceMatcher(
        None,
        [word.casefold() for word in heard_words],
        [word.casefold() for word in new_words],
        autojunk=False,
    )
    vietnamese_cost = english_cost = 0
    for tag, h_from, h_to, n_from, n_to in matcher.get_opcodes():
        if tag == 'equal':
            continue
        # Words dropped or added refuse the rewrite, however long the rest still is.
        verdict = None
        if tag == 'replace':
            verdict = _judge_replacement(heard_words[h_from:h_to], new_words[n_from:n_to])
        if verdict is None:
            return None
        vietnamese_cost += verdict[0]
        english_cost += verdict[1]
    return vietnamese_cost, english_cost


# ---- Reading the command lines out of an answer ----
def parse_nghe(text: str):
    """Return (rest, understood sentence or None) for the `NAOTA_NGHE:` line.

    The line should come first but is looked for anywhere, because small models sometimes put it
    after their acknowledgement. The whole line, newline included, is removed from the rest. An
    empty sentence counts as none.
    """
    body = str(text or '')
    found = _HEARD_LINE.search(body)
    if found is None:
        return body, None
    rest = body[: found.start()] + body[found.end() :]
    return rest, found.group(1).strip() or None


def parse_bo_qua(text: str):
    """The skip reason (possibly empty) when the answer has a `NAOTA_BO_QUA:` line, else None.

    Searched anywhere, since a small model may write the NAOTA_NGHE line first and decide to skip
    after. An empty reason still skips: the line itself is the decision, the reason is for logs.
    Unlike the other parsers no remainder is returned: a skipped turn throws its answer away.
    """
    found = _SKIP_LINE.search(str(text or ''))
    if found is None:
        return None
    return found.group(1).strip()


def tach_nghe_dau(text: str):
    """parse_nghe for the middle of a stream: only the first, already finished line is looked at
    (call it once the first newline arrived). A first line that is not the marker leaves the text
    as it is."""
    body = str(text or '')
    newline = body.find('\n')
    if newline < 0:
        return body, None
    first = body[:newline].lstrip()
    if not first.startswith(NGHE_MARKER):
        return body, None
    understood = first[len(NGHE_MARKER) :].strip()
    return body[newline + 1 :], understood or None


def parse_marker(text: str):
    """Return (what to say while waiting, request for the main brain or None)."""
    body = str(text or '')
    found = _ASK_LINE.search(body)
    if found is None:
        return body.strip(), None
    return body[: found.start()].strip(), found.group(1).strip()


def parse_ui(text: str):
    """Return (what to say, (action, target) or None) for a `NAOTA_UI:` line.

    Opening a tab needs no data. It used to go through `NAOTA_ASK_MAIN` to the main brain, which
    carries the whole conversation (sometimes over 200 thousand tokens), so "open the Models page"
    took tens of seconds. With this line the server drives the dashboard itself and the only delay
    left is the voice brain's own.
    """
    body = str(text or '')
    found = _UI_LINE.search(body)
    if found is None:
        return body.strip(), None
    words = found.group(1).strip().split(None, 1)
    action = words[0].strip().lower()
    if action not in UI_ACTIONS:
        # An invented action is ignored, without swallowing the sentence.
        return body.strip(), None
    target = words[1].strip() if len(words) > 1 else ''
    spoken = (body[: found.start()] + body[found.end() :]).strip()
    return spoken, (action, target)


# ---- Cutting a stream into pieces the speaker can read ----
# An unfinished stretch longer than this is cut at its last comma or space, so one long sentence
# cannot keep the speaker silent.
SPEAK_MAX = 220
# CJK stops (。！？) take no space after them, so they end a sentence on their own.
_SENTENCE_END = re.compile(r"[.!?…]+[\"'”’)\]]*(?=\s|$)|[。！？]+[\"'”’」』）)\]]*")


def _last_sentence_end(partial: str) -> int:
    end = -1
    for found in _SENTENCE_END.finditer(partial):
        end = found.end()
    return end


def split_speakable(text: str, start: int, final: bool = False):
    """Cut the text from `start` into pieces the speaker can read; return (pieces, new position).

    The fast lane used to push every stream delta (a few words) as its own frame, and the browser
    makes one TTS request per frame: dozens of Edge requests, each with its own network delay, so
    speech came out choppy. Now a piece is released only once its sentence is closed (. ! ? … or a
    newline), or when an open stretch passes SPEAK_MAX and can be cut at a comma or space; `final`
    flushes whatever remains.

    Command lines (`NAOTA_ASK_MAIN:` and the rest) never reach the speaker: a new line that could
    still turn into a marker is held back until it is clear, and a marker line is dropped whole.
    """
    pieces: List[str] = []
    position = start
    # Every finished line first.
    newline = text.find('\n', position)
    while newline >= 0:
        line_begin = text.rfind('\n', 0, position) + 1
        whole_line = text[line_begin : newline + 1]
        piece = text[position : newline + 1]
        position = newline + 1
        if piece.strip() and not whole_line.lstrip().startswith(MARKERS):
            pieces.append(piece)
        newline = text.find('\n', position)
    if position >= len(text):
        return pieces, position
    # Then the open last line.
    head = text[text.rfind('\n', 0, position) + 1 :].lstrip()
    if final:
        if head.startswith(MARKERS):
            return pieces, len(text)
        rest = text[position:]
        if rest.strip():
            pieces.append(rest)
        return pieces, len(text)
    if any(marker.startswith(head) or head.startswith(marker) for marker in MARKERS):
        return pieces, position  # might be a command line: wait for more
    while position < len(text):
        rest = text[position:]
        end = _last_sentence_end(rest)
        if end <= 0 and len(rest) >= SPEAK_MAX:
            cut = max(rest.rfind(',', 0, SPEAK_MAX), rest.rfind(' ', 0, SPEAK_MAX))
            end = cut + 1 if cut > 20 else 0
        if end <= 0:
            break  # the sentence is still open: wait for more words
        pieces.append(rest[:end])
        position += end
    return pieces, position


# ---- Building the first message of a brain ----
def _recent(history):
    return (history or [])[-HISTORY_N:]


def seed_text(history: List[dict], text: str, with_prompt: bool = True, system: str = '') -> str:
    """First message of a new process or thread: the instructions (for engines without a separate
    system prompt), the last few turns of the session and what was just said. Shared by agy,
    Claude and Grok. `system` is the brain's own prompt (a partner call, see voice_persona); empty
    means SYSTEM_PROMPT."""
    sections = []
    if with_prompt:
        sections.append('[HƯỚNG DẪN CHO LƯỢT NÓI CHUYỆN NÀY]\n' + (system or SYSTEM_PROMPT))
    earlier = [turn for turn in _recent(history) if str(turn.get('content') or '').strip()]
    if earlier:
        sections.append('[MẤY LƯỢT GẦN NHẤT TRONG PHIÊN NÀY]')
        for turn in earlier:
            speaker = 'Naota' if turn.get('role') == 'assistant' else 'Người dùng'
            sections.append(f'{speaker}: {str(turn.get("content"))[:1500]}')
    sections.append('[NGƯỜI DÙNG VỪA NÓI]\n' + str(text or ''))
    return '\n\n'.join(sections)


def build_messages(history: List[dict], text: str, system: str = SYSTEM_PROMPT) -> List[dict]:
    messages = [{'role': 'system', 'content': system}]
    for turn in _recent(history):
        content = str(turn.get('content') or '').strip()
        if not content:
            continue
        role = 'assistant' if turn.get('role') == 'assistant' else 'user'
        messages.append({'role': role, 'content': content[:2000]})
    messages.append({'role': 'user', 'content': str(text or '')})
    return messages


def _fail(vi: str, en: str) -> RuntimeError:
    return RuntimeError(localefmt.chu(vi, en))


class VoiceBrain:
    provider = ''
    model = ''
    # The prompt this brain speaks with. A call from a partner's chat replaces it with that
    # partner's (_make, conf "system"), so subclasses read self.system, never SYSTEM_PROMPT.
    system = SYSTEM_PROMPT

    def __init__(self, model: str = ''):
        self.model = model
        self._lock = asyncio.Lock()
        self._mark_used()

    def _mark_used(self):
        """Note activity; the reaper closes brains that stay unused for IDLE_S seconds."""
        self.last_used = time.time()

    async def stream(
        self, text: str, history: List[dict]
    ) -> AsyncIterator[str]:  # pragma: no cover
        raise NotImplementedError
        yield ''

    async def close(self) -> None:
        return None


class ApiVoiceBrain(VoiceBrain):
    """Groq, Gemini, OpenAI or OpenRouter through engine.<provider>_stream."""

    def __init__(
        self, provider: str, api_key: str, model: str, stream_fn: Optional[Callable] = None
    ):
        super().__init__(model)
        self.provider = provider
        self.api_key = api_key
        self._injected_stream = stream_fn

    def _streamer(self):
        if self._injected_stream:
            return self._injected_stream
        import engine

        by_provider = {
            'groq': engine.groq_stream,
            'gemini': engine.gemini_stream,
            'openai': engine.openai_stream,
            'openrouter': engine.openrouter_stream,
        }
        return by_provider[self.provider]

    async def stream(self, text: str, history: List[dict]) -> AsyncIterator[str]:
        self._mark_used()
        messages = build_messages(history, text, self.system)
        async with self._lock:
            async for event in self._streamer()(self.api_key, self.model, messages, 'off'):
                kind = event.get('type')
                if kind == 'error':
                    detail = event.get('content') or localefmt.chu('lỗi provider', 'provider error')
                    raise RuntimeError(str(detail))
                if kind == 'text' and event.get('content'):
                    yield event['content']


def _turn_deadline() -> float:
    """Wall-clock moment a turn gives up waiting for the brain."""
    return time.time() + TURN_TIMEOUT_S


def _agy_account_env():
    """Environment for a voice `agy` on the Antigravity account runs use now (the one whose
    models /voice/options lists). None for account 1: the spawn then uses
    `child_env.for_engine()`, the server environment without Naota's secrets, like every other
    `agy` turn."""
    try:
        import config as _cfg
        import plan_accounts

        model_settings = _cfg.read_settings().get('model') or {}
        extra = plan_accounts.run_env(model_settings, 'antigravity-cli')[1]
    except Exception:  # noqa: BLE001
        return None
    if not extra:
        return None
    import child_env

    return {**child_env.for_engine(), **extra}


def _engine_env():
    import child_env

    return child_env.for_engine()


class _ThreadBrain(VoiceBrain):
    """A brain that keeps one conversation open across turns (a live agy process, a Claude
    client). The first message of each new thread carries the recent history."""

    def __init__(self, model: str = ''):
        super().__init__(model)
        self._new_thread()

    def _new_thread(self):
        self._seeded = False
        self.turns = 0

    def _outgoing(self, history, text, with_prompt):
        """What to send for this turn: the bare text once the thread is seeded, else the seed."""
        first_turn = not self._seeded
        self._seeded = True
        self.turns += 1
        if first_turn:
            return seed_text(history, text, with_prompt=with_prompt, system=self.system)
        return text


class AntigravityVoiceBrain(_ThreadBrain):
    """One long-lived `agy` process fed one turn at a time as NDJSON on stdin.

    The stdin format was found by probing (help does not show it):
    `{"event":"user","message":{"role":"user","content":"..."}}`. Other event names are ignored
    and a string `message` makes the process exit. Output events: `init`, `step_update` (with
    text_delta when step_type=agent_response) and `result` (status SUCCESS|ERROR, response, error).

    `agy` has no system prompt flag, so the instructions lead the first turn of every process,
    followed by the last turns of the session so the thread survives a restart.
    """

    provider = 'antigravity'

    def __init__(self, model: str = '', cli_path: str = '', spawn: Optional[Callable] = None):
        super().__init__(model)
        self.cli_path = cli_path
        self._spawn = spawn  # tests inject a fake process here
        self.proc = None

    def _command(self) -> List[str]:
        command = [self.cli_path]
        if self.model:
            command.extend(['--model', self.model])
        command.extend(['--input-format', 'stream-json', '--output-format', 'stream-json'])
        return command

    def _running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def _ensure(self):
        if self._running():
            return
        if self._spawn:
            self.proc = await self._spawn(self._command())
        elif not self.cli_path:
            raise _fail(
                'Chưa cài Antigravity CLI (agy).', 'Antigravity CLI (agy) is not installed.'
            )
        else:
            self.proc = await asyncio.create_subprocess_exec(
                *self._command(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=_agy_account_env() or _engine_env(),
                **winproc.kwargs_no_window(),
            )
        self._new_thread()

    async def _give_up(self, vi: str, en: str):
        await self.close()
        raise _fail(vi, en)

    async def _next_event(self, deadline: float):
        """The next JSON event from the process (None for an unreadable line). A silent or dead
        process is closed and reported as an error."""
        remaining = deadline - time.time()
        silent = (
            'Antigravity không trả lời trong 90 giây.',
            'Antigravity did not answer within 90 seconds.',
        )
        if remaining <= 0:
            await self._give_up(*silent)
        try:
            raw = await asyncio.wait_for(self.proc.stdout.readline(), timeout=remaining)
        except asyncio.TimeoutError:
            await self._give_up(*silent)
        if not raw:
            await self._give_up(
                'Antigravity đóng tiến trình giữa chừng.', 'Antigravity closed the process midway.'
            )
        try:
            return json.loads(raw.decode('utf-8', 'ignore'))
        except Exception:
            return None

    async def stream(self, text: str, history: List[dict]) -> AsyncIterator[str]:
        self._mark_used()
        async with self._lock:
            await self._ensure()
            content = self._outgoing(history, text, with_prompt=True)
            request = {'event': 'user', 'message': {'role': 'user', 'content': content}}
            self.proc.stdin.write((json.dumps(request, ensure_ascii=False) + '\n').encode('utf-8'))
            await self.proc.stdin.drain()
            streamed = False
            deadline = _turn_deadline()
            while True:
                event = await self._next_event(deadline)
                if event is None:
                    continue
                if event.get('event') == 'step_update':
                    step = event.get('step_update') or {}
                    if step.get('step_type') == 'agent_response' and step.get('text_delta'):
                        streamed = True
                        yield str(step['text_delta'])
                elif event.get('event') == 'result':
                    outcome = event.get('result') or {}
                    if outcome.get('status') != 'SUCCESS':
                        reported = outcome.get('error') or localefmt.chu(
                            'Antigravity báo lỗi.', 'Antigravity reported an error.'
                        )
                        raise RuntimeError(str(reported))
                    if not streamed and outcome.get('response'):
                        yield str(outcome['response'])
                    return

    async def close(self) -> None:
        process, self.proc = self.proc, None
        self._seeded = False
        if process is None:
            return
        with contextlib.suppress(Exception):
            if process.stdin:
                process.stdin.close()
        with contextlib.suppress(Exception):
            if process.returncode is None:
                process.kill()
        # Wait for the exit so asyncio closes the pipes now, not after the event loop is gone
        # (Windows then prints "I/O operation on closed pipe" to stderr).
        with contextlib.suppress(Exception):
            await asyncio.wait_for(process.wait(), timeout=3.0)


# ---- Brains on the plans signed in on the Models page (Voice V3, spec section 13) ----
def _codex_creds():
    import openai_oauth

    return openai_oauth.valid_creds()


def codex_default_model() -> str:
    """Default Codex model: the first entry of the live 'openai-oauth' catalog (as
    main._codex_safe_model does). Empty lets the engine choose."""
    try:
        import config as cfgmod

        catalog = cfgmod.read_settings().get('model', {}).get('catalog', {})
        live = catalog.get('openai-oauth') or []
        return str(live[0]) if live else ''
    except Exception:
        return ''


def _chatgpt_main_resting() -> bool:
    """True while ChatGPT account 1 cannot be used: resting after running out of quota
    (model_routing), or paused after a lock (plan_ban), when every turn would be refused locally.
    The quick-reply brain only has account 1's token, so the Basic call path must skip it then."""
    try:
        import model_routing
        import plan_ban

        resting = bool(model_routing.resting_until('openai-oauth', 'main'))
        return resting or bool(plan_ban.paused('openai-oauth'))
    except Exception:  # noqa: BLE001
        return False


def _rest_chatgpt_main(ev: dict) -> None:
    """The quick-reply brain hit the ChatGPT plan limit: rest account 1 (for an hour, or until the
    reset time the provider gave) in the store chat and ChatGPT Live share, so the next call moves
    on instead of trying again."""
    try:
        import limit_learner
        import model_routing

        message = ' '.join(str(ev.get(field) or '') for field in ('raw', 'content', 'message'))
        limit = limit_learner.parse_subscription_limit(message, 'codex')
        if limit is None:
            return  # a context or rate limit, not the plan running out: nothing rests
        reset_at = float(getattr(limit, 'reset_epoch', 0) or 0)
        how_long = {'until': reset_at} if reset_at > time.time() else {'seconds': 3600}
        model_routing.mark_rest('openai-oauth', 'main', persist=True, **how_long)
        _AUTO_CACHE['at'] = 0.0  # the automatic brain choice must look again
    except Exception as exc:  # noqa: BLE001 - resting an account must never break a voice turn
        print(f'[voice brain] rest chatgpt: {type(exc).__name__}: {exc}', file=sys.stderr)


class CodexVoiceBrain(VoiceBrain):
    """ChatGPT on the signed-in plan (OAuth) through the Codex Responses backend: one HTTP stream
    per turn and no process to start, the quickest plan route. Same
    `engine.openai_responses_stream` the main brain uses, only with the short system prompt."""

    provider = 'codex'

    def __init__(
        self,
        model: str = '',
        creds_fn: Optional[Callable] = None,
        stream_fn: Optional[Callable] = None,
    ):
        super().__init__(model)
        self._injected_creds = creds_fn
        self._injected_stream = stream_fn

    def _streamer(self):
        if self._injected_stream:
            return self._injected_stream
        import engine

        return engine.openai_responses_stream

    async def stream(self, text: str, history: List[dict]) -> AsyncIterator[str]:
        self._mark_used()
        creds = (self._injected_creds or _codex_creds)() or {}
        token = creds.get('access_token')
        if not token:
            raise _fail(
                'Chưa kết nối ChatGPT (OAuth) ở trang Models.',
                'ChatGPT (OAuth) is not connected on the Models page.',
            )
        streamer = self._streamer()
        messages = build_messages(history, text, self.system)
        model = self.model or codex_default_model()
        async with self._lock:
            async for event in streamer(token, creds.get('account_id', ''), model, messages, 'off'):
                kind = event.get('type')
                if kind == 'text' and event.get('content'):
                    yield event['content']
                    continue
                if kind not in ('limit_exceeded', 'error'):
                    continue
                _rest_chatgpt_main(event)
                if kind == 'limit_exceeded':
                    raise _fail(
                        'ChatGPT hết hạn mức gói cho lượt này.',
                        'ChatGPT plan limit reached for this turn.',
                    )
                detail = event.get('content') or localefmt.chu('lỗi ChatGPT', 'ChatGPT error')
                raise RuntimeError(str(detail))


def claude_pieces(msg):
    """Turn one claude-agent-sdk message into [(kind, data)]: ('delta', text) from a StreamEvent
    (include_partial_messages), ('text', text) from an AssistantMessage, ('result', msg) from a
    ResultMessage. Classes are recognised by NAME so tests can feed fakes without the SDK."""
    kind = type(msg).__name__
    if kind == 'ResultMessage':
        return [('result', msg)]
    if kind == 'AssistantMessage':
        blocks = getattr(msg, 'content', None) or []
        return [
            ('text', str(block.text))
            for block in blocks
            if type(block).__name__ == 'TextBlock' and (getattr(block, 'text', '') or '').strip()
        ]
    if kind != 'StreamEvent':
        return []
    event = getattr(msg, 'event', None) or {}
    if not isinstance(event, dict) or event.get('type') != 'content_block_delta':
        return []
    delta = event.get('delta') or {}
    if delta.get('type') == 'text_delta' and delta.get('text'):
        return [('delta', str(delta['text']))]
    return []


class ClaudeVoiceBrain(_ThreadBrain):
    """Claude Code on the Claude plan: ONE ClaudeSDKClient kept for the whole call (like the agy
    process), with no tools, no MCP, no settings or CLAUDE.md and a bare system prompt of a few
    hundred tokens, so later turns cost only the model's own latency. The client holds the
    thread, so it remembers earlier turns."""

    provider = 'claude'

    def __init__(self, model: str = '', client_factory: Optional[Callable] = None):
        super().__init__(model)
        self._client_factory = client_factory  # tests inject a fake: async () -> client
        self.client = None

    def _sdk_options(self):
        import tempfile

        from claude_agent_sdk import ClaudeAgentOptions

        accepted = getattr(ClaudeAgentOptions, '__dataclass_fields__', {})
        options = {
            'system_prompt': self.system,
            'cwd': tempfile.gettempdir(),
            'permission_mode': 'bypassPermissions',
        }
        optional = {
            'tools': [],  # no built-in tools: the voice brain only talks
            'max_turns': 1,
            'setting_sources': [],  # no CLAUDE.md, no machine MCP: quick start
            'include_partial_messages': True,  # stream small pieces to the speaker
        }
        options.update({name: value for name, value in optional.items() if name in accepted})
        if self.model and 'model' in accepted:
            options['model'] = self.model
        with contextlib.suppress(Exception):
            import claude_cli

            binary = claude_cli.claude_cli_for_sdk()
            if binary and 'cli_path' in accepted:
                options['cli_path'] = binary
        if 'env' in accepted:
            options.update(self._sdk_env(options.get('env')))
        return ClaudeAgentOptions(**options)

    @staticmethod
    def _sdk_env(current):
        """The env option: the plan's sign-in, the account that should run now, then Naota's own
        secrets blanked (the SDK copies the server environment by itself, see child_env)."""
        env = current
        with contextlib.suppress(Exception):
            import claude_auth

            sign_in = claude_auth.env_cho_cli()
            if sign_in:
                env = {**os.environ, **sign_in}
        with contextlib.suppress(Exception):
            # The Claude account whose turn it is (the card's order), not always account 1.
            import config as _cfg
            import plan_accounts

            base = env or dict(os.environ)
            chosen = plan_accounts.claude_env(_cfg.read_settings().get('model') or {}, base)
            if chosen is not base:
                env = chosen
        import child_env

        return {'env': {**(env or {}), **child_env.blanked()}}

    async def _connect(self):
        if self.client is not None:  # already connected: the thread lives in this client
            return
        if self._client_factory:
            self.client = await self._client_factory()
        else:
            import claude_cli
            import claude_sdk_engine

            if not (claude_sdk_engine.sdk_available() and claude_cli.find_claude_cli()):
                raise _fail(
                    'Chưa cài hoặc chưa đăng nhập Claude Code (claude).',
                    'Claude Code (claude) is not installed or not signed in.',
                )
            from claude_agent_sdk import ClaudeSDKClient

            with contextlib.suppress(Exception):
                import claude_token_gate

                await claude_token_gate.xep_hang()
            self.client = ClaudeSDKClient(options=self._sdk_options())
            await self.client.connect()
        self._new_thread()

    async def stream(self, text: str, history: List[dict]) -> AsyncIterator[str]:
        self._mark_used()
        async with self._lock:
            await self._connect()
            # The system prompt travels as an SDK option, so the first turn only adds history.
            content = self._outgoing(history, text, with_prompt=False)
            streamed = False
            deadline = _turn_deadline()
            try:
                await self.client.query(content)
                replies = self.client.receive_response().__aiter__()
                while True:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    try:
                        message = await asyncio.wait_for(replies.__anext__(), timeout=remaining)
                    except StopAsyncIteration:
                        return
                    for kind, data in claude_pieces(message):
                        if kind == 'result':
                            if getattr(data, 'is_error', False):
                                reported = getattr(data, 'result', '') or localefmt.chu(
                                    'Claude báo lỗi.', 'Claude reported an error.'
                                )
                                raise RuntimeError(str(reported))
                            return
                        if kind == 'delta':
                            streamed = True
                            yield data
                        elif not streamed:
                            yield data
            except asyncio.TimeoutError:
                await self.close()
                raise _fail(
                    'Claude không trả lời trong 90 giây.',
                    'Claude did not answer within 90 seconds.',
                )
            except RuntimeError:
                raise
            except Exception as exc:
                await self.close()  # a broken client: reopen and reseed next time
                raise RuntimeError(f'Claude: {type(exc).__name__}: {exc}')

    async def close(self) -> None:
        client, self.client = self.client, None
        self._seeded = False
        if client is None:
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.disconnect(), timeout=5.0)


class GrokVoiceBrain(VoiceBrain):
    """Grok Build on SuperGrok / X Premium+: one headless `grok` turn per sentence, reusing one
    GrokCLI so `--resume` keeps the thread (and its memory). The CLI may return its text as a
    single `final`, which is acceptable for short spoken answers."""

    provider = 'grok'

    def __init__(self, model: str = '', cli_factory: Optional[Callable] = None):
        super().__init__(model)
        self._cli_factory = cli_factory
        self.cli = None

    def _ready_cli(self):
        if self.cli is not None:
            return
        if self._cli_factory:
            self.cli = self._cli_factory()
            return
        import grok_cli

        if not grok_cli.find_grok_cli():
            raise _fail(
                'Chưa cài Grok Build (grok). Cài rồi đăng nhập ở trang Models.',
                'Grok Build (grok) is not installed. Install it, then sign in on the Models page.',
            )
        import tempfile

        cli = grok_cli.GrokCLI(
            cwd=tempfile.gettempdir(),
            tag='voice',
            model=self.model or None,
            instructions=self.system,
        )
        cli.mode = 'suggest'
        cli.max_turns = 1
        cli.timeout = TURN_TIMEOUT_S
        self.cli = cli

    async def stream(self, text: str, history: List[dict]) -> AsyncIterator[str]:
        self._mark_used()
        async with self._lock:
            self._ready_cli()
            has_thread = getattr(self.cli, 'session_id', None)
            content = text if has_thread else seed_text(history, text, with_prompt=False)
            streamed = False
            async for event in self.cli.query(content):
                kind = event.get('type')
                # Grok Build emits `delta` pieces, so speech can start before the turn ends.
                if kind in ('text', 'delta') and event.get('content'):
                    streamed = True
                    yield event['content']
                elif kind == 'final':
                    if event.get('content') and not streamed:
                        yield str(event['content'])
                elif kind == 'error':
                    detail = event.get('content') or localefmt.chu(
                        'Grok báo lỗi.', 'Grok reported an error.'
                    )
                    raise RuntimeError(str(detail))

    async def close(self) -> None:
        self.cli = None


# ---- Background jobs of each voice session (Voice V3, spec section 14: talking apart from doing) ----
# When the voice brain emits NAOTA_ASK_MAIN, main.py runs the request on the main brain in the
# background and ends the voice turn at once so the user can keep talking. This ledger lets the
# voice brain say a job is still running instead of inventing a result or asking for it again.
_PENDING: Dict[str, List[dict]] = {}
PENDING_MAX_NOTE = 6


def _session_key(session_id) -> str:
    return str(session_id or 'default')


def _request_label(request) -> str:
    return str(request or '')[:300]


def note_task_start(session_id: str, request: str) -> int:
    jobs = _PENDING.setdefault(_session_key(session_id), [])
    jobs.append({'request': _request_label(request), 'at': time.time()})
    return len(jobs)


def note_task_done(session_id: str, request: str) -> None:
    key = _session_key(session_id)
    jobs = _PENDING.get(key) or []
    label = _request_label(request)
    match = next((index for index, job in enumerate(jobs) if job['request'] == label), None)
    if match is not None:
        del jobs[match]
    if not jobs:
        _PENDING.pop(key, None)


def pending_tasks(session_id: str) -> List[dict]:
    return list(_PENDING.get(_session_key(session_id)) or [])


# ---- "Stop the background job" is a COMMAND, not a new job ----
# A real loop once: "pause that background search" made Naota agree and then hand the main brain a
# NEW background job reading "stop the running background job"; saying it again spawned another.
# The voice brain's rule sends everything that needs action to the main brain, and stopping
# sounds like an action. So this is a hard rule, not a hint to the model: the sentence is
# recognised and the jobs are cancelled on the spot, immediately and without the model.
# It needs BOTH a stop word and words naming a background job: "dừng việc nhập liệu lại" alone is
# something else entirely.
_STOP_WORDS = (
    'dừng', 'tạm dừng', 'ngừng', 'huỷ', 'hủy', 'bỏ', 'tắt', 'thôi', 'dẹp', 'khoan làm',
    'stop', 'cancel', 'abort', 'kill', 'halt',
)  # fmt: skip
# Phrases that name a background job outright. Single words like "nền", "đang chạy", "task" or
# "job" were removed: they turned ordinary questions into stop commands ("Thôi được rồi, quảng cáo
# đang chạy thế nào?", "tắt nhạc nền đi", "bỏ qua chuyện đó, nền tảng nào bán tốt"), the question
# was lost and Naota replied that there was no background job.
_BACKGROUND_PHRASES = (
    'việc nền', 'viec nen', 'việc ngầm', 'viec ngam', 'chạy nền', 'chay nen', 'chạy ngầm',
    'chay ngam', 'tác vụ', 'tac vu', 'background',
)  # fmt: skip
# "ngầm" alone still means background ("dừng tìm kiếm ngầm"), as a whole word only.
_HIDDEN_WORD = re.compile(r'(?<!\w)(ngầm|ngam)(?!\w)')
# "việc ... đang chạy", e.g. "tắt việc tìm kiếm đang chạy".
_JOB_RUNNING = re.compile(r'(?<!\w)việc(?!\w).*(?<!\w)đang chạy(?!\w)')
# A question is not a command even with both parts ("thôi, việc ngầm đang chạy tới đâu rồi?").
_QUESTION = re.compile(
    r'\?\s*$|(?<!\w)(thế nào|ra sao|tới đâu|đến đâu|bao giờ|bao lâu|'
    r'xong chưa|chưa nhỉ|được chưa|có không|không nhỉ|how|what|when|status)(?!\w)'
)


def la_lenh_dung_viec(text: str) -> bool:
    """Is this sentence an order to stop the running background job? (pure, testable)

    All three are needed: a whole stop word, a phrase that names background work, and no
    question. Anything less returns False and the sentence takes the normal path: mistaking a
    question for a stop command loses the question, far worse than letting the model handle a
    rare stop sentence itself.
    """
    padded = ' ' + re.sub(r'\s+', ' ', str(text or '').lower().strip()) + ' '
    says_stop = padded.strip() and any(
        f' {word} ' in padded or f' {word},' in padded for word in _STOP_WORDS
    )
    if not says_stop:
        return False
    names_job = (
        any(phrase in padded for phrase in _BACKGROUND_PHRASES)
        or _HIDDEN_WORD.search(padded) is not None
        or _JOB_RUNNING.search(padded) is not None
    )
    return names_job and _QUESTION.search(padded.strip()) is None


# ---- Enforced on the SERVER: no duplicate jobs, no pile-up ----
# "Don't hand over the same job twice" used to be only a line in the note to the model. The
# voice model is small: hearing a repeat or a progress question it handed over an identical job,
# and every hand-over is a card on the Tasks page (seen: background jobs created all over).
VIEC_NEN_TOI_DA = 3  # voice background jobs running at once in one voice session
DUPLICATE_SIMILARITY = 0.8  # at or above this similarity (0..1) two requests are the same job


def _normalise_request(request) -> str:
    return re.sub(r'[^\w]+', ' ', str(request or '').lower()).strip()


def viec_trung(session_id: str, request: str) -> Optional[str]:
    """The running job that matches this request (its original wording), or None."""
    wanted = _normalise_request(request)
    if not wanted:
        return None
    for job in pending_tasks(session_id):
        running = _normalise_request(job.get('request'))
        if running and (running == wanted or _similar(running, wanted)):
            return job.get('request')
    return None


def _similar(running: str, wanted: str) -> bool:
    return difflib.SequenceMatcher(None, running, wanted).ratio() >= DUPLICATE_SIMILARITY


def day_viec_nen(session_id: str) -> bool:
    """Has this voice session reached its background job limit?"""
    return len(pending_tasks(session_id)) >= VIEC_NEN_TOI_DA


def pending_note(session_id: str, now: Optional[float] = None) -> str:
    """Note appended to what the user said before it goes to the voice brain; empty without
    background jobs."""
    jobs = pending_tasks(session_id)
    if not jobs:
        return ''
    clock = now or time.time()
    lines = [
        f'- {job["request"]} (giao {int(max(0, clock - job["at"]))} giây trước)'
        for job in jobs[-PENDING_MAX_NOTE:]
    ]
    header = (
        '[GHI CHÚ HỆ THỐNG: đang có việc chạy nền, kết quả sẽ TỰ hiện trong khung chat khi '
        'xong; đừng bịa kết quả, đừng giao lại việc trùng:\n'
    )
    return header + '\n'.join(lines) + ']'


# ---- The fast lane's latest failure, kept so it can be SAID, not just printed ----
# When the voice brain fails (CLI missing, no key, quota gone, offline) run_voice_turn falls back
# to the main brain so the turn is not mute. That is right, but the fallback used to leave only a
# stderr line and a status that the main brain's "thinking" line covered within milliseconds. The
# user turned on the mic, spoke and waited tens of seconds as if there were no fast lane, with no
# way to learn why. The latest failure is kept here: the chat says it in that turn, and the Voice
# card in Settings shows it until a fast-lane turn succeeds.
_LAST_FAILURE: Dict[str, object] = {}
_ERROR_MAX_CHARS = 300


def _one_line(err) -> str:
    return re.sub(r'\s+', ' ', str(err or '').strip())[:_ERROR_MAX_CHARS]


def ten_bo_nao(provider: str) -> str:
    """The label the user sees on the settings card, so the error names what they picked."""
    spec = BRAIN_PROVIDERS.get(str(provider or '').strip().lower()) or {}
    return spec.get('label') or str(provider or 'bộ não giọng')


def ghi_loi_lan_nhanh(provider: str, err, now: Optional[float] = None) -> dict:
    """Remember the fallback to the main brain that just happened; returns the record."""
    _LAST_FAILURE.clear()
    _LAST_FAILURE['provider'] = str(provider or '')
    _LAST_FAILURE['label'] = ten_bo_nao(provider)
    _LAST_FAILURE['error'] = _one_line(err)
    _LAST_FAILURE['at'] = float(now or time.time())
    return dict(_LAST_FAILURE)


def xoa_loi_lan_nhanh() -> None:
    """A fast-lane turn just succeeded, so the old failure no longer applies."""
    _LAST_FAILURE.clear()


def loi_lan_nhanh_gan_nhat() -> dict:
    return dict(_LAST_FAILURE)


def cau_roi_ve_bo_nao_chinh(provider: str, err) -> str:
    """The line shown IN THE CHAT when the fast lane falls back to the main brain.

    Three points and no more: what failed (the voice brain's name and its real error), what it
    means (this turn is slower because it went to the main brain) and where to fix it. No long
    dash and no blaming the user.
    """
    reason = _one_line(err) or localefmt.chu('không rõ lỗi', 'unknown error')
    name = ten_bo_nao(provider)
    # A bad model name is fixed in the Voice card's Model field, not on the Models page; "check
    # the Models page" made people think Antigravity had signed out.
    if re.search(r'\bmodel\b', reason, re.I):
        fix = localefmt.chu(
            'Chọn lại model ở Cài đặt, Giọng nói, Nâng cao.',
            'Pick the model again in Settings, Voice, Advanced.',
        )
    else:
        fix = localefmt.chu(
            'Kiểm tra bộ não này ở trang Models.', 'Check this brain on the Models page.'
        )
    said = localefmt.chu(
        f'Làn nhanh không chạy được: bộ não giọng {name} báo "{reason}". '
        'Lượt này đi bộ não chính nên chậm hơn bình thường. ',
        f'The fast lane could not run: voice brain {name} reported "{reason}". '
        'This turn went to the main brain, so it is slower than usual. ',
    )
    return said + fix


# ---- Session registry ----
_BRAINS: Dict[str, VoiceBrain] = {}
_REAPER: Optional[asyncio.Task] = None

# Automatic voice brain (voice-call-spec section 5): Settings no longer has a voice brain field.
# In fast mode with an empty brain_provider the first brain available on a plan the user already
# has is used, in this order; with none, speech goes to the main brain as before. A value saved by
# hand in an older version still wins.
PLAN_BRAINS = ('antigravity', 'codex', 'claude', 'grok')
_AUTO_TTL = 60.0
_AUTO_CACHE: Dict[str, object] = {'at': 0.0, 'key': None, 'value': ''}


def _chatgpt_signed_in(cfg) -> bool:
    oauth = ((cfg or {}).get('model') or {}).get('openai_oauth') or {}
    return bool(oauth.get('access_token') or oauth.get('refresh_token'))


def plan_brain_available(pid: str, cfg: dict) -> bool:
    """Can the voice brain on this plan run? Looks only at the machine and the saved sign-in
    state, never the network."""
    with contextlib.suppress(Exception):
        check = _PLAN_CHECKS.get(pid)
        if check is not None:
            return check(cfg)
    return False


def _antigravity_ready(cfg) -> bool:
    return bool(_antigravity_binary())


def _codex_ready(cfg) -> bool:
    return _chatgpt_signed_in(cfg) and not _chatgpt_main_resting()


def _claude_ready(cfg) -> bool:
    import claude_cli
    import claude_sdk_engine

    return bool(claude_sdk_engine.sdk_available() and claude_cli.find_claude_cli())


def _grok_ready(cfg) -> bool:
    import grok_cli

    return bool(grok_cli.find_grok_cli())


_PLAN_CHECKS = {
    'antigravity': _antigravity_ready,
    'codex': _codex_ready,
    'claude': _claude_ready,
    'grok': _grok_ready,
}


def brain_available(pid: str, cfg: dict) -> bool:
    """For the "quick-reply brain" choice: plan brains as plan_brain_available sees them, API
    brains by whether the Models page holds their key. No network."""
    spec = BRAIN_PROVIDERS.get(pid) or {}
    if not (pid and spec):
        return False
    field = spec['key_field']
    if field:
        return bool(((cfg or {}).get('model') or {}).get(field))
    return plan_brain_available(pid, cfg)


def auto_brain(cfg: dict) -> str:
    """The first available brain of PLAN_BRAINS, or "". Cached for 60 seconds: it runs on every
    spoken sentence, and finding binaries means scanning PATH."""
    state = (_chatgpt_signed_in(cfg), _chatgpt_main_resting())
    checked_at = time.monotonic()
    recent = checked_at - float(_AUTO_CACHE['at']) < _AUTO_TTL
    if recent and _AUTO_CACHE['key'] == state:
        return str(_AUTO_CACHE['value'])
    first = next((pid for pid in PLAN_BRAINS if plan_brain_available(pid, cfg)), '')
    _AUTO_CACHE.update(at=checked_at, key=state, value=first)
    return first


def brain_model_for(voice: dict, provider: str) -> str:
    """The model chosen for ONE voice brain, "" for the vendor's default.

    Stored per brain (`brain_models` = {brain: model}) because a model name only means something
    to its own vendor. The old `brain_model` key was one string for every brain: switching brains
    while it still held a ChatGPT model sent Antigravity "--model gpt-6-luna", which it refused.
    The old key is ignored and simply left in the file.
    """
    chosen = (voice or {}).get('brain_models')
    if not provider or not isinstance(chosen, dict):
        return ''
    return str(chosen.get(provider) or '').strip()


def config_from_settings(cfg: dict) -> dict:
    voice = (cfg or {}).get('voice') or {}
    keys = (cfg or {}).get('model') or {}
    provider = str(voice.get('brain_provider') or '').strip().lower()
    mode = str(voice.get('mode') or 'standard')
    # An old mode=live: Live is now its own call path (voice_call) and never comes here. Speech
    # only arrives here when a call runs the Basic path, which still gets the fast lane.
    if mode == 'live':
        mode = 'fast'
    if mode == 'fast' and not provider:
        provider = auto_brain(cfg)
    key_field = (BRAIN_PROVIDERS.get(provider) or {}).get('key_field') or ''
    return dict(
        mode=mode,
        provider=provider,
        model=brain_model_for(voice, provider),
        api_key=str(keys.get(key_field, '')) if key_field else '',
        # Noise filtering setting kept in the returned shape; it is always off now.
        loc_tap_am=False,
    )


def _make(conf: dict) -> VoiceBrain:
    brain = _build_brain(conf)
    if conf.get('system'):
        brain.system = str(conf['system'])
    return brain


def _antigravity_binary() -> str:
    try:
        import antigravity_cli

        return antigravity_cli.find_antigravity_cli() or ''
    except Exception:
        return ''


def _build_brain(conf: dict) -> VoiceBrain:
    provider = conf.get('provider') or ''
    model = conf.get('model') or ''
    if provider == 'antigravity':
        return AntigravityVoiceBrain(model=model, cli_path=_antigravity_binary())
    if provider == 'codex':
        return CodexVoiceBrain(model=model)
    if provider == 'claude':
        return ClaudeVoiceBrain(model=model or BRAIN_PROVIDERS['claude']['default_model'])
    if provider == 'grok':
        return GrokVoiceBrain(model=model)
    if provider not in PROVIDERS:
        raise _fail('Chưa chọn bộ não giọng nói.', 'No voice brain selected.')
    if not conf.get('api_key'):
        raise _fail(
            f'Bộ não giọng nói {provider} chưa có API key ở trang Models.',
            f'Voice brain {provider} has no API key on the Models page.',
        )
    fallback = BRAIN_PROVIDERS[provider]['default_model']
    return ApiVoiceBrain(provider, conf['api_key'], model or fallback)


async def get_brain(session_id: str, conf: dict) -> VoiceBrain:
    """The brain of this session, rebuilt when the provider, model or prompt changed."""
    key = _session_key(session_id)
    wanted = (
        conf.get('provider') or '',
        conf.get('model') or '',
        str(conf.get('system') or SYSTEM_PROMPT),
    )
    brain = _BRAINS.get(key)
    if brain is not None and (brain.provider, brain.model, brain.system) != wanted:
        await brain.close()
        brain = None
    if brain is None:
        brain = _BRAINS[key] = _make(conf)
    _start_reaper()
    return brain


def _start_reaper():
    global _REAPER
    if _REAPER is None or _REAPER.done():
        with contextlib.suppress(RuntimeError):  # no running loop: nothing to schedule on
            _REAPER = asyncio.get_running_loop().create_task(_reap())


async def _shut(brain):
    with contextlib.suppress(Exception):
        await brain.close()


async def _reap():
    """Every 30 seconds close brains idle for more than IDLE_S; stop once none are left."""
    any_left = True
    while any_left:
        await asyncio.sleep(30)
        idle_since = time.time() - IDLE_S
        for key, brain in list(_BRAINS.items()):
            if brain.last_used < idle_since:
                await _drop(key, brain)
        any_left = bool(_BRAINS)


async def _drop(key, brain):
    _BRAINS.pop(key, None)
    await _shut(brain)


async def close_all():
    for key, brain in list(_BRAINS.items()):
        await _drop(key, brain)


def active_count() -> int:
    return len(_BRAINS)
