"""Language of one chat turn: what a person PINNED, plus a detector for the places with no model.

The MODEL picks the reply language. With nothing pinned, the prompt tells it to answer in the
language the user just wrote, and that works for every language. An earlier version detected the
language and pinned it itself; measured on real questions it got English right 16 times out of 18,
and Thai, Japanese, French or Spanish writers were always answered in Vietnamese because those
languages were missing from the registry. So `resolve()` now only handles pins (a dedicated bot,
the Settings choice, an explicit request in the message) and background work, where no user turn
exists to follow.

The detector stays for code that runs without a model in the loop:
  - the gates that read the QUESTION (to pick a lexicon), before the model;
  - the false-claim gate that reads the ANSWER, after the model;
  - choosing a TTS voice by language code.

Three separate language settings (spec 4.1), never merge them:
  ui_lang       on-screen text         chosen by the user, stored per device
  reply_lang    what Naota answers in  NOT a setting since 2026-11-15: the model follows the
                                       writer ("the language setting only sets the interface");
                                       settings.json keeps "auto", see
                                       main.migrate_reply_lang_to_profile
  content_lang  text in the brain      the user's own, Naota leaves it alone

Detection uses no outside library. It only has to tell registered languages apart: first the
script by Unicode block (Japanese, Thai, Korean, Arabic, Russian, Chinese), then a stopword score
for Latin-script languages. Both read `lang_registry`, so a new language is new DATA.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

import lang_registry

# Below this many characters there is not enough to go on ("ok", "cảm ơn", "yes"): the detector
# answers "" and callers must read that as "unknown", never as Vietnamese.
MIN_DETECT_CHARS = 12


@dataclass(frozen=True)
class LangDecision:
    lang: str  # language to NAME where one must be named (clock line, skill list, voice)
    source: str  # turn | chatbot | setting | brain | channel | detect | ui | default
    confidence: float
    has_lexicon: bool  # whether server/lexicon/ has a word list for `lang`
    detected: str = ''  # what this turn's text looked like, used or not
    # True: nobody pinned anything, the model follows the language the user writes in.
    # False: a person made a choice, or there is no user turn to follow.
    theo_nguoi_dung: bool = False

    @property
    def lang_cau_hoi(self) -> str:
        """Language the user is WRITING in, for the gates; "" when unknown.

        Not the same as `lang`, which is what Naota answers in and is never empty. A gate reads the
        question, so it needs this one. Handing it `lang` was a measured bug: a user who pinned
        English replies and asked in Vietnamese had the Vietnamese question scored with the English
        lexicon, and since `lang` is never empty the safe "unknown language" branch never ran.
        A pin says nothing about what the user writes, so only this turn's detection counts; a
        message too short to read ("ok thanks") gives "" and the gate must fall back safely."""
        return self.detected

    @property
    def capsule_lang(self) -> str:
        """Language to NAME in a prompt without the full language block (a compiled capsule).

        Only a person's pin (Settings, a bot, a request in this message); "" means follow the user.
        Owner, 2026-11-15: "Claude and ChatGPT already follow the user's language, let the model
        handle it." Naming a guess here (the interface language) answered "ok do 2" in Vietnamese."""
        if self.theo_nguoi_dung:
            return ''
        return self.lang

    def as_trace(self) -> dict:
        # `lang_theo_nguoi_dung` matters when reading a trace: `lang` is only the language NAMED
        # in a few prompt spots, not necessarily the one Naota answered in.
        return {
            'lang': self.lang,
            'lang_source': self.source,
            'lang_confidence': round(float(self.confidence), 3),
            'lang_has_lexicon': self.has_lexicon,
            'lang_detected': self.detected,
            'lang_theo_nguoi_dung': self.theo_nguoi_dung,
        }


# ---------------------------------------------------------------- detection

# Unicode blocks of non-Latin scripts, IN PRIORITY ORDER. The whole text is scanned and the
# highest-priority script present wins: a Japanese sentence that opens with kanji ("今日の売上...")
# must still be Japanese, so kana comes before the Han block.
_SCRIPT_BLOCKS = (
    (0x3040, 0x30FF, 'ja'),  # hiragana and katakana: must precede Han
    (0x0E00, 0x0E7F, 'th'),
    (0xAC00, 0xD7AF, 'ko'),
    (0x0600, 0x06FF, 'ar'),
    (0x0400, 0x04FF, 'ru'),
    (0x4E00, 0x9FFF, 'zh'),  # Han: Chinese only when no kana appears anywhere
)

_WORD = re.compile(r'[^\W_]+', re.UNICODE)

# Letters Vietnamese never uses: one of them rules Vietnamese out (â ê ô are Vietnamese too).
_FOREIGN_LETTERS = re.compile(r'[ñçüäößåæøœîûëï¿¡]', re.I)

# Function words of other Latin-script languages that are not Vietnamese words, even without
# diacritics. Needed because European text typed without accents has no odd letter left: "les
# ventes du mois de juin sont bonnes" scored as Vietnamese (0.67) on "de" alone, and judging
# French with the Vietnamese lexicon is exactly the failure this layer exists to stop.
# Left out on purpose because they are real unaccented Vietnamese: que (quê), con, hay, sao,
# nao (não), den (đến), dem (đêm), le (lê), no (nó), and Dutch "het" (hết).
_TU_NGOAI = frozenset(
    {
        # French
        'les', 'des', 'une', 'sont', 'est', 'vous', 'nous', 'dans', 'avec', 'pour', 'cette',
        'mais', 'tous', 'leur', 'elle', 'ils', 'sur', 'aux', 'être', 'etre', 'voudrais',
        # Spanish, Portuguese
        'las', 'los', 'una', 'unos', 'unas', 'por', 'para', 'del', 'esta', 'este', 'como',
        'pero', 'sus', 'muy', 'quiero', 'tambien', 'dos', 'das', 'uma', 'foram', 'deste',
        # Italian
        'della', 'delle', 'questo', 'questa', 'gli', 'molto', 'sono', 'sul',
        # German
        'und', 'ich', 'nicht', 'sind', 'von', 'mit', 'auch', 'sehr', 'eine', 'einen',
        # Dutch
        'deze', 'niet', 'een', 'wil', 'zien',
    }
)  # fmt: skip
# One such word is proof enough (none of them occur in Vietnamese); asking for two let "quiero
# ver las ventas de este mes" through but missed shorter sentences.
_FOREIGN_WORDS_NEEDED = 1

# Acute, grave and hook-less marks on plain vowels. Vietnamese uses them, so do French, Spanish,
# Portuguese and Italian: alone they decide nothing and only raise the stopword threshold.
_SHARED_ACCENTS = re.compile(r'[éáíóúàèìòù]', re.I)

# Marks almost only Vietnamese uses: ă đ ơ ư and the hook, tilde and dot-below forms. One is
# enough. The shared marks are left out: with them, "Peux-tu me résumer les ventes du mois de
# juin ?" was Vietnamese at 0.97 because of one "é".
_VIETNAMESE_MARKS = re.compile(
    '[ăđơư' 'ảãạằắẳẵặầấẩẫậ' 'ẻẽẹềếểễệ' 'ỉĩị' 'ỏõọồốổỗộờớởỡợ' 'ủũụừứửữự' 'ỳỷỹỵ]',
    re.I,
)


def _foreign_words(text: str) -> set:
    """Foreign function words in `text`, counting only words written in lower case.

    Function words sit mid-sentence in lower case, while accidental matches are codes and names
    written in capitals: "tim don hang co ma DES-2024", "san pham nay ban o Los Angeles". A French
    sentence opening with "Les" is still caught by its lower-case words further on."""
    lowered = {word for word in _WORD.findall(str(text or '')) if word.islower()}
    return lowered & _TU_NGOAI


def _script_language(text: str) -> str:
    """Code of the highest-priority non-Latin script in `text`, "" for Latin or unknown."""
    seen = set()
    for char in text:
        point = ord(char)
        code = next((c for low, high, c in _SCRIPT_BLOCKS if low <= point <= high), None)
        if code:
            seen.add(code)
    return next((code for _, _, code in _SCRIPT_BLOCKS if code in seen), '')


def _bo_dau(text: str) -> str:
    """Casefold and strip diacritics. NFKD does not split `đ`, so it is mapped by hand (the same
    trap `fast_path_runtime._norm` fell into)."""
    plain = str(text or '').replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFKD', plain.casefold())
    return ''.join(char for char in decomposed if not unicodedata.combining(char))


def _stopword_scores(words: set, excluded: set) -> dict:
    scores = {}
    for code in lang_registry.ma_list():
        if code not in excluded:
            stopwords = {_bo_dau(word) for word in lang_registry.get(code).stopwords}
            scores[code] = len(words & stopwords)
    return scores


def detect(text: str) -> tuple[str, float]:
    """Guess the language of `text`: (code, confidence).

    ("", 0.0) means not enough evidence, and callers must keep the language in use rather than
    fall back to Vietnamese. The code may be one the registry does not list ("ja", "th"): the gates
    need to know "Japanese, and we have no Japanese lexicon" to degrade safely."""
    sample = str(text or '').strip()
    if len(sample) < MIN_DETECT_CHARS:
        return '', 0.0
    script = _script_language(sample)
    if script:
        return script, 0.97
    if _VIETNAMESE_MARKS.search(sample):
        return 'vi', 0.97
    words = set(_WORD.findall(_bo_dau(sample)))
    if not words:
        return '', 0.0
    # Vietnamese leaves the contest when the text carries a foreign letter (accented text) or a
    # foreign function word (unaccented text, where no odd letter is left). Otherwise one "de" in
    # a French sentence is enough to make it Vietnamese, since many short unaccented Vietnamese
    # stopwords match French, Spanish, Portuguese and Italian ones.
    ruled_out = set()
    if _FOREIGN_LETTERS.search(sample) or len(_foreign_words(sample)) >= _FOREIGN_WORDS_NEEDED:
        ruled_out.add('vi')
    scores = _stopword_scores(words, ruled_out)
    if not scores:
        return '', 0.0
    leader = max(scores, key=lambda code: scores[code])
    ranking = sorted(scores.values(), reverse=True)
    top = ranking[0]
    if top == 0:
        return '', 0.0
    lead = top - (ranking[1] if len(ranking) > 1 else 0)
    # A tie means mixed languages, and forcing one side would be a guess.
    if lead <= 0:
        return '', 0.0
    # One stopword is normally enough, but two are needed when the text has shared accents and no
    # Vietnamese-only mark. Always asking for two breaks short unaccented Vietnamese ("entropy la
    # gi" hits one word) and its cheap fast path; never asking lets one "de" turn French into
    # Vietnamese. Real accented Vietnamese nearly always has a Vietnamese-only mark anyway.
    accented_foreign = _SHARED_ACCENTS.search(sample) and not _VIETNAMESE_MARKS.search(sample)
    if top < (2 if accented_foreign else 1):
        return '', 0.0
    return leader, min(0.95, 0.55 + 0.12 * lead)


# The verb "translate" in any form: a message with it is never a request to switch languages.
_TRANSLATE_VERB = re.compile(
    r'\b(dich|bien dich|chuyen ngu|translate|translation|localize|localise)\b'
)

# Verbs about ANSWERING. An early version also took "dung", "viet", "write", "use", so "anh dùng
# app học tiếng Anh nào tốt" switched languages and even overrode the Settings pin.
_ANSWER_VERBS = (
    r'tra loi|tra loi bang|noi|noi bang|chuyen sang|doi sang|answer|reply|respond|speak|switch to'
)

# A why-question just before "answer in X" makes it a complaint, not a request.
_WHY = re.compile(r'\b(sao|tai sao|vi sao|why|how come)\b')


def _is_complaint(text: str, at: int) -> bool:
    """The phrase at `at` sits in a why-question ("sao em lại trả lời bằng tiếng Anh?").

    The old code pinned English for exactly that question, answering a complaint in the language
    being complained about. Only the short stretch before the phrase, within the same sentence, is
    read, so a polite "trả lời bằng tiếng Anh được không" still counts as a request."""
    window = text[max(0, at - 30) : at]
    last_sentence = re.split(r'[.!?\n]', window)[-1]
    return _WHY.search(last_sentence) is not None


def _request_words():
    """(code, unaccented request word) for every registered language, in registry order."""
    for code in lang_registry.ma_list():
        for word in lang_registry.get(code).request_words:
            yield code, re.escape(_bo_dau(word))


def _explicit_request(text: str) -> str:
    """Language the user asks for outright in this message ("trả lời bằng tiếng Anh"), else "".

    An answering verb must stand near the language name. "anh cần dịch bài này sang tiếng Anh" is a
    translation job, not a request to change Naota's language, though the words look alike."""
    plain = _bo_dau(text)
    if not plain or _TRANSLATE_VERB.search(plain):
        return ''
    for code, word in _request_words():
        pattern = rf'\b({_ANSWER_VERBS})\b[^.!?\n]{{0,24}}?\b{word}\b'
        for found in re.finditer(pattern, plain):
            if not _is_complaint(plain, found.start()):
                return code
    # The inverted form ("in English please", "bang tieng Anh nhe") counts only when the whole
    # message is a short request. A longer one merely MENTIONS a language: "File hợp đồng bằng
    # tiếng Anh nằm ở đâu trong brain" asks where a file is.
    if len(plain) > 40:
        return ''
    for code, word in _request_words():
        found = re.search(rf'\b(bang|in|sang)\s+{word}\b', plain)
        if found and not _is_complaint(plain, found.start()):
            return code
    return ''


# ---------------------------------------------------------------- lexicons


def co_lexicon(code: str) -> bool:
    """Whether the gates have a lexicon for `code`.

    Imported late so loading `lang` never drags `lexicon` in, and a broken lexicon file cannot take
    language detection down with it."""
    try:
        import lexicon

        return lexicon.co(code)
    except Exception:
        return False


# ---------------------------------------------------------------- decision


def resolve(
    *,
    turn_text: str = '',
    reply_pref: str = 'auto',
    chatbot_pin: str = '',
    brain_pin: str = '',
    channel_default: str = '',
    ui_lang: str = '',
) -> LangDecision:
    """Decide what language this turn answers in.

    The model follows the user's language on its own; this function only handles what a person
    PINNED. Pins, highest first:
      1. an explicit request in this message ("trả lời bằng tiếng Anh")
      2. the chatbot's language (a bot serving strangers does not follow its owner)
      3. `reply_pref` other than "auto": pinned in Settings
      4. the brain's language
      5. the language a voice call was spoken in (`call_language`); no channel has a fixed
         language since 2026-11-15 (Zalo owner chats used to default to Vietnamese)

    No pin but the user typed something: let the model follow (`theo_nguoi_dung=True`). No pin and
    no text (loops, reminders, Kanban, learning): nothing to follow, so name `ui_lang` or the default.

    `turn_text` is always detected, even when the model chooses, because the gates need to know
    what the user really writes to pick the right lexicon, and no model runs there."""
    detected, certainty = detect(turn_text)

    def decided(lang: str, source: str, confidence: float, follow: bool = False) -> LangDecision:
        code = lang_registry.reply_code(lang) or lang_registry.MAC_DINH
        return LangDecision(code, source, confidence, co_lexicon(code), detected, follow)

    asked = _explicit_request(turn_text)
    if asked:
        return decided(asked, 'turn', 0.99)
    if lang_registry.reply_code(chatbot_pin):
        return decided(chatbot_pin, 'chatbot', 1.0)
    setting = lang_registry.reply_code(reply_pref)
    if setting:
        return decided(setting, 'setting', 1.0)
    for pin, source, confidence in ((brain_pin, 'brain', 1.0), (channel_default, 'channel', 0.9)):
        if lang_registry.reply_code(pin):
            return decided(pin, source, confidence)
    if str(turn_text or '').strip():
        # The model follows the user. `lang` is only what gets NAMED where something must be (the
        # clock line, the skill list, a fallback voice): the detected language when Naota can name
        # it (Japanese, Thai, Korean too since 2026-11-15, so the fast-path capsule says "answer in
        # Japanese"), else the interface language.
        named = lang_registry.reply_code(detected) or ui_lang
        source = 'detect' if detected else 'ui'
        return decided(named, source, max(certainty, 0.5), follow=True)
    # Background work: there is no user turn to follow.
    if lang_registry.chuan_hoa(ui_lang):
        return decided(ui_lang, 'ui', 0.7)
    return decided(lang_registry.MAC_DINH, 'default', 0.5)


def resolve_background(*, ui_lang: str = '') -> LangDecision:
    """Language of work with no chat turn: Kanban tasks, reminders, loops, learning (2026-11-15).

    The model follows the language the owner wrote the TASK in, so a reminder written in Japanese
    reports in Japanese. Before, `build_system_prompt` named Vietnamese for every brain. `ui_lang`
    only names the language of the clock line and the skill list."""
    code = lang_registry.chuan_hoa(ui_lang) or lang_registry.MAC_DINH
    return LangDecision(code, 'ui', 0.7, co_lexicon(code), '', True)


# ---------------------------------------------------------------- prompt text


def call_language(said: str, recognition_lang: str = '') -> str:
    """Reply language pinned when the work comes from a VOICE CALL, "" to let the model follow.

    Read from what the user just SAID, not from the task the voice model rewrote (sometimes in
    English for a Vietnamese speaker). Undetected, fall back to the microphone's recognition
    language ("vi-VN"); a microphone on "auto" pins nothing. Any language Naota can name counts."""
    spoken = detect(said)[0]
    return lang_registry.reply_code(spoken) or lang_registry.reply_code(recognition_lang)


# Why a pin holds, said in the block. Background work and unknown sources give no reason: there
# is no person behind them to quote.
_PIN_REASON = {
    'turn': 'asked for in this message',
    'setting': 'set in Settings',
    'chatbot': 'the language of this bot',
    'brain': 'the language of this brain',
    'channel': 'the language of this channel or call',
}

# Most of the prompt around this block is Vietnamese (Naota's inserted blocks, channel rules, tool
# results, system skills); measured 2026-11-15, about 80% of the last ~13,000 characters before
# the model writes. A model takes that as a hint, so the block says plainly that it is not one.
_NOT_A_HINT = (
    "These rules are in English, while tool results, the brain and Naota's own labels may be in "
    'Vietnamese or another language. That is NEVER a hint about the reply language.'
)
# 2026-11-16, from the owner's screenshot: on a long technical turn Claude Code's notes between
# tool calls drifted into English for a Vietnamese user, read as scratch rather than "the reply".
_EVERY_LINE = (
    'This covers every line the user sees: the notes you write between tool calls while you work, '
    'status lines and the final answer. Code, logs and tool results in another language never '
    'change it.'
)
_KEEP_AS_IS = (
    'Do not translate: proper nouns, file paths, tool names, brain names, code blocks, and '
    'verbatim excerpts from the brain or a tool result. Content in another language is read as '
    'it is; only the REPLY follows this block.'
)

_HEADER = '# === NGÔN NGỮ ==='

# Nothing pinned: the model follows, which it does better than the detector and for every
# language. A reply language the person STATED (profile, memory, earlier in the chat) must still
# win over "the language of the last message"; this block comes after the profile, and saying
# nothing about it was the root of "it keeps forgetting I want English".
_FOLLOW_LINES = (
    "Reply in the language of the user's latest message: Vietnamese gets Vietnamese, "
    'English gets English, any other language gets that language.',
    'A reply language the user has STATED wins over that rule: in the user profile, in '
    'long-term memory, or earlier in this conversation ("English please", "always answer '
    'me in Vietnamese"). Keep it on every later turn, even when they type in another '
    'language, until they ask for a different one. If they say to ALWAYS use a language, '
    'also save it as a `preference` memory.',
    'Write the WHOLE reply in that one language, headings, labels, units, warnings and '
    'questions back included. Do not mix two languages in one reply.',
    _EVERY_LINE,
    'A message too short to tell ("ok", "do 2") keeps the language already in use in '
    'this conversation.',
    _NOT_A_HINT,
    _KEEP_AS_IS,
)


def _display_name(info) -> str:
    """ "English (en)" or "Japanese (日本語, ja)": the native name helps tell close languages apart."""
    if info.english == info.native:
        return f'{info.english} ({info.code})'
    return f'{info.english} ({info.native}, {info.code})'


def khoi_ngon_ngu(quyet_dinh: LangDecision) -> str:
    """The "# === NGÔN NGỮ ===" block appended to the system prompt.

    English since 2026-11-15, when CLAUDE.md itself moved to English. The header keeps its
    Vietnamese name: CLAUDE.md refers to it, and `context_runtime` measures blocks by header. A
    pinned block ends with the registry `nudge`, written in the target language, for small models
    that drift with the language of the prompt."""
    if quyet_dinh.theo_nguoi_dung:
        return '\n'.join(('', '', _HEADER, *_FOLLOW_LINES))
    info = lang_registry.reply_info(quyet_dinh.lang)
    reason = _PIN_REASON.get(quyet_dinh.source, '')
    ending = f', {reason}.' if reason else '.'
    lines = ['', '', _HEADER, f'Reply language: {_display_name(info)}{ending}']
    written = quyet_dinh.detected
    if written and written != info.code:
        lines.append(
            f'(The user is writing in: {written}. Still reply in {info.english}, as pinned.)'
        )
    lines.extend(
        (
            f'Write the WHOLE reply in {info.english}, headings, labels, units, warnings and '
            'questions back included.',
            _EVERY_LINE,
            _NOT_A_HINT,
            _KEEP_AS_IS,
        )
    )
    if quyet_dinh.source in ('turn', 'setting'):
        lines.append('If the user now asks for another language, use that one.')
    lines.append(info.nudge)
    return '\n'.join(lines)


def nudge_dau_luot(code: str) -> str:
    """Short reminder in the target language itself, put before the user's message for weak engines."""
    return lang_registry.reply_info(code).nudge
